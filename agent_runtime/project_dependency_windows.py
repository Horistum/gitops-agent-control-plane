"""Reopen small, complementary implementation windows in a fresh developer session."""
from __future__ import annotations

import ast
from pathlib import PurePosixPath
import re
import warnings

from .git import EXCERPT, EXCERPT_LINES
from .io import digest
from .paths import _matches, valid_path
from .project_focus import _functions, _window_rows, _windows
from .project_restore import Hunk
from .project_windows import _gaps


def _module(text):
    # Python's parser counts physical lines, not every splitlines separator.
    # A parser stack overflow may surface as MemoryError even on a small blob.
    if len(text) > 100_000 or re.search(r"[\0\v\f\x1c-\x1e\x85\u2028\u2029]", text):
        return []
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return ast.parse(text).body
    except (SyntaxError, ValueError, RecursionError, OverflowError, MemoryError):
        return []


def _api_reads(chosen, objective):
    """Direct method calls and mapping reads inside an owner-named operation."""
    names = set(re.findall(r"\b\w{4,}\b", objective))
    calls, fields = set(), set()
    for path, row in chosen.items():
        # A requested L1-L400 view can cover the entire module. Only parse
        # such an excerpt as a module when the complete blob hash agrees.
        if (not path.rsplit("#L", 1)[0].endswith(".py") or not row.get("content")
                or digest(row["content"].encode()) != row.get("sha256")):
            continue
        for fn in _module(row["content"]):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or fn.name not in names:
                continue
            for node in ast.walk(fn):
                key = None
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    calls.add(node.func.attr)
                    if node.func.attr == "get" and node.args:
                        key = node.args[0]
                elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
                    key = node.slice
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    fields.add(key.value)
    return calls, fields


def _literal_fields(fn):
    return {key.value for node in ast.walk(fn) if isinstance(node, ast.Dict)
            and sum(isinstance(k, ast.Constant) for k in node.keys) > 1
            for key in node.keys if isinstance(key, ast.Constant)} | {
                kw.arg for kw in ast.walk(fn) if isinstance(kw, ast.keyword)}


def _producer_writes(fn, fields):
    writes = [n for n in ast.walk(fn) if isinstance(n, ast.Subscript)
              and isinstance(n.ctx, ast.Store) and isinstance(n.slice, ast.Constant)
              and n.slice.value in fields]
    return writes if len({n.slice.value for n in writes}) >= 2 else []


def _peer(nodes, lines, calls, fields):
    """Prefer a called method and a writer of its contract to an arbitrary prefix."""
    if not calls or len(fields) < 2:
        return []
    parts = []
    for cls in nodes:
        if not isinstance(cls, ast.ClassDef):
            continue
        methods = [n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        called = [n for n in methods if n.name in calls]
        if not called:
            continue
        producers = {}
        for fn in methods:
            if writes := _producer_writes(fn, fields):
                producers[fn] = writes
        if producers:
            helpers = {n.func.attr for producer in producers for n in ast.walk(producer)
                       if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                       and isinstance(n.func.value, ast.Name) and n.func.value.id == "self"}
            for fn in methods:
                if fn in producers and fn.end_lineno - fn.lineno > 50 and fn not in called:
                    # Preserve the write sequence without replay/recovery
                    # branches on either side of a long producer.
                    writes = producers[fn]
                    parts.append((max(fn.lineno, min(n.lineno for n in writes) - 3),
                                  min(fn.end_lineno, max(n.end_lineno for n in writes) + 1)))
                elif (fn in called or fn in producers or fn.name == "__init__" or
                      (fn.name in helpers and fn.end_lineno - fn.lineno < 24 and _literal_fields(fn) & fields)):
                    start = cls.lineno if fn is cls.body[0] else min(
                        [fn.lineno, *(n.lineno for n in fn.decorator_list)])
                    parts.append((start, fn.end_lineno))
    if len(parts) > 6:
        return []
    # Keep adjacent methods together when only a blank line separates them.
    # As with all targets the entire interval must be observed before reuse.
    combined = []
    for start, end in parts:
        if (combined and start <= combined[-1][1] + 2
                and not "".join(lines[combined[-1][1]:start - 1]).strip()):
            combined[-1] = combined[-1][0], end
        else:
            combined.append((start, end))
    return combined


def _example(nodes, fields):
    """Keep one small fixture builder and the setup calls illustrating its values."""
    for cls in nodes:
        if not isinstance(cls, ast.ClassDef):
            continue
        methods = [n for n in cls.body if isinstance(n, ast.FunctionDef)]
        helpers = [fn for fn in methods if not fn.name.startswith("test") and fn.name != "setUp"
                   and fn.end_lineno - fn.lineno < 24 and len(_literal_fields(fn) & fields) >= 2]
        if helpers:
            helper = helpers[0]
            setup = [stmt for fn in methods if fn.name == "setUp" for stmt in fn.body
                     if any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                            and n.func.attr == helper.name for n in ast.walk(stmt))]
            start = setup[0].lineno if setup and 0 < helper.lineno - setup[0].lineno <= 10 else helper.lineno
            return [(start, helper.end_lineno)]
    return []


def _choices(nodes, fields, imported):
    """Compact value declarations and membership checks for observed API fields."""
    for node in nodes:
        if (isinstance(node, ast.Assign) and node.end_lineno - node.lineno < 8
                and any(isinstance(t, ast.Name) and t.id.isupper() and t.id in imported for t in node.targets)):
            yield node.lineno, node.end_lineno
        for check in ast.walk(node):
            if (isinstance(check, ast.Compare) and isinstance(check.left, ast.Subscript)
                    and isinstance(check.left.slice, ast.Constant) and check.left.slice.value in fields
                    and any(isinstance(c, (ast.Set, ast.Tuple, ast.List)) for c in check.comparators)
                    and check.end_lineno - check.lineno < 8):
                yield max(1, check.lineno - 2), check.end_lineno


def _observations(path, lines, sha, seen, selectors):
    """Prove the exact observed ranges against the current, immutable Git module."""
    for query in selectors:
        prior = seen.get(query, {})
        if (not prior.get("observed_sha256") or prior.get("sha256") != sha
                or any(prior.get(key) for key in ("omitted", "missing", "binary", "truncated"))):
            continue
        part = prior.get("excerpt")
        if query == path and part is None:
            start, end = 1, len(lines)
        else:
            match = EXCERPT.fullmatch(query)
            if not match or match[1] != path:
                continue
            start, last = int(match[2]), int(match[3])
            end = min(last, len(lines))
            if (not start <= end or last - start >= EXCERPT_LINES
                    or part != dict(start=start, end=end, total_lines=len(lines))):
                continue
        data = "".join(lines[start - 1:end]).encode()
        if len(data) == prior.get("observed_bytes") and digest(data) == prior["observed_sha256"]:
            yield start, end


def _working_ranges(path, text, lines, spans, switches, *, followup=False):
    """Follow local helpers of the planned edits, including the CLI error boundary."""
    anchors = [Hunk("", path, r["start"], r["end"], r["start"], r["end"], "", "")
               for r in spans if r["path"] == path]
    if switches:
        for i, line in enumerate(lines):
            name = re.match(r"^(?:async )?def (\w+)\(", line)
            if name and (name[1] == "main" or name[1].split("_", 1)[0] in switches):
                anchors.append(Hunk("", path, i, i + 1, i, i + 1, "", ""))
    if not anchors or len(anchors) > 64:
        return []
    try:
        windows = [(start + 1, end) for start, end, _, body in _windows(text, anchors, targeted=True, margin=0)
                   if len(body.encode()) <= 6_000 and "def " in body]
        # A dispatcher may contain dozens of unrelated branches. Keep the
        # edit neighborhoods supplied by the controller and reopen the entry
        # point and small local helpers without refilling the whole dispatcher.
        helpers = [(a + 1, b) for a, b, name in _functions(_module(text))
                   if name == "main" or b - a <= (15 if followup else 32)]
        return list(_intersections(windows, helpers))
    except (SyntaxError, ValueError, RecursionError, OverflowError, MemoryError):
        return []


def _intersections(known, targets):
    """Combine overlapping proofs so a short prior read cannot fragment a longer one."""
    ranges = []
    for start, end in sorted(known):
        if ranges and start <= ranges[-1][1] + 1:
            ranges[-1] = ranges[-1][0], max(end, ranges[-1][1])
        else:
            ranges.append((start, end))
    for start, end in targets:
        for left, right in ranges:
            first, last = max(start, left), min(end, right)
            if first <= last:
                yield first, last


def _prior_reads(policy, working, entries, examples):
    """Only explicit reads of implementation siblings or eligible tracked examples."""
    excluded = policy["protected_paths"] + policy["test_paths"] + policy.get("critical_paths", [])
    siblings = {PurePosixPath(p).parent for p in working}
    roots = {PurePosixPath(p).parent for p in policy["test_paths"]} - {PurePosixPath(".")}
    for entry in reversed(entries):
        for query in entry.get("requested_sources", ()):
            path = query.rsplit("#L", 1)[0]
            name = PurePosixPath(path)
            if (query not in entry["source_paths"] or entry["phase"] != "developer"
                    or not valid_path(path) or name.suffix != ".py" or path in working
                    or any(p.startswith(".") or p == "AGENTS.md" for p in name.parts)
                    or _matches(path, excluded, policy["path_syntax"])):
                continue
            if path in examples or (name.parent in siblings and not name.name.startswith("test_")
                                    and path not in policy["allowed_paths"]
                                    and not any(name.is_relative_to(r) for r in roots)):
                yield query


def developer_dependencies(engine, seen, sources, chosen, slots, budget, *, followup, examples):
    """Offer only absent lines from this revision. Explicit reads are packed first.

    The planner can provide initial working files. On subsequent turns use
    the developer's initial windows, latest observations and proven explicit
    reads. Do not infer new paths or use another role's lookup history.
    """
    task = engine.task
    entries = seen["entries"]
    if not entries or slots <= len(chosen) or budget <= 0:
        return chosen
    working = task["working_set"]
    selectors, earlier = list(seen["sources"]), []
    if followup:
        last = entries[-1]
        selectors = list(dict.fromkeys(entries[0]["source_paths"] + last.get("requested_sources", last["source_paths"])))
        earlier = list(_prior_reads(engine.policy, working, entries, examples))
    # A recent dependency tail can otherwise disappear when the next
    # explicit lookup concerns a different file. Never infer a new sibling.
    partial = {q.rsplit("#L", 1)[0]: q for q, row in chosen.items() if row.get("excerpt")
               and row["excerpt"]["end"] - row["excerpt"]["start"] + 1 < row["excerpt"]["total_lines"]}
    paths = [p for p in sorted(set(working) | partial.keys())
             if any(q == p or q.startswith(p + "#L") for q in selectors)]
    explicit = dict.fromkeys(q.rsplit("#L", 1)[0] for q in earlier)
    paths += [p for p in explicit if p not in paths]
    paths = [p for p in paths if p.endswith(".py") and p not in sources and p not in chosen]
    if not paths:
        return chosen
    calls, fields = _api_reads({**sources, **chosen}, engine.goal["objective"])
    imports = {}
    for query, source in sources.items():
        file = query.rsplit("#L", 1)[0]
        if file in working:
            for module, name in re.findall(r"^from \.(\w+) import (\w+)", source.get("content", ""), re.MULTILINE):
                sibling = str(PurePosixPath(file).with_name(module + ".py"))
                imports.setdefault(sibling, set()).add(name)
    switches = set(re.findall(r"--(\w+)", engine.goal["objective"]))
    rows = engine.repo.context(task["head"], paths[:8], 512_000)
    candidates = []
    offered = dict(chosen)
    for path, row in rows.items():
        text = row.get("content", "")
        if (not text or len(text.encode()) > 100_000 or "\0" in text
                or digest(text.encode()) != row.get("sha256")):
            continue
        lines = text.splitlines(keepends=True)
        proof = selectors if path in working or path in partial else []
        known = list(_observations(path, lines, row["sha256"], seen["sources"], proof + earlier))
        if not known:
            continue
        priority = 1
        if path in working:
            targets = _working_ranges(path, text, lines, task["edit_regions"]["spans"], switches,
                                      followup=followup)
            priority = 3
        elif path in examples:
            targets = _example(_module(text), fields)
            priority = 2
        else:
            nodes = _module(text)
            targets = _peer(nodes, lines, calls, fields)
            if not targets and path in explicit:
                targets = list(_choices(nodes, fields, imports.get(path, set())))[:3]
                priority = 0
            if not targets and followup and path in partial:
                targets = [(1, len(lines))]
                priority = 4
            if not targets:
                continue
        if path in partial and not followup:
            if (1, len(lines)) not in known:
                continue
            parts = _window_rows(path, row["sha256"], [
                (a - 1, b, len(lines), "".join(lines[a - 1:b])) for a, b in targets])
            old = partial[path]
            cost = sum(len(r["content"].encode()) for r in parts.values()) - len(chosen[old]["content"].encode())
            if (parts and len(parts) == len(targets) and len(parts) + len(offered) - 1 <= slots
                    and cost <= budget and not any(q.startswith(path + "#L") for q in sources)):
                del offered[old]
                offered.update(parts)
                budget -= cost
            continue
        for first, last in _intersections(known, targets):
            candidates.append((priority, last - first, path, first, last, lines))
    # Beyond the normal working and dependency windows, all additional
    # paths share one allowance within the existing optional budget.
    carry = 6_000
    for _, _, path, first, last, lines in sorted(candidates, key=lambda row: row[:5]):
        for start, end in _gaps(path, dict(start=first, end=last), {**sources, **offered}):
            if len(offered) >= slots or end - start >= EXCERPT_LINES:
                continue
            body = "".join(lines[start - 1:end])
            size = len(body.encode())
            additional = path in explicit and path not in partial
            if size > budget or (additional and size > carry) or not body.strip():
                continue
            offered[f"{path}#L{start}-L{end}"] = dict(sha256=rows[path]["sha256"], content=body,
                excerpt=dict(start=start, end=end, total_lines=len(lines)))
            budget -= size
            if additional:
                carry -= size
    return offered
