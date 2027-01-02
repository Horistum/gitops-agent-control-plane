"""Supply the implementation behind a disputed API on the first repair turn.

Findings select among definitions reachable through candidate imports. Neither
a path in a finding nor a method name authorizes opening an arbitrary module.
These are read-only navigation aids, subject to normal delivery admission.
"""
from __future__ import annotations

import ast
from pathlib import PurePosixPath
import re

from .git import EXCERPT_LINES
from .project_contract_sources import _Modules, _imports
from .project_repairs import coordinated
from .project_windows import _gaps

MAX_BYTES = 12_000
_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)


def _references(path, nodes):
    """Only direct sibling imports, including lazy imports in a named operation."""
    for node in nodes:
        for local, (module, name) in _imports(path, node):
            if module.parent == PurePosixPath(path).parent and not module.name.endswith("_test"):
                yield str(module.with_suffix(".py")), name, local


def _start(fn):
    return fn.decorator_list[0].lineno if fn.decorator_list else fn.lineno


def _anchored(text, path, fn):
    anchor = r"(?<![\w./-])" + re.escape(path) + r"(?::|#L)([1-9][0-9]{0,6})\b"
    return any(_start(fn) <= int(n) <= fn.end_lineno for n in re.findall(anchor, text))


def _calls(nodes):
    return {n.func.attr for n in nodes if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}


def _methods(graph, path, symbol, alias, calls, text):
    """Expand a cited method to sibling calls and one layer of local helpers."""
    if path in graph.working or not any(word in text for word in (symbol, alias, path)):
        return
    classes = [n for n in graph.load(path) if isinstance(n, ast.ClassDef) and n.name == symbol]
    if len(classes) != 1:
        return
    methods = [n for n in classes[0].body if isinstance(n, _FUNCTION)]
    named = set(re.findall(r"\b(\w+)\.(\w+)\b", text))
    disputed = {m for m in methods if m.name in calls and (
        (symbol, m.name) in named or (alias, m.name) in named or _anchored(text, path, m))}
    if not disputed:
        return
    helpers = set()
    for method in methods:
        if method.name in calls:
            yield 0 if method in disputed else 2, path, method
            helpers.update(_calls(ast.walk(method)))
    for fn in methods:
        if fn.name in helpers and fn.name not in calls:
            yield 3, path, fn


def _targets(graph, working, objective, text):
    """Follow at most one owner- or finding-named API beyond working modules."""
    names = set(re.findall(r"\b\w{4,}\b", text))
    terms = names | set(re.findall(r"\b\w{4,}\b", objective))
    for root in sorted(working)[:4]:
        nodes = [node for top in graph.load(root) for node in ast.walk(top)]
        invoked = {n.func.id for n in nodes if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        calls = _calls(nodes)
        for path, name, local in dict.fromkeys(_references(root, nodes)):
            if path in graph.working or (path not in text and not {name, local} & terms):
                continue
            yield from _methods(graph, path, name, local, calls, text)
            if local not in invoked:
                continue
            body = graph.load(path)
            apis = [n for n in body if isinstance(n, _FUNCTION) and n.name == name]
            if len(apis) != 1:
                continue
            api, = apis
            # A module can import several readers exposing the same method.
            # Require a reference to the imported name inside this operation.
            operation = list(ast.walk(api))
            used = {n.id for n in operation if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
            peers = dict.fromkeys(_references(path, [*body, *operation]))
            called = _calls(operation)
            linked = False
            for peer, symbol, alias in peers:
                if alias not in used:
                    continue
                for target in _methods(graph, peer, symbol, alias, called, text):
                    linked = True
                    yield target
            if linked or _anchored(text, path, api) or {name, local} & names:
                yield 1, path, api


def dependencies(engine, regions, sources, feedback, slots, space):
    """Return exact Git ranges only, without copying prose or another role's sources."""
    task = engine.task
    if not coordinated(engine.policy) or feedback.get("head") != task["head"]:
        return {}
    if feedback.get("kind") == "production_checks" and feedback.get("phase") == "verify":
        text = feedback["detail"]
    else:
        text = " ".join(f["description"] for f in feedback.get("findings", ())
                        if f["kind"] in {"correctness", "security"})
    if not text:
        return {}
    graph = _Modules(engine)
    working = graph.working.intersection(r["path"] for r in regions)
    targets = {(rank, path, _start(fn), fn.end_lineno)
               for rank, path, fn in _targets(graph, working, engine.goal["objective"], text)}
    selected = {}
    for _, path, first, last in sorted(targets):
        if path in sources or last - first >= EXCERPT_LINES:
            continue
        row = graph.rows[path]
        lines = row["content"].splitlines(keepends=True)
        for start, end in _gaps(path, dict(start=first, end=last), {**sources, **selected}):
            part = "".join(lines[start-1:end])
            size = len(part.encode())
            if not part.strip() or size > space:
                continue
            selected[f"{path}#L{start}-L{end}"] = dict(sha256=row["sha256"], content=part,
                excerpt=dict(start=start, end=end, total_lines=len(lines)))
            space -= size
            if len(selected) == slots:
                return selected
    return selected
