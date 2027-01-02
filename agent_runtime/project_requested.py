"""Recover small, explicit dependency reads after the required evidence has been packed."""
from __future__ import annotations

import ast
import re

from .git import EXCERPT, EXCERPT_LINES
from .io import canonical, digest
from .paths import _matches, valid_path
from .project_dependency_windows import _api_reads, _module
from .project_map import _declarations
from .project_navigation import _eligible
from .project_windows import _gaps


TOTAL_BYTES = 6_000
ITEM_BYTES = 2_000


def _requests(policy, task, payload):
    """Recover only explicit omissions. Never substitute an edit target or owner input."""
    pinned = set(task.get("working_set", [])) | {q.rsplit("#L", 1)[0] for q in task.get("context", [])}
    pinned.update(payload["retrieval"].get("change_review", {}).get("changed", []))
    blocked = [*policy["allowed_paths"], *policy["test_paths"], *policy["protected_paths"],
               *policy.get("critical_paths", [])]
    for query in task["requested_files"]:
        part = EXCERPT.fullmatch(query)
        if part and payload["phase"] == "architect":
            continue
        path = part[1] if part else query
        if (not valid_path(path) or "#L" in path or path in pinned or not path.endswith(".py")
                or any(p.startswith(".") for p in path.split("/"))
                or _matches(path, blocked, policy["path_syntax"])):
            continue
        row = payload["sources"].get(query)
        if (row is None and query in payload.get("omitted_paths", ())) or (row and row.get("omitted")):
            yield query


def _choices(request, row, sources, terms, calls, api_calls):
    """Prefer a complete declaration referenced by this input to an arbitrary prefix."""
    text = row.get("content", "")
    data = text.encode()
    if not text or "\0" in text or len(data) > 100_000 or digest(data) != row.get("sha256"):
        return
    part = EXCERPT.fullmatch(request)
    path = part[1] if part else request
    lines = text.splitlines(keepends=True)
    visible = any(q.startswith(path + "#L") and r.get("content") for q, r in sources.items())
    if not part and not visible and len(data) <= ITEM_BYTES:
        yield path, row
    ranges = []
    for _, fn in _declarations(_module(text)):
        first = min([fn.lineno, *(n.lineno for n in fn.decorator_list)])
        last = fn.end_lineno
        if part and not (int(part[2]) <= first <= last <= int(part[3])):
            continue
        if last - first >= EXCERPT_LINES or (first == 1 and last == len(lines) and not visible):
            continue
        parts = set(fn.name.split("_"))
        priority = (fn.name in terms, fn.name in api_calls, len(terms & parts), fn.name.startswith("test_"),
                    fn.name in calls and not fn.name.startswith("__"))
        if any(priority):
            ranges.append((priority, first, last))
    for _, start, end in sorted(ranges, key=lambda x: x[0], reverse=True):
        # A previous search may already supply a part of this declaration.
        for first, last in _gaps(path, dict(start=start, end=end), sources):
            query = f"{path}#L{first}-L{last}"
            if query not in sources:
                yield query, dict(content="".join(lines[first - 1:last]), sha256=row["sha256"],
                                  excerpt=dict(start=first, end=last, total_lines=len(lines)))


def recover_reads(engine, payload, accept):
    """Offer one Git window per omitted dependency. Never displace a delivered line.

    The caller prices each enlarged request, or selects the previously admitted
    queries on replay. A partial read retains the original omission separately.
    """
    if payload["phase"] not in {"architect", "reviewer", "architect_accept"}:
        return
    task, policy = engine.task, engine.policy
    if not task or (not task.get("requested_files") and payload["phase"] == "architect") or not _eligible(engine):
        return
    limits = policy["limits"]
    sources = payload["sources"]
    used = sum(len(r.get("content", "").encode()) for r in sources.values())
    room = min(TOTAL_BYTES, limits["context_bytes"] - used)
    if room <= 0:
        return
    if not task.get("requested_files"):
        _review(engine, payload, room, accept)
        return
    paths = list(dict.fromkeys(_requests(policy, task, payload)))[:8]
    if not paths:
        _plan(engine, payload, room, accept)
        return
    terms = set(re.findall(r"\b\w{4,}\b", engine.goal["objective"]))
    calls = {name for row in sources.values()
             for name in re.findall(r"\b(\w{3,})\(", row.get("content", ""))}
    # Methods called by the exact API named in the owner's goal outrank
    # helpers incidentally used in the other modules in the same request.
    api_calls, _ = _api_reads(sources, engine.goal["objective"])
    files = list(dict.fromkeys(q.rsplit("#L", 1)[0] for q in paths))
    rows = engine.repo.context(task["head"], files, 384_000)
    for request in paths:
        if not room:
            break
        path = request.rsplit("#L", 1)[0]
        if sources.get(path, {}).get("content") or (
                request not in sources and len(sources) >= limits["context_files"]):
            continue
        priced = 0
        for query, source in _choices(request, rows[path], sources, terms, calls, api_calls):
            size = len(source["content"].encode())
            if not size or size > min(room, ITEM_BYTES):
                continue
            if priced == 2:  # Bound full envelope serialization even on large test modules.
                break
            priced += 1
            # Reuse the omission's slot. A smaller range must not erase the
            # fact that the original request could not be filled.
            candidate = dict(sources)
            candidate.pop(request, None)
            candidate[query] = source
            omitted = [p for p in payload.get("omitted_paths", ()) if p != request]
            if query != request:
                omitted.append(request)
            proposed = dict(payload, sources=candidate, omitted_paths=omitted)
            if len(canonical(proposed)) <= limits["context_bytes"] + 200_000 and accept(query, proposed):
                payload.update(sources=candidate, omitted_paths=omitted)
                sources = candidate
                room -= size
                break


def _review(engine, payload, room, accept):
    """Offer the readers called by the owner-named API before either blind review.

    Follow one statically imported sibling class at a time. Never use review
    output, speculative test fixtures, unobserved verdicts or working tree data.
    """
    from .project_contract_sources import _Modules, _imports, _windows
    from .project_repairs import coordinated
    from .prompts import PROJECT_PROFILE

    task, policy = engine.task, engine.policy
    limits = policy["limits"]
    sources = payload["sources"]
    if (payload["phase"] not in {"reviewer", "architect_accept"} or not coordinated(policy)
            or payload["retrieval"].get("codex_profile") != PROJECT_PROFILE
            or task.get("context_rounds") or not task.get("frozen_tests")
            or len(sources) >= limits["context_files"] or payload.get("omitted_paths")
            or any(not row.get("content") for row in sources.values())):
        return
    offered = {q.rsplit("#L", 1)[0] for q in sources}
    working = set(task.get("working_set") or ())
    imports = offered - working - set(policy["test_paths"]) - {
        q.rsplit("#L", 1)[0] for q in task.get("context", ())}
    if len(imports) != 1:
        return
    api, = imports
    if api not in sources or sources[api].get("excerpt"):
        return
    calls, _ = _api_reads({api: sources[api]}, engine.goal["objective"])
    if not calls:
        return
    graph = _Modules(engine)
    classes = {}
    terms = set(re.findall(r"\b\w{4,}\b", engine.goal["objective"]))
    for path in [api, *sorted(working & offered)[:4]]:
        for node in graph.load(path):
            # A local import may be guarded by an optional accounting mode.
            operation = (path == api and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                         and node.name in terms)
            for stmt in ast.walk(node) if operation else (node,):
                if isinstance(stmt, ast.ImportFrom) and stmt.level == 1:
                    for _, (module, symbol) in _imports(path, stmt):
                        peer = str(module.with_suffix(".py"))
                        if peer not in offered and symbol[0].isupper() and not symbol.isupper():
                            classes.setdefault(peer, set()).add(symbol)
    targets = []
    for path in list(classes)[:8]:
        for name, fn in _declarations(graph.load(path)):
            if name.partition(".")[0] in classes[path] and fn.name in calls:
                first = min([fn.lineno, *(n.lineno for n in fn.decorator_list)])
                targets.append((path, first, fn.end_lineno))
    _offer(_windows(graph, targets, offered, max_lines=64), payload, limits, room, accept)


def _plan(engine, payload, room, accept):
    """Price optional planning evidence only after required and direct reads."""
    from .project_contract_sources import planning_contract
    from .project_repairs import coordinated
    from .prompts import PROJECT_PROFILE

    task, limits = engine.task, engine.policy["limits"]
    if (payload["phase"] != "architect" or payload["retrieval"].get("codex_profile") != PROJECT_PROFILE
            or not coordinated(engine.policy) or not task.get("context_rounds")
            or task.get("repairs") or task.get("consultations")
            or task.get("frozen_tests") or task.get("head") != task.get("base")
            or len(payload["sources"]) >= limits["context_files"]):
        return
    _offer(planning_contract(engine, payload["sources"]), payload, limits, room, accept)


def _offer(windows, payload, limits, room, accept):
    """Price complete Git excerpts separately. An expensive first window may be skipped."""
    for query, source in windows.items():
        if len(payload["sources"]) >= limits["context_files"]:
            break
        size = len(source["content"].encode())
        if size > room:
            continue
        proposed = dict(payload, sources={**payload["sources"], query: source})
        if len(canonical(proposed)) <= limits["context_bytes"] + 200_000 and accept(query, proposed):
            payload["sources"] = proposed["sources"]
            room -= size
