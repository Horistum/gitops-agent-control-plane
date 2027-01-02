"""Small Git excerpts connecting a planned Python API to its producers.

These are navigation hints, never declarations of valid data or additional edit
authority. Only follow static imports from the same commit, never Python's module
search path. The delivery gate decides which optional rows it can afford.
"""
from __future__ import annotations

import ast
from itertools import islice
from pathlib import PurePosixPath

from .io import digest
from .paths import _matches, valid_path
from .project_dependency_windows import _api_reads, _module, _observations, _peer, _producer_writes
from .project_windows import _gaps


def _imports(path, node):
    """No wildcards, computed paths, parent traversal or transitive search."""
    if (not isinstance(node, ast.ImportFrom) or not node.module or node.level > 1
            or len(node.module) > 240 or len(node.names) > 128):
        return
    root = PurePosixPath(path).parent if node.level else PurePosixPath()
    module = root.joinpath(*node.module.split("."))
    for item in node.names:
        if item.name.isidentifier() and len(item.name) <= 128:
            yield item.asname or item.name, (module, item.name)


class _Modules:
    """Bound even local work. No imports, tests or host filesystem reads."""

    def __init__(self, engine):
        policy = engine.policy
        self.repo, self.head = engine.repo, engine.task["head"]
        self.tree = self.repo.tree(self.head)
        self.blocked = [*policy["test_paths"], *policy["protected_paths"], *policy.get("critical_paths", ())]
        self.working = set(engine.task.get("working_set") or ())
        self.writable = policy["allowed_paths"]
        self.syntax = policy["path_syntax"]
        self.roots = {PurePosixPath(p).parent for p in policy["test_paths"]} - {PurePosixPath(".")}
        self.rows = {}
        self.parsed = {}
        self.remaining = 384_000

    def load(self, path):
        if path in self.parsed:
            return self.parsed[path]
        name = PurePosixPath(path)
        if (len(self.parsed) >= 20 or path not in self.tree or not valid_path(path)
                or name.suffix != ".py" or name.name.startswith("test_")
                or any(p.startswith(".") or p in {"tests", "test"} for p in name.parts)
                or any(name.is_relative_to(r) for r in self.roots)
                or _matches(path, self.blocked, self.syntax)
                or (path not in self.working and _matches(path, self.writable, self.syntax))):
            return []
        row = self.repo.context(self.head, [path], min(self.remaining, 100_000))[path]
        text = row.get("content", "")
        self.remaining -= len(text.encode())
        self.parsed[path] = []
        if text and digest(text.encode()) == row.get("sha256"):
            self.rows[path] = row
            self.parsed[path] = _module(text)
        return self.parsed[path]

    def resolve(self, module, name, *, reexport=True):
        """One direct definition or a single package re-export."""
        files = [str(module.with_suffix(".py")), str(module / "__init__.py")]
        matches = [p for p in files if p in self.tree]
        if len(matches) != 1 or matches[0] in self.working:
            return
        path, = matches
        body = self.load(path)
        for node in body:
            if isinstance(node, ast.FunctionDef) and node.name == name and node.end_lineno - node.lineno < 20:
                yield path, node.lineno, node.end_lineno
            if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict)
                    and any(isinstance(t, ast.Name) and t.id == name for t in node.targets)):
                yield path, node.lineno, node.end_lineno
            if reexport and path == files[1]:
                for local, target in _imports(path, node):
                    if local == name:
                        yield from self.resolve(*target, reexport=False)


def _observed(graph, path, observations):
    row = graph.rows[path]
    lines = row["content"].splitlines(keepends=True)
    return (1, len(lines)) in _observations(path, lines, row["sha256"], observations, observations)


def _consumer_imports(graph, sources, observations):
    """Only direct sibling imports from observed working files, in Git order."""
    for path in sorted(graph.working)[:4]:
        body = graph.load(path)
        if not body:
            continue
        observed = _observed(graph, path, observations)
        for node in body:
            if not isinstance(node, ast.ImportFrom) or node.level != 1:
                continue
            if not observed and not any(
                    q.rsplit("#L", 1)[0] == path and row.get("sha256") == graph.rows[path]["sha256"]
                    and row.get("excerpt", {}).get("start", 1) <= node.lineno
                    and row.get("excerpt", {}).get("end", node.end_lineno) >= node.end_lineno
                    for q, row in sources.items()):
                continue
            for _, (module, symbol) in _imports(path, node):
                sibling = str(module.with_suffix(".py"))
                if symbol[0].isupper() and sibling not in graph.working:
                    yield sibling


def _peers(graph, paths, calls, fields, observations, *, complete=None):
    """A verified, fully observed class must both read and write this operation's data."""
    for path in paths:
        body = graph.load(path)
        # A first planning lookup can contain the entire peer, even if the
        # model asked for L1-L400. Check the actual blob, not just its name.
        if not body or not ((complete and complete.get(path) == graph.rows[path]["content"])
                            or _observed(graph, path, observations)):
            continue
        for cls in body:
            if not isinstance(cls, ast.ClassDef):
                continue
            methods = [n for n in cls.body if isinstance(n, ast.FunctionDef)]
            readers = [fn for fn in methods if fn.name in calls]
            writers = {fn.name for fn in methods if _producer_writes(fn, fields)}
            if readers and writers:
                yield path, cls.name, readers, writers


def _guards(fn):
    for node in ast.walk(fn):
        if isinstance(node, ast.Compare) and isinstance(node.ops[0], (ast.In, ast.NotIn)):
            yield node, node.comparators[0]


def _dispatcher(graph, path, body, reader, writers):
    """Find a consumer constructing this exact peer and dispatching on a literal set."""
    names = {name for n in body for name, (m, symbol) in _imports(path, n)
             if (str(m.with_suffix(".py")), symbol) == reader}
    for cls in body:
        if not isinstance(cls, ast.ClassDef):
            continue
        attrs = {target.attr for n in ast.walk(cls) if isinstance(n, ast.Assign)
                 and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Name)
                 and n.value.func.id in names for target in n.targets if isinstance(target, ast.Attribute)}
        if not attrs:
            continue
        for fn in cls.body:
            if not isinstance(fn, ast.FunctionDef):
                continue
            for cmp, test in _guards(fn):
                if (isinstance(cmp.left, ast.Subscript) and isinstance(cmp.left.slice, ast.Constant)
                        and isinstance(test, (ast.Set, ast.Tuple)) and 3 <= len(test.elts) <= 24
                        and all(isinstance(s, ast.Constant) and isinstance(s.value, str) for s in test.elts)):
                    yield from _dispatch_rows(graph, path, body, fn, cmp, attrs, writers)
                    return


def _dispatch_rows(graph, path, body, fn, cmp, attrs, writers):
    field = cmp.left.slice.value
    updates = [n.lineno for n in ast.walk(fn)
               if (isinstance(n, ast.Subscript) and isinstance(n.ctx, ast.Store)
                   and isinstance(n.slice, ast.Constant) and n.slice.value == field)
               or (isinstance(n, ast.keyword) and n.arg == field)]
    if not updates:
        return
    yield path, cmp.lineno, min(max(cmp.end_lineno, *updates), cmp.lineno + 30)
    imports = dict(pair for n in body for pair in _imports(path, n))
    keys = {v.id for _, v in _guards(fn) if isinstance(v, ast.Name) and v.id in imports and v.id.isupper()}
    maps = [imports[key] for key in sorted(keys)[:2]]
    for target in maps:
        yield from graph.resolve(*target)

    # Inspect at most five delegated handlers. A repeated membership check
    # against the same imported declaration often contains the read-side guard.
    linked = dict.fromkeys(str(m.with_suffix(".py")) for n in ast.walk(fn)
                           for _, (m, _) in _imports(path, n))
    sites = {}
    for file in [path, *list(linked)[:5]]:
        if file in graph.working:
            continue
        nodes = graph.load(file)
        aliases = {name for n in nodes for name, target in _imports(file, n)
                   if target in maps}
        for node in nodes:
            if file != path and aliases and isinstance(node, ast.FunctionDef):
                for guard, value in _guards(node):
                    if (isinstance(value, ast.Name) and value.id in aliases
                            and guard.end_lineno - node.lineno < 25):
                        yield file, node.lineno, min(node.end_lineno, guard.end_lineno + 1)
                        break
            for call in ast.walk(node):
                if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                    continue
                owner = call.func.value
                if (call.func.attr in writers and isinstance(owner, ast.Attribute) and owner.attr in attrs
                        and call.args and isinstance(call.args[0], ast.Constant)
                        and isinstance(call.args[0].value, str) and len(call.args[0].value) <= 64):
                    sites.setdefault((call.func.attr, call.args[0].value),
                                     (file, call.lineno, call.args[0].end_lineno))
    yield from list(sites.values())[:8]


def _trace(graph, peer, paths):
    path, name, readers, writers = peer
    # Identity or normalization helpers compared by the observed reader.
    helpers = {v.func.id for fn in readers for test in ast.walk(fn) if isinstance(test, ast.Compare)
               for v in [test.left, *test.comparators] if isinstance(v, ast.Call) and isinstance(v.func, ast.Name)}
    imports = dict(pair for n in graph.load(path) for pair in _imports(path, n))
    for helper in sorted(helpers & imports.keys())[:2]:
        yield from graph.resolve(*imports[helper])
    for sibling in paths:
        if sibling != path:
            yield from _dispatcher(graph, sibling, graph.load(sibling), (path, name), writers)


def contract_rows(engine, sources, optional, observations):
    """Reconstruct exact declarations from Git, distinct from role observations."""
    calls, fields = _api_reads({**sources, **optional}, engine.goal["objective"])
    if not calls or len(fields) < 2:
        return {}
    graph = _Modules(engine)
    paths = list(dict.fromkeys(_consumer_imports(graph, sources, observations)))[:8]
    offered = {q.rsplit("#L", 1)[0] for q in [*sources, *optional]}
    if not offered.intersection(paths):
        return {}
    peers = list(_peers(graph, [p for p in paths if p in offered], calls, fields, observations))
    if len(peers) != 1:
        return {}
    return _windows(graph, _trace(graph, peers[0], paths), offered)


def _windows(graph, targets, offered, *, max_lines=33):
    result = {}
    remaining = 5_000
    for path, first, last in targets:
        if path in offered or last - first >= max_lines:
            continue
        row = graph.rows[path]
        lines = row["content"].splitlines(keepends=True)
        for start, end in _gaps(path, dict(start=first, end=last), result):
            text = "".join(lines[start-1:end])
            size = len(text.encode())
            if not text.strip() or size > remaining:
                continue
            query = f"{path}#L{start}-L{end}"
            result[query] = dict(sha256=row["sha256"], content=text,
                                 excerpt=dict(start=start, end=end, total_lines=len(lines)))
            remaining -= size
            if len(result) == 12:
                return result
    return result


def planning_contract(engine, sources):
    """Show producer declarations with the first API lookup, not a third request.

    If an unrelated later lookup displaced that producer, reopen only its
    observed reader and writer sites. Never promote optional reads to anchors.
    """
    from .context import context_revision
    from .project_context import _planning_targets

    task = engine.task
    previous = task.get("memory", {}).get("architect", {})
    if not previous.get("entries") or previous.get("revision") != context_revision(task, engine.state["policy_hash"]):
        return {}
    seen = previous["sources"]
    targets = set(_planning_targets(engine.policy))
    # Derive the operation only from a whole owner-named dependency that
    # already appeared in the initial Git view, never a new example or hit.
    initial = set(previous["entries"][0]["source_paths"]) - targets - set(task.get("context", ()))
    if len(initial) != 1:
        return {}
    api, = initial
    row = sources.get(api, {})
    if (not row.get("content") or not row.get("sha256") or row.get("excerpt")
            or seen.get(api, {}).get("sha256") != row["sha256"]
            or seen[api].get("observed_sha256") != row.get("sha256")):
        return {}
    calls, fields = _api_reads({api: row}, engine.goal["objective"])
    if not calls or len(fields) < 2:
        return {}
    graph = _Modules(engine)
    graph.working = targets
    paths = list(dict.fromkeys(_consumer_imports(graph, sources, seen)))[:8]
    offered = {q.rsplit("#L", 1)[0] for q in sources}
    complete = {q.rsplit("#L", 1)[0]: row["content"] for q, row in sources.items()
                if row.get("content") and digest(row["content"].encode()) == row.get("sha256")}
    eligible = complete.keys() | {q.rsplit("#L", 1)[0] for q in seen}
    peers = list(_peers(graph, [p for p in paths if p in eligible], calls, fields, seen, complete=complete))
    if len(peers) != 1:
        return {}
    peer, = peers
    path = peer[0]
    if path in complete and task["context_rounds"] == 1:
        # Small declarations beat isolated call sites. Do not fill the
        # remaining selector budget with individual lines of other handlers.
        return _windows(graph, islice(_trace(graph, peer, paths), 4), offered)
    if path in offered:
        return {}
    lines = graph.rows[path]["content"].splitlines(keepends=True)
    windows = _peer(graph.load(path), lines, calls, fields)
    return _windows(graph, ((path, a, b) for a, b in windows), offered, max_lines=100)
