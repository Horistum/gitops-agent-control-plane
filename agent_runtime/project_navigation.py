"""Small Git-only navigation aids for local project planning. Never import product code."""
from __future__ import annotations

import ast
from pathlib import PurePosixPath
import re
import warnings

from .git import EXCERPT_LINES
from .io import canonical, digest
from .paths import _matches, valid_path
from .project_repeats import explicit
from .project_repairs import coordinated

NAMED_BYTES = 8_000


def _eligible(engine):
    return eligible_navigation(engine.policy, engine.task)


def eligible_navigation(policy, task):
    return (policy.get("project_workflow", {}).get("delivery_economy") == "v1"
            and policy["reasoning"]["kind"] == "codex" and policy["reasoning"].get("worker") is None
            and task.get("risk") in {"low", "medium"} and not task.get("critical")
            and not task.get("candidate_critical_paths") and not task.get("revision_hunks"))


def named_dependency(engine, payload, *, import_sources=None):
    """Offer one local module exporting an API explicitly named by the owner.

    Stay inside the project, in a sibling of a supplied working file. There
    is no inference from model prose. The ledger prices this optional read.
    """
    sources, policy, task = payload["sources"], engine.policy, engine.task
    supplement = task.get("supplement")
    if (not _eligible(engine) or task.get("context_rounds")
            or (supplement and (payload["phase"] != "tester" or not import_sources))
            or task.get("requested_files") or payload.get("omitted_paths")
            or len(sources) >= policy["limits"]["context_files"]
            or any(row.get("omitted") for row in sources.values())):
        return {}
    budget = policy["limits"]["context_bytes"] - sum(len(r.get("content", "").encode()) for r in sources.values())
    if budget <= 0:
        return {}
    terms = set(re.findall(r"\b\w{4,}\b", engine.goal["objective"]))
    protected = policy["protected_paths"] + policy["test_paths"]
    roots = {PurePosixPath(p).parent for p in policy["test_paths"]} - {PurePosixPath(".")}
    files = set(task.get("working_set") or policy["allowed_paths"])
    seen = {key.rsplit("#L", 1)[0] for key in sources}
    names = set()
    # A tester may see only focused excerpts. Resolve imports against the
    # original Git modules, but check slots, bytes and duplicate paths using
    # the actual outgoing view. Never place the full modules back in it.
    modules = sources if import_sources is None else import_sources
    for path in sorted(files.intersection(modules, seen)):
        row = modules[path]
        text = row.get("content")
        if not path.endswith(".py") or not text or len(text) > 100_000 or row.get("excerpt"):
            continue
        if import_sources is not None and (digest(text.encode()) != row.get("sha256") or not any(
                source.get("sha256") == row["sha256"] and source.get("content")
                for key, source in sources.items() if key.rsplit("#L", 1)[0] == path)):
            continue
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                tree = ast.parse(text)
        except (ValueError, SyntaxError, RecursionError, OverflowError, MemoryError):
            continue
        for node in tree.body:
            if (not isinstance(node, ast.ImportFrom) or node.level != 1
                    or not node.module or not node.module.isidentifier()
                    or not any(a.name in terms or a.asname in terms for a in node.names)):
                continue
            name = PurePosixPath(path).with_name(node.module + ".py")
            if (str(name) in seen or name.name.startswith("test_") or not valid_path(str(name))
                    or any(p.startswith(".") for p in name.parts) or any(name.is_relative_to(r) for r in roots)
                    or _matches(str(name), protected, policy["path_syntax"])):
                continue
            names.add(str(name))
    if len(names) != 1:
        return {}
    name, = names
    if supplement:
        # A coverage correction can need the original API contract as well as
        # the frozen fixture. Reopen only an exact reviewer input on this head.
        from .project_incremental import review_inputs
        from .project_repeats import reviewed
        observations, prior = review_inputs(engine, payload, import_sources)
        if not reviewed(observations, name, prior.get(name, {}).get("sha256")):
            return {}
    row = engine.repo.context(task["head"], [name], min(budget, NAMED_BYTES))[name]
    if not row.get("content") or "\0" in row["content"] or (supplement and prior[name] != row):
        return {}
    return {name: row}


def _named_lines(text, terms):
    """Recognize declared operations and literal selectors, not incidental prose."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        tree = ast.parse(text)
    switches = {term for term in terms if term.startswith("--")}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # A public entry point and related operations can carry the
            # error boundary and output contract for a requested switch.
            public_match = (not node.name.startswith("_") and
                            (node.name.rsplit("_", 1)[-1] in terms or "--" + node.name.split("_", 1)[0] in switches))
            if node.name in terms or public_match or (switches and node.name == "main"):
                yield node.lineno - 1
        elif (isinstance(node, ast.Constant) and isinstance(node.value, str)
              and node.value in switches):
            yield node.lineno - 1
        elif isinstance(node, ast.Compare) and any(
                isinstance(value, ast.Constant) and value.value in terms for value in node.comparators):
            yield node.lineno - 1
        elif isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute)):
            target = node.func.id if isinstance(node.func, ast.Name) else node.func.attr
            # New switches have no exact literal yet. Retain the parser
            # declarations, without pulling in unrelated process arguments.
            if (target in terms or (switches and target in {"add_argument", "add_option"})
                    or (node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value in terms)):
                yield node.lineno - 1


def planning_repeats(engine, payload, previous):
    """Trim only optional lines of already fully observed Python files.

    Keep imports, top level, complete enclosing functions and their local
    helper closure. Exact identifier matches guide navigation only. A
    whole-file request, ambiguous read or final turn retains the full view.
    """
    from .project_focus import _windows
    from .project_restore import Hunk
    from .project_windows import supplied

    if (not previous or not _eligible(engine) or not payload["retrieval"].get("context_followups_remaining")
            or not engine.task.get("requested_files")):
        return
    # A search hit or short selector often lands in the CLI dispatch arm.
    # It must not pin the entire module if the focused view already supplies
    # every requested line. Whole files and owner-selected context stay pinned.
    requested = engine.task["requested_files"]
    pinned = explicit(engine.task)
    if coordinated(engine.policy):
        pinned = explicit({"context": engine.task.get("context", [])}) | set(requested)
        # Older pending requests may have kept a whole file for a short
        # selector. Rebuild that choice from Git, never from saved content.
        pending = engine.state.get("pending")
        if pending and pending["kind"] == "model":
            pinned.update(pending["request"]["payload"]["sources"])
    terms = set(re.findall(r"--[\w-]+|\b\w{4,}\b", engine.goal["objective"]))
    terms.update(term[2:] for term in tuple(terms) if term.startswith("--"))
    sources = payload["sources"]
    trimmed = []
    for path in sorted(set(sources).intersection(engine.policy["allowed_paths"]) - pinned):
        row = sources[path]
        text = row.get("content", "")
        seen = previous["sources"].get(path, {})
        if (not path.endswith(".py") or row.get("excerpt") or not 8000 <= len(text.encode()) <= 100_000
                or seen.get("excerpt") or seen.get("truncated") or seen.get("sha256") != row.get("sha256")
                or seen.get("observed_sha256") != row.get("sha256") or row.get("sha256") != digest(text.encode())):
            continue
        try:
            matches = sorted(set(_named_lines(text, terms)))
            if not 0 < len(matches) <= 64:
                continue
            anchors = [Hunk("", path, i, i + 1, i, i + 1, "", "") for i in matches]
            windows = _windows(text, anchors, targeted=True, margin=0)
        except (ValueError, SyntaxError, RecursionError, OverflowError, MemoryError):
            continue
        if not windows or any(end - start > EXCERPT_LINES for start, end, _, _ in windows):
            continue
        parts = {f"{path}#L{start + 1}-L{end}": dict(content=body, sha256=row["sha256"],
                 excerpt=dict(start=start + 1, end=end, total_lines=total))
                 for start, end, total, body in windows}
        if (len(parts) + len(sources) - 1 > engine.policy["limits"]["context_files"]
                or not parts.keys().isdisjoint(sources)
                or any(not supplied(q, parts) for q in requested if q.startswith(path + "#L"))
                or len(canonical(parts)) + 1500 >= len(canonical(row))):
            continue
        del sources[path]
        sources.update(parts)
        trimmed.append(path)
    if trimmed:
        payload["retrieval"]["planning_excerpts"] = dict(
            paths=trimmed, note="Previously read files shown in part. Request full paths for missing interactions.")
