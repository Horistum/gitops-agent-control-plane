"""Small shared navigation index rebuilt from the active Git revision."""
from __future__ import annotations

import ast
import re

from .io import canonical
from .project_contract_sources import _Modules, _imports
from .project_navigation import _eligible
from .project_repairs import coordinated
from .prompts import PROJECT_PROFILE


MAX_BYTES = 1_280


def _declarations(body):
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node.name, node
        elif isinstance(node, ast.ClassDef):
            for fn in node.body:
                if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    yield node.name + "." + fn.name, fn


def _references(fn):
    for call in ast.walk(fn):
        if isinstance(call, ast.Call):
            if isinstance(call.func, ast.Name):
                yield call.func.id
            elif isinstance(call.func, ast.Attribute):
                yield call.func.attr


def _locations(graph, roots, terms):
    """Offer exact name matches followed by one hop of possible call targets."""
    declarations = {}
    peers = {}
    reads = set()
    for path in roots:
        body = graph.load(path)
        declarations[path] = list(_declarations(body))
        for name, fn in declarations[path]:
            if fn.name in terms or name in terms:
                yield path, name, fn
                reads.update(_references(fn))
        for node in body:
            for alias, (module, symbol) in _imports(path, node):
                peer = str(module.with_suffix(".py"))
                if peer in graph.tree and peer not in roots:
                    peers.setdefault(peer, set()).add((alias, symbol))
    if not reads:
        return
    # Prefer directly referenced imports, then siblings which might define
    # the receiver of an attribute call. No dynamic receiver is inferred.
    order = sorted(peers, key=lambda p: (not any(a in reads for a, _ in peers[p]), p))
    for path in order[:10]:
        declarations[path] = list(_declarations(graph.load(path)))
    for path, entries in declarations.items():
        names = {s for a, s in peers.get(path, ()) if a in reads}
        for name, fn in entries:
            if (fn.name in reads or name in names) and fn.name not in terms:
                yield path, name, fn


def navigation(engine, payload):
    """Limit hints to noncritical initial roles. No stored proposal or hidden test is shared."""
    task = engine.task
    if (payload["phase"] not in {"architect", "test_design", "developer", "tester"}
            or payload["retrieval"].get("codex_profile") != PROJECT_PROFILE
            or not task or not coordinated(engine.policy) or not _eligible(engine)
            or task.get("context_rounds") or task.get("repairs") or task.get("frozen_tests")
            or task.get("supplement") or task.get("consultations")):
        return {}
    roots = list(dict.fromkeys(q.rsplit("#L", 1)[0] for q, row in payload["sources"].items()
                               if row.get("content") and q.rsplit("#L", 1)[0].endswith(".py")))
    allowed = set(task.get("working_set") or engine.policy["allowed_paths"])
    # Use only owner terms to seed the index. Imported declarations are
    # navigation targets, never additional edit permissions.
    terms = set(re.findall(r"\b\w{4,}\b", engine.goal["objective"]))
    roots = sorted(roots, key=lambda p: (p not in allowed, p))[:8]
    if not roots or not terms:
        return {}
    graph = _Modules(engine)
    graph.working.update(allowed.intersection(roots))
    index = {}
    for path, name, fn in _locations(graph, roots, terms):
        if len(name) > 96 or fn.end_lineno - fn.lineno >= 400:
            continue
        row = [name, fn.lineno, fn.end_lineno]
        if row not in index.get(path, ()):
            candidate = {**index, path: [*index.get(path, ()), row]}
            if len(canonical(candidate)) > MAX_BYTES:
                break
            index = candidate
    return index
