"""Bound the repeated reading of unchanged Python functions in a local project."""
from __future__ import annotations

import ast
import re
import warnings

from .git import EXCERPT_LINES
from .io import Closed, canonical, digest
from .project_restore import line_hunks


def _functions(nodes):
    # A nested definition belongs to its enclosing function. Keep that whole
    # unit together. Leave decorators, class bodies and top-level code visible.
    for node in nodes:
        if isinstance(node, ast.ClassDef):
            yield from _functions(node.body)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.decorator_list:
            # Decorators may span multiple lines before the first AST expression.
            yield node.lineno - 1, node.end_lineno, node.name


def _windows(text, hunks):
    """Omit only entire, unchanged functions. Never parse Git patch text as source."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        tree = ast.parse(text)
    lines = text.splitlines(keepends=True)
    # AST offsets count physical lines. Reject ambiguous splitlines boundaries.
    if re.search(r"[\v\f\x1c-\x1e\x85\u2028\u2029]", text):
        return []
    keep = set()
    for change in hunks:
        keep.update(range(max(0, change.new_start - 3), min(len(lines), change.new_end + 3)))
    functions = list(_functions(tree.body))
    # Keep the enclosing function and local helpers named by the changed lines
    # or by their enclosing function. This is navigation, never a proof of scope.
    for start, stop, _ in functions:
        if not keep.isdisjoint(range(start, stop)):
            keep.update(range(start, stop))
    names = set(re.findall(r"\w+", "".join(lines[i] for i in sorted(keep)) +
                           "".join(change.before for change in hunks)))
    windows = []
    left = 0
    for start, stop, name in functions:
        if name in names or not keep.isdisjoint(range(start, stop)):
            continue
        if start > left:
            windows.append((left, start))
        left = stop
    if left < len(lines):
        windows.append((left, len(lines)))
    return [(i, j, len(lines), "".join(lines[i:j])) for i, j in windows
            if not keep.isdisjoint(range(i, j)) or any(line.strip() for line in lines[i:j])]


def _excerpts(engine, path, source):
    text = source.get("content")
    if not text or not 8000 <= len(text.encode()) <= 100_000 or source.get("excerpt"):
        return {}
    if source["sha256"] != digest(text.encode()):
        raise Closed("Candidate source does not match the observed Git blob.")
    original = engine.repo.read(engine.task["base"], path)
    if not original or len(original) > 100_000:
        return {}
    try:
        hunks = line_hunks(path, original.decode(), text)
        if not hunks or len(hunks) > 64:
            return {}
        windows = _windows(text, hunks)
    except (Closed, SyntaxError, UnicodeError, RecursionError, ValueError, OverflowError):
        # Optional navigation must never hide an edit on an ambiguous input.
        return {}
    if any(stop - start > EXCERPT_LINES for start, stop, _, _ in windows):
        return {}
    return {f"{path}#L{start + 1}-L{stop}": dict(
        content=part, sha256=source["sha256"],
        excerpt=dict(start=start + 1, end=stop, total_lines=total))
        for start, stop, total, part in windows}


def focus_sources(engine, payload):
    """Keep the primary reviewer, challenge, critical work and all follow-ups in full."""
    task = engine.task
    review = payload["retrieval"].get("change_review", {})
    if (payload["phase"] not in {"tester", "architect_accept"} or not task
            or task.get("risk") not in {"low", "medium"} or task.get("critical")
            or task.get("context_rounds") or task.get("requested_files")
            or task.get("repairs") or not review.get("modified_patch") or review["truncated"]
            or review["head"] != task["head"] or review["base"] != task["base"]):
        return
    sources = payload["sources"]
    required = set(task.get("context", ())) | set(engine.policy["test_paths"])
    reduced = []
    for path in review["modified_originals"]:
        if (path in required or path not in sources or path not in task["working_set"]
                or not path.endswith(".py") or "#L" in path):
            continue
        parts = _excerpts(engine, path, sources[path])
        if (not parts or len(sources) + len(parts) - 1 > engine.policy["limits"]["context_files"]
                or not parts.keys().isdisjoint(sources)
                or len(canonical(parts)) + 1500 >= len(canonical(sources[path]))):
            continue
        del sources[path]
        sources.update(parts)
        reduced.append(path)
    if reduced:
        review["focused_files"] = reduced
        review["source_note"] = ("Excerpts omit unchanged functions. The patch includes all changed originals. "
                                 "If a follow-up is available, request full paths for missing interactions. "
                                 "Otherwise report any essential missing evidence as blocked.")
