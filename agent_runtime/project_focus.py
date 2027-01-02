"""Bound the repeated reading of unchanged Python functions in a local project."""
from __future__ import annotations

import ast
from collections import Counter
import re
import warnings

from control_plane_core import fingerprint

from .git import EXCERPT_LINES
from .io import Closed, canonical, digest
from .project_repeats import _parts, explicit, focus_frozen, reviewed, reviewer_reads
from .project_repairs import autonomous, coordinated, repaired, separate
from .project_restore import Hunk, line_hunks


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


def _windows(text, hunks, *, targeted=False, margin=3, appended_test=None):
    """Keep local dependencies and changed sites. Never parse Git patch text as source."""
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
    skipped = [(start, stop) for start, stop, _ in functions if keep.isdisjoint(range(start, stop))]
    if appended_test is not None:
        from .project_incremental import sibling_spans
        siblings = sibling_spans(tree, hunks, lines, appended_test)
        if not siblings:
            return []
        skipped.extend(siblings)
    windows = []
    left = 0
    for start, stop in sorted(skipped):
        if start > left:
            windows.append((left, start))
        left = stop
    if left < len(lines):
        windows.append((left, len(lines)))
    return [(i, j, len(lines), "".join(lines[i:j])) for i, j in windows
            if not keep.isdisjoint(range(i, j)) or any(line.strip() for line in lines[i:j])]


def _window_rows(path, sha, windows):
    if any(stop - start > EXCERPT_LINES for start, stop, _, _ in windows):
        return {}
    return {f"{path}#L{start + 1}-L{stop}": dict(
        content=part, sha256=sha, excerpt=dict(start=start + 1, end=stop, total_lines=total))
        for start, stop, total, part in windows}


def _excerpts(engine, path, source, *, targeted=False, appended_test=None):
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
        windows = _windows(text, hunks, targeted=targeted, appended_test=appended_test)
    except (Closed, SyntaxError, UnicodeError, RecursionError, ValueError, OverflowError, MemoryError):
        # Optional navigation must never hide an edit on an ambiguous input.
        return {}
    return _window_rows(path, source["sha256"], windows)


def _examples(text):
    """Keep the fixture, helpers and one concrete example per class.

    Only ordinary, unreferenced test methods can lose their automatic
    reread. Keep decorated cases and any method used by another test.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        tree = ast.parse(text)
    names = Counter(re.findall(r"\w+", text))
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef):
            continue
        cases = [node for node in cls.body if isinstance(node, ast.FunctionDef)
                 and node.name.startswith("test_") and not node.decorator_list]
        for node in cases[1:]:
            if names[node.name] == 1:
                yield node.lineno - 1, node.end_lineno, node.name


def _design_blob(source, observed):
    """A clipped selector can still have delivered the complete Git file."""
    data = source.get("content", "").encode()
    if (not 8000 <= len(data) <= 100_000 or observed.get("observed_bytes") != len(data)
            or observed.get("truncated") or source.get("truncated")):
        return False
    part = source.get("excerpt")
    if part and (part["start"] != 1 or part["end"] != part["total_lines"]
                 or part["end"] != len(source["content"].splitlines())):
        return False
    return (part == observed.get("excerpt") and digest(data) == source.get("sha256")
            == observed.get("sha256") == observed.get("observed_sha256"))


def design_repeats(engine, payload, previous):
    """Focus only previously delivered, optional reads on a scoped design lookup."""
    from .context import context_revision

    policy, task = engine.policy, engine.task
    plan = task.get("edit_regions") or {}
    if (not autonomous(policy) or not plan or task.get("revision_hunks") or task.get("frozen_tests")
            or policy["reasoning"]["kind"] != "codex" or policy["reasoning"].get("worker") is not None
            or task.get("repairs") or plan["head"] != task["head"] or not task.get("context_rounds")
            or previous.get("revision") != context_revision(task, engine.state["policy_hash"])):
        return
    sources = payload["sources"]
    pinned = explicit(task) | set(policy["test_paths"])
    index = {}
    for query in sorted(sources):
        source = sources[query]
        text = source.get("content", "")
        path = query.rsplit("#L", 1)[0] if source.get("excerpt") else query
        if (path in pinned or not path.endswith(".py") or "#L" in path
                or not _design_blob(source, previous["sources"].get(query, {}))
                or re.search(r"[\v\f\x1c-\x1e\x85\u2028\u2029]", text)):
            continue
        try:
            if path in task["working_set"]:
                # The design has no patch yet. Use the actual planned sites,
                # preserving their neighbors, containing functions and helpers.
                anchors = [Hunk("", path, 0, 0, span["start"], span["end"], "", "")
                           for span in plan["spans"] if span["path"] == path]
                if not anchors:
                    continue
                parts = _window_rows(path, source["sha256"], _windows(text, anchors, margin=11))
                note = "planned sites and local dependencies"
            elif path.rsplit("/", 1)[-1].startswith("test_"):
                spans = list(_examples(text))
                if not spans:
                    continue
                parts = _parts(path, text, spans, source["sha256"])
                note = dict(omitted_examples=[[a + 1, b, name] for a, b, name in spans])
            else:
                continue
        except (SyntaxError, RecursionError, ValueError, OverflowError, MemoryError):
            continue
        if (not parts or len(sources) - 1 + len(parts) > policy["limits"]["context_files"]
                or not parts.keys().isdisjoint(sources)
                or len(canonical(parts)) + len(canonical(note)) + 1500 >= len(canonical(source))):
            continue
        del sources[query]
        sources.update(parts)
        index[path] = note
    if index:
        payload["retrieval"]["design_excerpts"] = dict(
            paths=index, note="Previously read files shown in part. Request full paths if needed or block.")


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
    if (phase == "tester" and task.get("test_correction") and task.get("frozen_tests") is None
            and not task.get("repairs")):
        # A second harness correction must not expand the same production
        # patch back to whole files simply because it spent a test repair.
        return True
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
            elif coordinated(engine.policy):
                # The last reviewer could have received a narrower input.
                # Verify every one of those excerpts before reopening the
                # ordinary, wider view for this role from the live Git blob.
                smaller = _excerpts(engine, path, source, targeted=True, appended_test="")
                if reviewed(seen, path, sha, smaller):
                    repeated[path] = parts
    return repeated


def review_windows_hash(paths, sources):
    """Bind the intended selectors, before filtering incomplete deliveries."""
    return fingerprint({q: row.get("excerpt") for q, row in sources.items()
                        if q.rsplit("#L", 1)[0] in paths})


def bind_review_windows(engine, payload):
    """Only price focused review as complete if every scheduled range survives."""
    if payload["phase"] != "reviewer" or not coordinated(engine.policy) or not separate(engine.policy):
        return
    pending = engine.state.get("pending")
    if pending and pending.get("kind") == "model":
        saved = pending["request"]["payload"]["retrieval"].get("change_review", {})
        if "focused_ranges_hash" not in saved:  # Older reservations must replay byte for byte.
            return
    review = payload["retrieval"]["change_review"]
    review["focused_ranges_hash"] = review_windows_hash(set(review["focused_files"]), payload["sources"])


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
        bind_review_windows(engine, payload)
        review["source_note"] = ("Excerpts omit unchanged functions. The patch includes all changed originals. "
                                 "If a follow-up is available, request full paths for missing interactions. "
                                 "Otherwise report any essential missing evidence as blocked.")
    focus_frozen(engine.policy, task, payload, seen)
