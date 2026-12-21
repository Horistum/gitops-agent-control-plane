"""Operational Git paths and explicit, versioned edit policy."""
from fnmatch import fnmatchcase

from control_plane_core import path_allowed

from .io import Closed, Unavailable

LEGACY = "legacy-v1"
SEGMENTS = "segments-v2"
GROUPS = ("allowed_paths", "test_paths", "protected_paths", "critical_paths")
_RESERVED = {".github", ".agent-control", "AGENTS.md"}


def valid_path(path):
    """Path grammar is independent of wildcard syntax and write authority."""
    return (isinstance(path, str) and "\\" not in path
            and not any(ord(ch) < 32 or ord(ch) == 127 for ch in path)
            and all(part not in ("", ".", "..", ".git") for part in path.split("/")))


def _validate_group(name, patterns):
    if not isinstance(patterns, (list, tuple)):
        raise Closed(f"Expected a list of {name} patterns")
    for index, pattern in enumerate(patterns):
        if not valid_path(pattern) or any("**" in p and p != "**" for p in pattern.split("/")):
            raise Closed(f"Invalid {name}[{index}]. Use repository-relative segments and standalone **")


def validate_patterns(policy):
    if policy.get("path_syntax", LEGACY) == LEGACY:
        return
    if policy["path_syntax"] != SEGMENTS:
        raise Closed("Unknown path syntax")
    for group in GROUPS:
        _validate_group(group, policy[group])


def _match(parts, pattern):
    """Track matching path prefixes iteratively, even for adjacent recursive globs."""
    reachable = {0}
    for token in pattern.split("/"):
        if token == "**":
            # Any number of complete segments, including zero.
            reachable = range(min(reachable), len(parts) + 1)
        else:
            reachable = {i + 1 for i in reachable if i < len(parts) and fnmatchcase(parts[i], token)}
            if not reachable:
                return False
    return len(parts) in reachable


def _matches(path, patterns, syntax):
    if syntax == LEGACY:
        return path_allowed(path, patterns)
    if syntax != SEGMENTS:
        raise Closed("Unknown path syntax")
    parts = path.split("/")
    return any(_match(parts, pattern) for pattern in patterns)


def edit_scope(policy, *, tester):
    """Identical arguments at planning, staging, validation and commit boundaries."""
    return {"allowed": policy["test_paths"] if tester else policy["allowed_paths"],
            "protected": policy["protected_paths"] + ([] if tester else policy["test_paths"]),
            "path_syntax": policy.get("path_syntax", LEGACY)}


def may_write(path, *, allowed, protected, path_syntax=LEGACY):
    # GitRepository also accepts direct callers without a full validated policy.
    if path_syntax == SEGMENTS:
        _validate_group("allowed", allowed)
        _validate_group("protected", protected)
    return (valid_path(path) and _RESERVED.isdisjoint(path.split("/"))
            and _matches(path, allowed, path_syntax) and not _matches(path, protected, path_syntax))


def is_critical(path, policy):
    return _matches(path, policy["critical_paths"], policy.get("path_syntax", LEGACY))


def path_report(policy):
    """Read-only migration preview over the exact local base, without a network fetch."""
    from .git import GitRepository
    report = {"syntax": policy.get("path_syntax", LEGACY), "scope": "tracked-base-files"}
    try:
        validate_patterns({**policy, "path_syntax": SEGMENTS})
    except Closed as exc:
        return {**report, "status": "incompatible_patterns", "reason": str(exc)}
    repo = GitRepository(policy["product"], policy["base_branch"])
    try:
        revision = repo.resolve("refs/heads/" + repo.branch)
        files = repo.tree(revision)
    except (Closed, Unavailable, OSError, UnicodeError):
        return {**report, "status": "unavailable"}
    counts = dict.fromkeys(GROUPS, 0)
    examples = []
    differences = 0
    for path in files:
        before = [key for key in GROUPS if _matches(path, policy[key], LEGACY)]
        after = [key for key in GROUPS if _matches(path, policy[key], SEGMENTS)]
        if before == after:
            continue
        differences += 1
        for group in set(before) ^ set(after):
            counts[group] += 1
        if len(examples) < 20:
            examples.append({"path": path, LEGACY: before, SEGMENTS: after})
    return {**report, "status": "compared", "base": revision, "scanned": len(files),
            "different": differences, "by_group": counts, "examples": examples}
