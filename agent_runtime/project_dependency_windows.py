"""Reopen small, complementary implementation windows in a fresh developer session."""
from __future__ import annotations

import ast
import re
import warnings

from .git import EXCERPT, EXCERPT_LINES
from .io import digest
from .project_focus import _window_rows, _windows
from .project_restore import Hunk
from .project_windows import _gaps


def _module(text):
    if re.search(r"[\v\f\x1c-\x1e\x85\u2028\u2029]", text):
        return []
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return ast.parse(text).body
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return []


def _api_reads(chosen, objective):
    """Direct method calls and mapping reads inside an owner-named operation."""
    names = set(re.findall(r"\b\w{4,}\b", objective))
    calls, fields = set(), set()
    for path, row in chosen.items():
        if not path.endswith(".py") or row.get("excerpt"):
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


def _peer(text, calls, fields):
    """Prefer a called method and a writer of its contract to an arbitrary prefix."""
    if not calls or len(fields) < 2:
        return []
    parts = []
    for cls in _module(text):
        if not isinstance(cls, ast.ClassDef):
            continue
        methods = [n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        called = [n for n in methods if n.name in calls]
        if not called:
            continue
        producers = []
        for fn in methods:
            written = {n.slice.value for n in ast.walk(fn) if isinstance(n, ast.Subscript)
                       and isinstance(n.ctx, ast.Store) and isinstance(n.slice, ast.Constant)}
            if len(written & fields) >= 2:
                producers.append(fn)
        if producers:
            for fn in methods:
                if fn in called or fn in producers or fn.name == "__init__":
                    start = cls.lineno if fn is cls.body[0] else min(
                        [fn.lineno, *(n.lineno for n in fn.decorator_list)])
                    parts.append((start, fn.end_lineno))
    return parts if len(parts) <= 4 else []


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


def _working_ranges(path, text, lines, spans, switches):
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
        return [(start + 1, end) for start, end, _, body in _windows(text, anchors, targeted=True, margin=0)
                if len(body.encode()) <= 6_000 and "def " in body]
    except (SyntaxError, ValueError, RecursionError, OverflowError):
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


def developer_dependencies(engine, seen, sources, chosen, slots, budget):
    """Offer only absent lines from this revision. Explicit reads are packed first.

    The planner can provide initial working files. On subsequent turns use
    the developer's own initial windows and latest observations only, never
    an inferred new path, a test plan or a different role's lookup history.
    """
    task = engine.task
    followup = bool(task.get("context_rounds"))
    entries = seen["entries"]
    if not entries or slots <= len(chosen) or budget <= 0:
        return chosen
    selectors = list(seen["sources"])
    if followup:
        selectors = list(dict.fromkeys(entries[0]["source_paths"] + entries[-1]["source_paths"]))
    working = task["working_set"]
    # A recent dependency tail can otherwise disappear when the next
    # explicit lookup concerns a different file. Never infer a new sibling.
    partial = {q.rsplit("#L", 1)[0]: q for q, row in chosen.items() if row.get("excerpt")}
    paths = sorted(set(working) | partial.keys())
    paths = [p for p in paths if p.endswith(".py") and p not in sources
             and any(q == p or q.startswith(p + "#L") for q in selectors)]
    if not paths:
        return chosen
    calls, fields = _api_reads(chosen, engine.goal["objective"]) if partial else (set(), set())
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
        known = list(_observations(path, lines, row["sha256"], seen["sources"], selectors))
        if not known:
            continue
        if path in working:
            targets = _working_ranges(path, text, lines, task["edit_regions"]["spans"], switches)
        else:
            targets = _peer(text, calls, fields)
            if not targets and followup:
                targets = [(1, len(lines))]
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
            candidates.append((path in working, last - first, path, first, last, lines))
    for _, _, path, first, last, lines in sorted(candidates, key=lambda row: row[:5]):
        for start, end in _gaps(path, dict(start=first, end=last), {**sources, **offered}):
            if len(offered) >= slots or end - start >= EXCERPT_LINES:
                continue
            body = "".join(lines[start - 1:end])
            size = len(body.encode())
            if size > budget or not body.strip():
                continue
            offered[f"{path}#L{start}-L{end}"] = dict(sha256=rows[path]["sha256"], content=body,
                excerpt=dict(start=start, end=end, total_lines=len(lines)))
            budget -= size
    return offered
