"""Choose bounded test references from the controller's immutable project snapshot."""
from __future__ import annotations

from fnmatch import fnmatchcase
from pathlib import PurePosixPath
import re

from . import unittest_runner
from .context import context_revision
from .io import canonical, digest
from .paths import _matches, valid_path
from .project_repairs import autonomous, coordinated


SEED_FILES = 4
SEED_BYTES = 24_000


def _words(text):
    return set(re.findall(r"[^\W_]+", text.casefold()))


def _runner(commands):
    """Recognize only the bundled runner. Custom argv has no discovery contract."""
    if len(commands) != 1 or len(commands[0]) < 7:
        return None
    argv, = commands
    if argv[:3] != unittest_runner.command(".", "report.xml")[:3]:
        return None
    return argv[3:]


def _suite(runner, tree, working, terms):
    if not runner:
        return {}
    directory, _, extra, *patterns = runner
    # The first extra path is reserved for the new independent test, or ".".
    related = set(extra.split("\n")[1:])
    stems = {PurePosixPath(p).stem for p in working}
    modules = _words(" ".join(stems))
    ranks = {}
    for path in unittest_runner.discoverable_files(directory, tree):
        name = str(path)
        if name not in related and not any(fnmatchcase(path.name, p) for p in patterns):
            continue
        stem = path.stem.removeprefix("test_")
        words = _words(stem)
        ranks[name] = (path.name in patterns, len(words & terms), stem in stems,
                       len(words & modules), name in related)
    # Avoid arbitrary examples from a large suite with no matching names.
    return {p: rank for p, rank in ranks.items() if any(rank) or len(ranks) <= SEED_FILES}


def planning_test_paths(tree, policy, objective):
    """Offer example names without loading bodies or changing execution selectors."""
    runner = _runner(policy["execution"]["commands"])
    suite = _suite(runner, tree, policy["allowed_paths"], _words(objective))
    eligible = suite.keys() - set(policy["test_paths"])
    paths = sorted(eligible, key=lambda p: tuple(-score for score in suite[p]) + (p,))
    if coordinated(policy) and runner:
        # A narrowly selected run can still use examples of a named switch
        # or API from elsewhere in the same suite. Only list tracked names.
        terms = _words(" ".join(re.findall(r"--[\w-]+|\b\w+_\w+\b", objective)))
        terms = {word for word in terms if len(word) >= 3}
        excluded = policy["protected_paths"] + policy["test_paths"] + policy.get("critical_paths", [])

        def safe(path):
            return (valid_path(path) and len(path.encode()) <= 500 and "#L" not in path
                    and not any(p.startswith(".") for p in PurePosixPath(path).parts)
                    and not _matches(path, excluded, policy["path_syntax"]))

        paths = [p for p in paths if safe(p)]
        extra = {}
        if terms:
            for name in unittest_runner.discoverable_files(runner[0], tree):
                path = str(name)
                if path in suite or not name.name.startswith("test_") or not safe(path):
                    continue
                words = _words(name.stem[5:])
                matches = words & terms
                if matches:
                    extra[path] = (-len(matches), len(words), path)
        paths[4:4] = sorted(extra, key=extra.get)[:4]
        # Bound repeated navigation even for unusually long repository paths.
        paths = paths[:8]
        while len(canonical(paths)) > 1_000:
            paths.pop()
        return paths
    return [p for p in paths if len(p.encode()) <= 500][:8]


def _design_sources(task, policy_hash):
    """Use only the controller's observations of a completed plan for this item."""
    result = task.get("role_results", {}).get("test_design", {})
    if (result.get("verdict") != "ready" or result.get("base") != task["base"]
            or result.get("spec_hash") != task["spec_hash"]):
        return {}
    design = task.get("memory", {}).get("test_design", {})
    if design.get("revision") != context_revision(dict(task, head=result["head"]), policy_hash):
        return {}
    return {path: row for path, row in design["sources"].items() if row.get("observed_sha256")
            and row.get("observed_bytes") and row["observed_bytes"] <= SEED_BYTES}


def test_sources(repo, policy, task, *, objective, policy_hash):
    """Return paths only. The caller still applies normal source and request limits."""
    head = task["head"]
    tree = repo.tree(head)
    excluded = set(task["working_set"]) | set(policy["test_paths"])
    terms = _words(objective)
    suite = _suite(_runner(policy["execution"]["commands"]), tree, task["working_set"], terms)
    seen = _design_sources(task, policy_hash)
    available = tree.keys() - excluded
    test_roots = {PurePosixPath(p).parent for p in policy["test_paths"]} - {PurePosixPath(".")}

    def filename(path):
        return path.rsplit("#L", 1)[0] if seen.get(path, {}).get("excerpt") else path

    candidates = {p for p in suite.keys() | seen.keys() if filename(p) in available}
    # A designer can see a complete example and then a focused read of
    # that same blob. Let independent fixtures use the allowance first.
    # Keep the excerpt as fallback if the complete file no longer fits.
    fallbacks = set()
    if (autonomous(policy) and task.get("risk") in {"low", "medium"} and not task.get("critical")
            and not task.get("candidate_critical_paths")):
        fallbacks = {p for p in candidates if filename(p) != p and filename(p) in seen
                     and seen[p].get("sha256") == seen[filename(p)].get("observed_sha256")}

    def rank(path):
        source = filename(path)
        name = PurePosixPath(source)
        if path in suite:
            literal, goal, exact, common, related = suite[path]
        else:
            literal, exact, common, related = False, False, 0, False
            goal = len(_words(name.stem) & terms)
        # Prefer observed launchers and fixture helpers to unrelated source reads.
        launcher = tree[source][0] == "100755"
        fixture = any(name.is_relative_to(root) for root in test_roots)
        return (path in fallbacks, not literal, path not in seen, not launcher, not fixture,
                -goal, not exact, -common, not related, path)

    limits = policy["limits"]
    count = min(SEED_FILES, limits["context_files"])
    paths = sorted(candidates, key=rank)[:count * 2]
    if not paths:
        return []
    # Reopen at the candidate. A design hash alone is never current content.
    rows = repo.context(head, paths, min(SEED_BYTES, limits["context_bytes"]))
    chosen = []
    for path, row in rows.items():
        if path in fallbacks and filename(path) in chosen:
            continue
        if not row.get("content") or "\0" in row["content"]:
            continue
        if path not in suite:
            observed = seen[path]
            if (row["sha256"] != observed.get("sha256")
                    or digest(row["content"].encode()) != observed["observed_sha256"]):
                continue
        chosen.append(path)
    return chosen[:count]
