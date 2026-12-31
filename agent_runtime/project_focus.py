"""Bound the repeated reading of unchanged Python functions in a local project."""
from __future__ import annotations

import ast
import re
import warnings

from control_plane_core import fingerprint

from .git import EXCERPT_LINES
from .io import Closed, canonical, digest
from .project_repeats import explicit, focus_frozen, reviewed, reviewer_reads
from .project_repairs import repaired, separate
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


def _selector(test):
    """Simple literal dispatch guards, used only to rank helper dependencies."""
    if not (isinstance(test, ast.Compare) and isinstance(test.left, ast.Name) and len(test.ops) == 1):
        return None
    right, op = test.comparators[0], test.ops[0]
    if isinstance(op, ast.Eq):
        values = [right]
    elif isinstance(op, ast.In) and isinstance(right, (ast.List, ast.Tuple, ast.Set)):
        values = right.elts
    else:
        return None
    if values and all(isinstance(v, ast.Constant) and type(v.value) is str for v in values):
        return test.left.id, {v.value for v in values}


def _helper_references(tree, hunks, lines):
    """Ignore helper names exclusive to other unchanged dispatch arms.

    The arms and enclosing functions themselves stay visible. Only an unchanged
    helper *body* in an already fully reviewed blob can lose its automatic read.
    Never elide a reference from a guard, a common path or a changed statement.
    """
    edited = set()
    for h in hunks:
        edited.update(range(h.new_start, max(h.new_end, h.new_start + 1)))
    references = lines.copy()
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        arms = []
        for node in fn.body:
            while isinstance(node, ast.If):
                selector = _selector(node.test)
                if selector and isinstance(node.body[-1], (ast.Return, ast.Raise)):
                    body = range(node.test.end_lineno, node.body[-1].end_lineno)
                    affected = not edited.isdisjoint(range(node.lineno - 1, body.stop))
                    arms.append((*selector, body, affected))
                node = node.orelse[0] if len(node.orelse) == 1 else None
        touched = {}
        for name, labels, _, affected in arms:
            if affected:
                touched.setdefault(name, set()).update(labels)
        for name, labels, span, _ in arms:
            if name in touched and labels.isdisjoint(touched[name]):
                for i in span:
                    references[i] = ""
    return references


def _windows(text, hunks, *, targeted=False, margin=3):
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
        keep.update(range(max(0, change.new_start - margin), min(len(lines), change.new_end + margin)))
    functions = list(_functions(tree.body))
    # Keep enclosing functions and walk through local helpers, including
    # validators called indirectly. Resolve each name once, even in cycles or
    # when several classes use the same method name. This is navigation only.
    helpers = {}
    for start, stop, name in functions:
        helpers.setdefault(name, []).append((start, stop))
        if not keep.isdisjoint(range(start, stop)):
            keep.update(range(start, stop))
    references = _helper_references(tree, hunks, lines) if targeted else lines
    names = set(re.findall(r"\w+", "".join(references[i] for i in sorted(keep)) +
                           "".join(change.before for change in hunks)))
    while names:
        for start, stop in helpers.pop(names.pop(), ()):
            keep.update(range(start, stop))
            names.update(word for word in re.findall(r"\w+", "".join(references[start:stop])) if word in helpers)
    windows = []
    left = 0
    for start, stop, _ in functions:
        if not keep.isdisjoint(range(start, stop)):
            continue
        if start > left:
            windows.append((left, start))
        left = stop
    if left < len(lines):
        windows.append((left, len(lines)))
    return [(i, j, len(lines), "".join(lines[i:j])) for i, j in windows
            if not keep.isdisjoint(range(i, j)) or any(line.strip() for line in lines[i:j])]


def _excerpts(engine, path, source, *, targeted=False):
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
        windows = _windows(text, hunks, targeted=targeted)
    except (Closed, SyntaxError, UnicodeError, RecursionError, ValueError, OverflowError):
        # Optional navigation must never hide an edit on an ambiguous input.
        return {}
    if any(stop - start > EXCERPT_LINES for start, stop, _, _ in windows):
        return {}
    return {f"{path}#L{start + 1}-L{stop}": dict(
        content=part, sha256=source["sha256"],
        excerpt=dict(start=start + 1, end=stop, total_lines=total))
        for start, stop, total, part in windows}


def _verified_repair(task, review, sources):
    """Only focus a repair with its own successful verification and intact tests."""
    candidate = task.get("candidate_evidence", {})
    baseline = task.get("independent_baseline", {})
    tests = task.get("frozen_tests")
    return (tests is not None and candidate.get("passed") is True
            and candidate.get("head") == task["head"]
            and all(baseline.get(k) == candidate.get(k) == task[k] for k in ("base", "spec_hash"))
            and task.get("acceptance", {}).get("passed") is True
            and task.get("obligations", {}).get("passed") is True
            and all("content" in sources.get(path, {}) for path in review["changed"])
            and all(sources.get(edit["path"], {}).get("content") == edit["content"] for edit in tests["edits"]))


def _supplement(task, payload):
    """Keep the original fixture and review gap together on a targeted test turn."""
    extra = task.get("supplement")
    if not extra or payload["phase"] != "tester":
        return False
    frozen = task.get("frozen_tests")
    check = payload["retrieval"].get("independent_checks", {})
    if not frozen and "independent_checks" not in payload["retrieval"]:
        return False
    if (not frozen or fingerprint(frozen) != extra["frozen_hash"]
            or [e["path"] for e in frozen["edits"]] != check.get("frozen_paths", [check.get("frozen")])
            or not check.get("required") or check.get("supplement") != extra["reason"]
            or any(payload["sources"].get(e["path"], {}).get("content") != e["content"]
                   for e in frozen["edits"])):
        raise Closed("Independent supplement needs its exact frozen tests and review gap.",
                     code="CONTEXT_LIMIT")
    # The fixture and patch supply current paths. An unrelated repository
    # inventory is redundant. Explicit source requests still take precedence.
    payload["retrieval"].pop("inventory", None)
    return True


def _eligible(task, phase, review, sources):
    if task.get("supplement"):
        return False  # A supplement has its own evidence checks.
    if not repaired(task):
        return phase in {"tester", "architect_accept"}
    if phase not in {"reviewer", "architect_accept"} or not _verified_repair(task, review, sources):
        return False
    if phase == "architect_accept":
        return True
    # A repair can precede the very first review. Keep that review in full.
    # The checkpoint only tells us that the reviewer previously saw complete
    # modules. Never copy old source, conclusions or evidence into a new turn.
    prior = task.get("memory", {}).get(phase, {}).get("sources", {})
    for path in review["modified_originals"]:
        observation = prior.get(path, {})
        if not observation.get("sha256") or observation.get("observed_sha256") != observation["sha256"]:
            return False
    return True


def _repeat_paths(engine, payload, seen):
    """Keep a focused read focused across subsequent append-only test fixes.

    Once the reviewer has seen only excerpts on the last head, those hashes
    cannot stand for a whole blob. Recreate the current windows from Git and
    compare every byte of each one against the bound observation instead.
    """
    repeated = {}
    if not seen:
        return repeated
    for path in payload["retrieval"]["change_review"]["modified_originals"]:
        source = payload["sources"].get(path, {})
        sha = source.get("sha256")
        if reviewed(seen, path, sha):
            repeated[path] = None
        elif (sha and path.endswith(".py") and path in engine.task["working_set"]
              and path not in explicit(engine.task) and "#L" not in path
              and any(key.startswith(path + "#L") for key in seen)):
            parts = _excerpts(engine, path, source, targeted=True)
            if reviewed(seen, path, sha, parts):
                repeated[path] = parts
    return repeated


def focus_sources(engine, payload, *, targeted=False):
    """Keep owner inputs, new files, primary first review and explicit reads intact."""
    task = engine.task
    review = payload["retrieval"].get("change_review", {})
    phase = payload["phase"]
    sources = payload["sources"]
    supplement = bool(task and _supplement(task, payload))
    if (phase not in {"tester", "reviewer", "architect_accept"} or not task
            or task.get("risk") not in {"low", "medium"} or task.get("critical")
            or task.get("candidate_critical_paths")
            or not review.get("modified_patch") or review["truncated"]
            or review["head"] != task["head"] or review["base"] != task["base"]):
        return
    # Do not let a context request for one dependency cause a second
    # complete review. Keep the first view intact, including on a repair
    # that happened before the first review.
    seen = {}
    if engine.policy.get("project_workflow", {}).get("delivery_economy") == "v1":
        seen = reviewer_reads(engine.state, task, phase)
        if seen and not supplement and not _verified_repair(task, review, sources):
            seen = {}
    repeats = _repeat_paths(engine, payload, seen)
    test_fix = phase == "reviewer" and separate(engine.policy) and task.get("test_repairs")
    followup = (phase == "reviewer" and (task.get("context_rounds") or test_fix)
                and repeats and all(p in repeats for p in review["modified_originals"]))
    if test_fix and not task.get("repairs") and not followup:
        return
    if not (followup or supplement or _eligible(task, phase, review, sources)):
        return
    required = set(engine.policy["test_paths"]) | explicit(task)
    if task.get("context_rounds"):
        # A reviewer may request another dependency after an initial full
        # read. Preserve every explicit read and the earlier full view for
        # any module without verified, revision-bound repeat eligibility.
        if not task.get("requested_files"):
            return
        prior = task.get("memory", {}).get(phase, {}).get("sources", {})
        required.update(p for p in prior if not followup or p not in repeats)
    reduced = []
    prior = task.get("memory", {}).get("reviewer", {}).get("sources", {})
    for path in review["modified_originals"]:
        if (path in required or path not in sources or path not in task["working_set"]
                or not path.endswith(".py") or "#L" in path):
            continue
        known = prior.get(path, {})
        repeat = (targeted and phase == "reviewer" and repaired(task)
                  and known.get("observed_sha256") == known.get("sha256") == sources[path].get("sha256"))
        parts = repeats.get(path) or _excerpts(engine, path, sources[path], targeted=repeat or path in repeats)
        if (not parts or len(sources) + len(parts) - 1 > engine.policy["limits"]["context_files"]
                or not parts.keys().isdisjoint(sources)
                or len(canonical(parts)) + 1500 >= len(canonical(sources[path]))):
            continue
        del sources[path]
        sources.update(parts)
        reduced.append(path)
    if reduced:
        if payload.get("memory"):
            from .project_context import compact_memory
            payload["memory"] = compact_memory(payload["memory"], sources)
        review["focused_files"] = reduced
        review["source_note"] = ("Excerpts omit unchanged functions. The patch includes all changed originals. "
                                 "If a follow-up is available, request full paths for missing interactions. "
                                 "Otherwise report any essential missing evidence as blocked.")
    focus_frozen(engine.policy, task, payload, seen)
