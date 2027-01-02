"""Small, deterministic negative controls over candidate Python guards.

Select from immutable Git blobs. Never import the product or change its Git
tree. The verifier may try each alternative in a separate disposable snapshot.
A survivor calls for investigation, since two guards can reject the same input.
"""
from __future__ import annotations

import ast
from collections import Counter
import re
import warnings

from .io import digest
from .paths import valid_path

MAX_PROBES = 3
MAX_AUTONOMOUS = 8
MAX_BYTES = 256_000
_ENCODING = re.compile(rb"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)")
_BUILTINS = {"type", "isinstance", "issubclass", "len", "all", "any"}
_READS = {"get", "keys", "items", "values", "fullmatch", "isidentifier", "isprintable",
          "isdecimal", "isdigit", "startswith", "endswith", "strip"}


def _parse(raw):
    # Decode explicitly. A product cannot select a codec in the controller.
    if len(raw) > MAX_BYTES or b"\r" in raw.replace(b"\r\n", b""):
        raise ValueError
    for line in raw.split(b"\n", 2)[:2]:
        match = _ENCODING.match(line)
        if match and match[1].lower().replace(b"-", b"") not in {b"utf8", b"utf_8"}:
            raise ValueError
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return ast.parse(raw.decode("utf-8-sig"))


def _simple_raise(node):
    if not isinstance(node, ast.Raise) or node.cause or node.lineno != node.end_lineno:
        return False
    exc = node.exc
    if isinstance(exc, ast.Call):
        if exc.keywords or not all(isinstance(arg, ast.Constant) for arg in exc.args):
            return False
        exc = exc.func
    return (isinstance(exc, ast.Name) and exc.id[0].isupper() and
            exc.id not in {"SystemExit", "KeyboardInterrupt", "GeneratorExit", "StopIteration", "StopAsyncIteration"})


def _rank(test):
    """Prefer relationships and shape checks on fields over single scalar limits."""
    fields = typed = pattern = data = False
    for node in ast.walk(test):
        if isinstance(node, (ast.NamedExpr, ast.Await, ast.Yield, ast.YieldFrom, ast.Lambda)):
            return None
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id not in _BUILTINS:
            data = True
        if isinstance(node, ast.Subscript):
            fields = True
        if isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id in _BUILTINS:
                typed |= fn.id in {"type", "isinstance", "issubclass"}
            elif isinstance(fn, ast.Attribute) and fn.attr in _READS:
                fields |= fn.attr == "get"
                pattern |= fn.attr == "fullmatch"
            else:
                return None
    if not data or not (fields or typed or pattern or isinstance(test, (ast.Compare, ast.UnaryOp, ast.BoolOp))):
        return None
    return (not fields, not pattern, not typed)


def _guards(body, scope=(), *, function=False):
    for node in body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            yield from _guards(node.body, scope + (node.name,), function=not isinstance(node, ast.ClassDef))
        elif function and isinstance(node, ast.If):
            if not node.orelse and len(node.body) == 1 and _simple_raise(node.body[0]):
                rank = _rank(node.test)
                if rank is not None:
                    yield (scope, ast.dump(node.test)), rank, node
            yield from _guards(node.body, scope, function=True)
        elif function and isinstance(node, ast.For) and isinstance(node.iter, ast.Name):
            # Inspect per-record checks but never change a loop condition, a
            # while-loop exit, a handler or a producer of a stream of values.
            yield from _guards(node.body, scope, function=True)


def _candidates(before, after):
    """Ignore shifted code, formatting, message changes and repeated predicates."""
    old = {key for key, _, _ in _guards(before.body)}
    rows = list(_guards(after.body))
    counts = Counter(key for key, _, _ in rows)
    for key, rank, guard in rows:
        if key not in old and counts[key] == 1:
            yield key, rank, guard


def _alter(raw, guard):
    # AST offsets count UTF-8 bytes. Keep the condition itself, surrounding
    # code, comments, line endings and all unrelated branches byte-exact.
    rejection, = guard.body
    lines = raw.split(b"\n")
    index = rejection.lineno - 1
    line = lines[index]
    start, end = rejection.col_offset, rejection.end_col_offset
    if not line[start:end].startswith(b"raise"):
        return None
    lines[index] = line[:start] + b"pass" + line[end:]
    changed = b"\n".join(lines)
    _parse(changed)
    return changed


def _isolate_last(raw, guard):
    """Keep earlier rejections and the original evaluation of the last operand.

    Only the last operand of an OR can be suppressed without evaluating
    expressions that an earlier rejection would normally short-circuit.
    Wrapping it in a conditional also keeps its own truth test and exceptions.
    """
    tail = guard.test.values[-1]
    lines = raw.split(b"\n")
    start, end = tail.lineno - 1, tail.end_lineno - 1
    line = lines[end]
    lines[end] = line[:tail.end_col_offset] + b") else False)" + line[tail.end_col_offset:]
    line = lines[start]
    lines[start] = line[:tail.col_offset] + b"(False if (" + line[tail.col_offset:]
    changed = b"\n".join(lines)
    _parse(changed)
    return changed


_FLAG = "_agentctl_omit_raise"


def _statements(body, scope=(), local=False):
    """Stay out of handlers, while loops and unknown iterator calls."""
    for node in body:
        if local:
            yield scope, node
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            yield from _statements(node.body, scope + (node.name,), not isinstance(node, ast.ClassDef))
        elif isinstance(node, ast.If):
            yield from _statements(node.body, scope, local)
            yield from _statements(node.orelse, scope, local)
        elif isinstance(node, ast.For) and isinstance(node.iter, (ast.Name, ast.BinOp, ast.Call)):
            if isinstance(node.iter, ast.Call) and not (
                    isinstance(node.iter.func, ast.Attribute) and node.iter.func.attr in {"items", "values", "keys"}):
                continue
            yield from _statements(node.body, scope, local)


def _sites(tree):
    """Isolate paths into a reused local validator. Reject aliases and shadowing."""
    bindings, reads = Counter(), Counter()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler)):
            bindings[node.name] += 1
        elif isinstance(node, ast.Name):
            (reads if isinstance(node.ctx, ast.Load) else bindings)[node.id] += 1
        elif isinstance(node, ast.arg):
            bindings[node.arg] += 1
        elif isinstance(node, ast.alias):
            bindings[node.asname or node.name.partition(".")[0]] += 1
        elif isinstance(node, (ast.Nonlocal, ast.Global)):
            bindings.update(node.names)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar, ast.MatchMapping)):
            bindings[getattr(node, "name", None) or getattr(node, "rest", None)] += 1
    if _FLAG in reads or _FLAG in bindings:
        return
    helpers, sites = {}, {}
    for scope, node in _statements(tree.body):
        if isinstance(node, ast.FunctionDef) and len(node.body) == 1:
            guard = node.body[0]
            args = node.args
            if (bindings[node.name] == 1 and reads[node.name] > 1 and not node.decorator_list
                    and args.args and not (args.defaults or args.kwonlyargs or args.posonlyargs
                                          or args.vararg or args.kwarg)
                    and not args.args[-1].annotation
                    and isinstance(guard, ast.If) and not guard.orelse and len(guard.body) == 1
                    and _simple_raise(guard.body[0]) and guard.body[0].lineno > guard.test.end_lineno
                    and not any(isinstance(n, (ast.NamedExpr, ast.Await, ast.Yield, ast.YieldFrom, ast.Lambda))
                                for n in ast.walk(guard.test))):
                helpers[node.name] = (scope, node)
        if not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Call):
            continue
        call = node.value
        if not isinstance(call.func, ast.Name) or call.func.id not in helpers:
            continue
        name = call.func.id
        owner, fn = helpers[name]
        if (scope[:len(owner)] == owner and call.lineno > fn.end_lineno and not call.keywords
                and len(call.args) == len(fn.args.args) and not any(isinstance(a, ast.Starred) for a in call.args)):
            sites.setdefault(name, []).append((scope, call))
    for name, calls in sites.items():
        if reads[name] != len(calls) or len({call.lineno for _, call in calls}) != len(calls):
            continue
        owner, fn = helpers[name]
        predicate = digest(ast.dump(fn.body[0].test).encode())
        for scope, call in calls:
            yield (owner, name, predicate, scope, ast.dump(call)), fn, call, len(calls)


def _alter_site(raw, fn, call):
    """Keep arguments, the complete predicate and all other callers intact.

    Only the selected call passes a fresh keyword-only marker. The helper is
    private to this lexical scope and has no indirect references or decorators.
    """
    lines = raw.split(b"\n")
    arg = fn.args.args[-1]
    rejection = fn.body[0].body[0]
    body = lines[rejection.lineno - 1]
    if body[:rejection.col_offset].strip() or not body[rejection.col_offset:].startswith(b"raise"):
        return None
    # AST offsets count UTF-8 bytes. The three edits occur on distinct lines.
    for number, at, insertion in (
            (arg.end_lineno, arg.end_col_offset, b", *, " + _FLAG.encode() + b"=False"),
            (rejection.lineno, rejection.col_offset, b"if not " + _FLAG.encode() + b": "),
            (call.end_lineno, call.end_col_offset - 1, b", " + _FLAG.encode() + b"=True")):
        line = lines[number - 1]
        lines[number - 1] = line[:at] + insertion + line[at:]
    changed = b"\n".join(lines)
    _parse(changed)
    return changed


def select(repo, base, head, paths, *, maximum=MAX_AUTONOMOUS, autonomous=False, tracked=None,
           isolate_fields=False, navigation=None):
    """Keep the usual sample order, reserving slots for previously disputed sites.

    Identifiers only help relocate checks. Each alternative still needs a fresh
    observation on this exact source and suite. Never infer a match from a line
    number after a source edit, especially for identical calls in sibling loops.
    """
    cap = MAX_AUTONOMOUS if autonomous else MAX_PROBES
    if type(maximum) is not int or maximum <= 0 or base == head:
        return []
    choices, sites, tails = [], [], []
    sources, visibility, preferred = {}, {}, []
    tracking = autonomous and tracked is not None
    paths = {p for p in paths if valid_path(p) and p.endswith(".py")
             and not any(part.startswith(".") or part in {"test", "tests"} for part in p.split("/"))
             and not p.rsplit("/", 1)[-1].startswith("test_") and not p.endswith("_test.py")}
    # The planner accepts at most 32 production modules.
    for path in sorted(paths)[:32]:
        raw = repo.read(head, path)
        if not raw or len(raw) > MAX_BYTES:
            continue
        before = repo.read(base, path) or b""
        if raw == before:
            continue
        try:
            old, new = _parse(before), _parse(raw)
            rows = list(_candidates(old, new))
        except (ValueError, SyntaxError, RecursionError, OverflowError):
            continue
        if navigation is not None:
            from .project_guard_map import add_paths
            try:
                add_paths(navigation, path, old, new)
            except (RecursionError, OverflowError, MemoryError):
                pass  # An optional hint never changes the mutation sample.
        if rows:
            sources[path] = raw
            masked = {}
            if tracking and isolate_fields:
                from .project_visibility import visibility_lines
                try:
                    masked = visibility_lines(raw, new, rows)
                except (RecursionError, OverflowError, MemoryError):
                    pass  # The ordinary sample and any pinned checks still run.
            for key, rank, guard in rows:
                target = digest(repr((path, key)).encode()) if tracking else None
                choices.append((rank, path, guard.lineno, key[0], guard, target))
                preferred_target = target
                if (tracking and isolate_fields and isinstance(guard.test, ast.BoolOp)
                        and isinstance(guard.test.op, ast.Or)):
                    # A general rejection can already be detected by a bad
                    # envelope while its nested field or link is never tested.
                    last = _rank(guard.test.values[-1])
                    if last is not None and not all(last):
                        tail = digest(repr((path, key, "last-or")).encode())
                        tails.append((last, path, guard.lineno, key[0], guard, tail))
                        if guard.test.values[-1] in masked:
                            visibility[tail] = masked[guard.test.values[-1]]
                            preferred_target = tail
                if guard in masked:
                    visibility[target] = masked[guard]
                    preferred.append(preferred_target)
        if autonomous:
            try:
                previous = {key for key, *_ in _sites(old)}
                extra = [row for row in _sites(new) if row[0] not in previous]
            except (ValueError, SyntaxError, RecursionError, OverflowError):
                continue
            if extra:
                sources[path] = raw
                counts = Counter(row[0] for row in extra)
                blob = digest(raw)
                for key, fn, call, count in extra:
                    # Indistinguishable calls require the exact original blob.
                    location = (blob, call.lineno) if counts[key] > 1 else None
                    target = digest(repr((path, key, location)).encode()) if tracking else None
                    sites.append((count, path, fn.lineno, call.lineno, fn, call, target))
    # Spread the sample across files and functions before revisiting either.
    files, functions, result = set(), set(), []
    sampled = set()
    limit = min(maximum, cap)
    available = {row[-1] for row in choices + sites + tails}
    priority = dict.fromkeys(key for key in tracked or () if key in available) if tracking else {}
    # Keep every requested recheck ahead of up to two possible timing gaps.
    # Use existing trial slots, without enlarging the sample or changing edits.
    for target in preferred[:2]:
        if len(priority) < limit:
            priority.setdefault(target, None)
    # Invalid syntax in an optional transformation must not produce an
    # unbounded number of retries on an adversarial file.
    site_attempts = 0
    while (choices or sites or tails) and len(result) < limit:
        # A new higher-ranked check may otherwise evict the very rejection
        # whose coverage prompted the supplement. Respect the same trial cap.
        required = next(iter(priority)) if len(priority) >= limit - len(result) else None
        selected_site = (any(row[-1] == required for row in sites) if required else
                         (len(result) >= MAX_PROBES or not choices))
        # Use spare offline trials only, unless a prior dispute pins this target.
        selected_tail = (any(row[-1] == required for row in tails) if required else
                         not choices and not sites)
        if sites and selected_site:
            site_attempts += 1
            if site_attempts > 2 * cap:
                for row in sites:
                    priority.pop(row[-1], None)
                sites.clear()
                continue
            best = min(sites, key=lambda row: (row[-1] != required, (row[1], row[2]) in sampled, *row[:4]))
            sites.remove(best)
            _, path, definition, call_line, fn, call, target = best
            line = fn.body[0].lineno
        else:
            pool = tails if selected_tail else choices
            best = min(pool, key=lambda row: (row[-1] != required, row[1] in files,
                                              (row[1], row[3]) in functions, *row[:3]))
            pool.remove(best)
            _, path, line, scope, guard, target = best
            call_line = None
        priority.pop(target, None)
        raw = sources[path]
        try:
            if selected_tail:
                changed = _isolate_last(raw, guard)
            else:
                changed = _alter_site(raw, fn, call) if call_line else _alter(raw, guard)
        except (ValueError, SyntaxError, RecursionError, OverflowError):
            continue
        if changed:
            result.append(dict(path=path, line=line, content=changed, original_sha256=digest(raw),
                               mutated_sha256=digest(changed)))
            if tracking:
                result[-1]["target"] = target
            if target in visibility:
                result[-1]["visibility_line"] = visibility[target]
            if selected_tail:
                result[-1]["last_or_line"] = guard.test.values[-1].lineno
            if call_line:
                sampled.add((path, definition))
                result[-1]["call_line"] = call_line
            else:
                files.add(path)
                functions.add((path, scope))
    return result
