"""Find small, read-only examples of a disputed field on the actual candidate.

Use syntax for navigation only. A producer, an enum and a consumer may disagree.
The developer still has to reconcile the evidence or request clarification.
"""
from __future__ import annotations

import ast
from pathlib import PurePosixPath
import re
import warnings

from .git import sha
from .paths import _matches, valid_path
from .project_navigation import _eligible

MAX_BYTES = 4000
MAX_SITES = 8


def _fields(feedback, regions):
    # A model cannot supply a path or a search expression. Intersect the issue
    # with plain field names that actually occur in an editable source region.
    mentioned = set()
    for finding in feedback.get("findings", ()):
        if finding["kind"] in {"security", "correctness"}:
            mentioned.update(re.findall(r"\b[A-Za-z_]\w{2,47}\b", finding["description"].casefold()))
    fields = {word for region in regions for word in re.findall(
        r"""["']([a-zA-Z_][a-zA-Z_0-9]{2,47})["']""", region["content"]) if word.casefold() in mentioned}
    return sorted(fields)[:3]


def _sites(text, fields):
    """Prefer declarations and membership checks over single producer examples."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(text)
    except (ValueError, SyntaxError, RecursionError, OverflowError, TypeError, MemoryError):
        return
    updates = {kw for node in ast.walk(tree) if isinstance(node, ast.Call)
               and isinstance(node.func, ast.Attribute) and node.func.attr == "update"
               for kw in node.keywords}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign, ast.Compare, ast.keyword, ast.ClassDef)):
            continue
        if node.end_lineno - node.lineno > 15:
            continue
        if isinstance(node, ast.keyword):
            if node not in updates:
                continue
            names = {node.arg}
        elif isinstance(node, ast.ClassDef):
            names = {node.name}
        elif isinstance(node, ast.Compare):
            if not any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops):
                continue
            names = _names(node.left)
        else:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = set().union(*(_names(t) for t in targets))
        fields_here = {f for f in fields if any(
            name and name.casefold() in (f.casefold(), f.casefold() + "s", f.casefold() + "es")
            for name in names)}
        if not fields_here:
            continue
        values = {s.value for s in ast.walk(node) if isinstance(s, ast.Constant)
                  and isinstance(s.value, str) and len(s.value) <= 64} - names
        if values:
            yield -len(values), node.lineno, node.end_lineno, fields_here, values


def _names(target):
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, ast.Attribute):
        return {target.attr}
    if isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant):
        return {target.slice.value} if isinstance(target.slice.value, str) else set()
    return set()


def sibling_paths(engine, working):
    """Read-only Python neighbors, excluding tests, hidden and protected paths."""
    policy, repo = engine.policy, engine.repo
    head = sha(engine.task["head"])
    roots = {PurePosixPath(p).parent for p in working if p.endswith((".py", ".pyi"))}
    tests = {PurePosixPath(p).parent for p in policy["test_paths"]} - {PurePosixPath(".")}
    excluded = policy["protected_paths"] + policy["test_paths"] + policy.get("critical_paths", [])
    paths = []
    for path in sorted(repo.tree(head)):
        name = PurePosixPath(path)
        if (name.parent in roots and name.suffix in {".py", ".pyi"} and not name.name.startswith("test_")
                and not name.stem.endswith("_test")
                and not any(p.startswith(".") or p in {"test", "tests"} for p in name.parts) and valid_path(path)
                and not any(name.is_relative_to(folder) for folder in tests)
                and not _matches(path, excluded, policy["path_syntax"]) and len(path.encode()) <= 500):
            paths.append(path)
    return paths


def _siblings(engine, regions, fields):
    repo, head = engine.repo, sha(engine.task["head"])
    paths = sibling_paths(engine, [row["path"] for row in regions])[:128]
    if not paths:
        return {}
    # Bound Git output by path count. No product modules are imported.
    args = [item for field in fields for item in ("-e", field)]
    result = repo.command("grep", "--no-color", "--no-textconv", "-l", "-z", "-i", "-I", "-F", *args, head, "--",
                          *(":(literal)" + p for p in paths), check=False)
    if result.returncode:
        return {}
    hits = set(result.stdout.split(b"\0"))
    selected = [p for p in paths if (head + ":" + p).encode() in hits]
    return repo.context(head, selected[:32], 512_000)


def repair_sources(engine, payload):
    """Return optional observed rows, never edits, free-form advice or policy."""
    task = engine.task
    regions = payload["retrieval"].get("editable_regions", [])
    feedback = (task.get("feedback") or [{}])[-1]
    if (not regions or not task.get("repairs") or task.get("requested_files")
            or not task.get("working_set") or engine.policy.get("project_workflow", {}).get("autonomous_repair") != "v1"
            or feedback.get("repair_target") != "developer" or not _eligible(engine)):
        return {}
    sources = payload["sources"]
    limits = engine.policy["limits"]
    slots = min(MAX_SITES, limits["context_files"] - len(sources))
    room = limits["context_bytes"] - sum(
        len(row.get("content", "").encode()) for row in [*regions, *sources.values()])
    if slots <= 0 or room <= 0:
        return {}
    from . import project_repair_dependencies
    context = project_repair_dependencies.dependencies(
        engine, regions, sources, feedback, slots, min(room, project_repair_dependencies.MAX_BYTES))
    pending = engine.state.get("pending")
    # Old requests contained field examples only. Reconstruct their exact
    # selection from Git if no new definition was admitted on the first pass.
    if context and (not pending or pending["kind"] != "model"
                    or not context.keys().isdisjoint(pending["request"]["payload"]["sources"])):
        return context
    space = min(MAX_BYTES, room)
    fields = _fields(feedback, regions)
    if not fields:
        return {}
    candidates = []
    for path, row in _siblings(engine, regions, fields).items():
        text = row.get("content")
        if (not text or len(text.encode()) > 100_000 or path in sources
                or re.search(r"[\0\v\f\x1c-\x1e\x85\u2028\u2029]", text)):
            continue
        lines = text.splitlines(keepends=True)
        for rank, start, end, names, values in _sites(text, fields):
            if any(q.startswith(path + "#L") and r.get("content") and r["excerpt"]["start"] <= start
                   and end <= r["excerpt"]["end"] for q, r in sources.items()):
                continue
            part = "".join(lines[start - 1:end])
            snippet = dict(content=part, sha256=row["sha256"],
                           excerpt=dict(start=start, end=end, total_lines=len(lines)))
            candidates.append((rank, path, start, end, snippet, {(f, v) for f in names for v in values}))
    result, observed = {}, set()
    for _, path, start, end, row, values in sorted(candidates, key=lambda x: x[:4]):
        size = len(row["content"].encode())
        if size > space or values <= observed:
            continue
        result[f"{path}#L{start}-L{end}"] = row
        observed.update(values)
        space -= size
        if len(result) == slots:
            break
    return result
