"""Small, read-only retrieval views of one immutable product revision.

Byte limits apply to the entire canonical JSON value. Static Python names
are navigation aids only. No product modules are loaded or evaluated.
"""
from __future__ import annotations

import ast
from collections import ChainMap
import re
import warnings

from .git import safe_path, sha
from .io import Closed, canonical


def _budget(value):
    if type(value) is not int or value < 2:
        raise Closed("Source budget must accommodate a JSON object")


def _requests(values, size):
    if not isinstance(values, (list, tuple)) or len(values) > 64:
        raise Closed("Expected at most 64 source requests")
    for value in values:
        if (not isinstance(value, str) or not 1 <= len(value) <= size
                or re.search(r"[\r\n\x00\ud800-\udfff]", value)):
            raise Closed("Invalid or oversized source request")
    return list(dict.fromkeys(values))


def _reference(node):
    """Only direct names and attributes. Do not infer dynamic dispatch."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        return ".".join([node.id, *reversed(parts)])


class _Symbols(ast.NodeVisitor):
    def __init__(self):
        self.symbols = []
        self.imports = ChainMap()
        self.scope = ""
        self.calls = set()

    def visit_Import(self, node):
        for alias in node.names:
            self.imports[alias.asname or alias.name.split(".")[0]] = alias.name

    def visit_ImportFrom(self, node):
        prefix = "." * node.level + (node.module + "." if node.module else "")
        for alias in node.names:
            self.imports[alias.asname or alias.name] = prefix + alias.name

    def visit_Call(self, node):
        name = _reference(node.func)
        if name:
            self.calls.add(name)
        self.generic_visit(node)

    def visit_FunctionDef(self, node):
        parent, calls, imports = self.scope, self.calls, self.imports
        self.scope = f"{parent}.{node.name}" if parent else node.name
        self.calls = set()
        self.imports = imports.new_child()
        start = min([node.lineno] + [item.lineno for item in node.decorator_list])
        self.symbols.append((self.scope, start, node.end_lineno, self.calls, self.imports))
        self.generic_visit(node)
        self.scope, self.calls, self.imports = parent, calls, imports

    visit_ClassDef = visit_AsyncFunctionDef = visit_FunctionDef

    def describe(self, term, line):
        """Prefer exact declarations, then nested call sites, then partial names."""
        choices = []
        for symbol, start, end, calls, aliases in self.symbols:
            if symbol == term or symbol.endswith("." + term):
                rank = 0
            elif any(call == term or call.endswith("." + term) for call in calls):
                rank = 1
            elif term in symbol:
                rank = 2
            elif line and start <= line <= end:
                rank = 3
            else:
                continue
            choices.append((rank, end - start, start, end, symbol, calls, aliases))
        if not choices:
            return None
        rank, _, start, end, symbol, calls, aliases = min(choices, key=lambda row: row[:5])
        imports = {aliases[name] for call in calls if (name := call.split(".")[0]) in aliases}
        info = {"symbol": symbol, "calls": sorted(calls)[:8], "imports": sorted(imports)[:8]}
        if len(calls) > 8 or len(imports) > 8:
            info["dependencies_truncated"] = True
        if end - start > 399:
            center = line if line and start <= line <= end else start
            start, end = max(start, center - 12), min(end, center + 24)
        return rank, start, end, info


class SourceIndex:
    """Lazy symbol index. Never share retrieval history between revisions."""

    def __init__(self, repo, revision):
        self.repo = repo
        if not isinstance(revision, str):
            raise Closed("Expected exact Git revision")
        self.revision = sha(revision)
        self.tree = repo.tree(self.revision)
        self.paths = sorted(self.tree)
        self._symbols = {}

    def inventory(self, max_bytes=3000):
        """List paths across top-level directories, even for large products."""
        _budget(max_bytes)
        groups = {}
        for path in self.paths:
            folder = path.split("/", 1)[0] + "/" if "/" in path else ""
            groups.setdefault(folder, []).append(path)
        view = {"directories": [], "paths": [], "total": len(self.paths), "truncated": False}
        free = max_bytes - len(canonical(view))
        if free < 0:
            return {}
        directory_budget = max_bytes // 3
        for directory in sorted(groups):
            if directory:
                cost = len(canonical(directory)) + bool(view["directories"])
                if cost <= min(free, directory_budget):
                    view["directories"].append(directory)
                    directory_budget -= cost
                    free -= cost
        # Round-robin to avoid an alphabetically early package filling the view.
        paths = sorted((i, path) for group in groups.values() for i, path in enumerate(group))
        for _, path in paths:
            cost = len(canonical(path)) + bool(view["paths"])
            if cost <= free:
                view["paths"].append(path)
                free -= cost
        view["truncated"] = len(view["paths"]) != len(self.paths)
        return view

    def _python(self, path):
        if path not in self._symbols:
            source = self.repo.context(self.revision, [path], 128_000)[path].get("content")
            index = _Symbols()
            if source:
                try:
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore", SyntaxWarning)
                        index.visit(ast.parse(source))
                except (SyntaxError, RecursionError, ValueError, OverflowError):
                    index = _Symbols()  # A literal hit is still usable.
            if len(self._symbols) == 32:
                del self._symbols[next(iter(self._symbols))]
            self._symbols[path] = index
        return self._symbols[path]

    def _lines(self, term):
        # NUL delimiters keep colons in paths unambiguous. Return only the
        # matched bytes so an arbitrary source line is never decoded or sent.
        observed = self.repo.command("grep", "--no-color", "--no-column", "--no-heading",
                                     "-z", "-n", "-I", "-F", "-o", "-m", "1",
                                     "-e", term, self.revision, "--", check=False)
        if observed.returncode not in (0, 1):
            raise Closed("Source search failed")
        lines = {}
        for row in observed.stdout.split(b"\n"):
            if row:
                name, number, _ = row.split(b"\0", 2)
                path = name.decode().removeprefix(self.revision + ":")
                if path not in self.tree:
                    raise Closed("Search result outside source revision")
                lines.setdefault(path, int(number))
        return lines

    def _hits(self, term):
        lines = self._lines(term)
        name = term.casefold()
        paths = set(lines) | {path for path in self.paths if name in path.casefold()}
        if term not in self.tree and re.fullmatch(r"\w+(?:\.\w+)+", term):
            # Keep only verified declarations from a class-qualified search.
            declarations = self._lines("def " + term.rsplit(".", 1)[1] + "(")
            for path, number in list(declarations.items())[:24]:
                if path.endswith((".py", ".pyi")):
                    result = self._python(path).describe(term, number)
                    if result and result[0] == 0:
                        lines.setdefault(path, number)
                        paths.add(path)
        hits = []
        for path in sorted(paths, key=lambda p: (p != term, p not in lines, p))[:24]:
            line = lines.get(path)
            start, end = (max(1, line - 8), line + 16) if line else (1, 40)
            rank, info = (0 if path == term else 4), {}
            if path.endswith((".py", ".pyi")):
                index = self._python(path)
                result = index.describe(term, line)
                if result:
                    rank, start, end, info = result
                elif not line:
                    info = {"symbols": [item[0] for item in index.symbols[:8]],
                            "imports": sorted(set(index.imports.values()))[:8]}
            hit = {"path": path, "excerpt": f"{path}#L{start}-L{end}", **info}
            hits.append((rank, path, hit))
        return len(paths), [hit for _, _, hit in sorted(hits)]

    def search(self, terms, max_bytes=5000):
        """Share the budget across queries before adding secondary matches."""
        _budget(max_bytes)
        view, rows = {}, {}
        for term in _requests(terms, 200):
            total, matches = self._hits(term)
            view[term] = {"matches": [], "total_files": total, "truncated": False}
            if len(canonical(view)) > max_bytes:
                del view[term]
                continue
            rows[term] = matches
        free = max_bytes - len(canonical(view))
        for i in range(max(map(len, rows.values()), default=0)):
            for term, matches in rows.items():
                if i >= len(matches):
                    continue
                hit = matches[i]
                target = view[term]["matches"]
                cost = len(canonical(hit)) + bool(target)
                if cost > free:
                    hit = {"path": hit["path"], "excerpt": hit["excerpt"]}
                    cost = len(canonical(hit)) + bool(target)
                if cost <= free:
                    target.append(hit)
                    free -= cost
        for group in view.values():
            group["truncated"] = len(group["matches"]) < group["total_files"]
        return view

    def context(self, files, max_bytes=12000):
        """Return whole requested files or explicit #Lx-Ly ranges, never silent slices."""
        _budget(max_bytes)
        files = _requests(files, 4096)
        for query in files:
            match = re.fullmatch(r"(.+)#L([1-9][0-9]{0,8})-L([1-9][0-9]{0,8})", query)
            safe_path(match[1] if match else query)
            if (match and not 0 <= int(match[3]) - int(match[2]) < 400
                    or not match and "#L" in query and
                    (query not in self.tree or re.search(r"#L\d+-L\d+$", query))):
                raise Closed("Invalid source excerpt. Use path#Lx-Ly for at most 400 ordered lines")
        result = {}
        self._add_context(result, files, max_bytes)
        return result

    def _add_context(self, result, files, max_bytes):
        free = max_bytes - len(canonical(result))
        for query in files:
            overhead = len(canonical(query)) + 1 + bool(result)
            if overhead + len(canonical({"omitted": True})) > free:
                continue
            info = self.repo.context(self.revision, [query], max(0, free - overhead))[query]
            if "content" in info and overhead + len(canonical(info)) > free:
                info.update(omitted=True, bytes=len(info.pop("content").encode()))
            if overhead + len(canonical(info)) > free:
                info = {"omitted": True}
            cost = overhead + len(canonical(info))
            if cost <= free:
                result[query] = info
                free -= cost

    def resolve(self, files, terms, max_bytes=16000):
        """Bundle explicit source requests and first matching excerpts in one turn."""
        _budget(max_bytes)
        overhead = len(canonical({"sources": {}, "matches": {}})) - 2 * len(canonical({}))
        available = max_bytes - overhead
        if available < 4:
            raise Closed("Budget too small for a source bundle")
        sources = self.context(files, available - 2)
        matches = self.search(terms, min(5000, max(2, available // 4), available - len(canonical(sources))))
        budget = available - len(canonical(matches))
        # A requested whole file can exceed the limit. Still offer a matching
        # excerpt for it, without ever presenting the excerpt as the whole file.
        extra = {}
        for group in matches.values():
            if group["matches"]:
                hit = group["matches"][0]
                if "content" not in sources.get(hit["path"], {}) and hit["excerpt"] not in sources:
                    extra[hit["excerpt"]] = None
        self._add_context(sources, extra, budget)
        return {"sources": sources, "matches": matches}
