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
    old = {key for key, _, _ in _guards(_parse(before).body)}
    rows = list(_guards(_parse(after).body))
    counts = Counter(key for key, _, _ in rows)
    for key, rank, guard in rows:
        if key not in old and counts[key] == 1:
            yield key[0], rank, guard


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


def select(repo, base, head, paths, *, maximum=MAX_PROBES):
    """Pick at most three independent alternatives from caller-authorized sources."""
    if type(maximum) is not int or maximum <= 0 or base == head:
        return []
    choices = []
    sources = {}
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
            rows = list(_candidates(before, raw))
        except (ValueError, SyntaxError, RecursionError, OverflowError):
            continue
        if rows:
            sources[path] = raw
            choices.extend((rank, path, guard.lineno, scope, guard) for scope, rank, guard in rows)
    # Spread the sample across files and functions before revisiting either.
    files, functions, result = set(), set(), []
    while choices and len(result) < min(maximum, MAX_PROBES):
        best = min(choices, key=lambda row: (row[1] in files, (row[1], row[3]) in functions, *row[:3]))
        choices.remove(best)
        _, path, line, scope, guard = best
        raw = sources[path]
        try:
            changed = _alter(raw, guard)
        except (ValueError, SyntaxError, RecursionError, OverflowError):
            continue
        if changed:
            files.add(path)
            functions.add((path, scope))
            result.append(dict(path=path, line=line, content=changed, original_sha256=digest(raw),
                               mutated_sha256=digest(changed)))
    return result
