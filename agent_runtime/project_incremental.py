"""Narrow repeated reads on a reviewed tree or after one append-only test commit."""
from __future__ import annotations

import ast
from collections import Counter
import re

from control_plane_core import fingerprint

from .io import Closed, canonical, digest
from .project_repeats import explicit, reviewed, reviewer_reads
from .project_repairs import coordinated


def _prior_input(engine, review, *, same_head=False):
    """Bind the preceding reviewer input, without carrying forward its output."""
    task, state = engine.task, engine.state
    prior = task.get("review_checkpoint") or {}
    edits = task["frozen_tests"]["edits"]
    parent = task["head"] if same_head else task.get("production_head")
    expected = edits if same_head else edits[:-1]
    key = prior.get("reviewer_effect")
    if (not parent or parent != prior.get("head") or not expected
            or any(not task.get(k) or prior.get(k) != task[k] for k in ("base", "spec_hash", "attempt"))
            or prior.get("tests") != [e["path"] for e in expected]
            or prior.get("edits_hash") != fingerprint(expected)
            or not isinstance(key, str) or state.get("receipts", {}).get(key, {}).get("kind") != "model"):
        return {}
    try:
        receipt = engine.store.read_receipt(key)
    except Closed:
        # An optional reduction must not supply authority or replace lost evidence.
        return {}
    request = receipt["request"]
    payload = request["payload"]
    frame = payload.get("task", {})
    old = payload.get("retrieval", {}).get("change_review", {})
    if (request.get("kind") != "model" or payload.get("phase") != "reviewer"
            or receipt["output_hash"] != state["receipts"][key].get("output_hash")
            or any(request.get(k) != state[k] for k in ("policy_hash", "runtime_hash"))
            or request.get("item") != task["id"] or request.get("attempt") != task["attempt"]
            or any(frame.get(k) != prior[k] for k in ("head", "base", "spec_hash", "attempt"))
            or not prior.get("frozen_hash")
            or frame.get("proposed_tests", {}).get("proposal_hash") != prior["frozen_hash"]
            or old.get("head") != parent or old.get("base") != task["base"]
            or old.get("truncated") is not False or old.get("patch_sha256") != review["patch_sha256"]):
        return {}
    if same_head:
        if (prior["frozen_hash"] != fingerprint(task["frozen_tests"]) or old.get("changed") != review["changed"]
                or old.get("modified_originals") != review["modified_originals"]):
            return {}
    elif (parent == task["head"] or engine.repo.parents(task["head"]) != [parent]
          or engine.repo.changed(parent, task["head"]) != [edits[-1]["path"]]
          or engine.repo.read(parent, edits[-1]["path"]) is not None):
        return {}
    return payload.get("sources", {})


def _arguments(statement):
    """Recognize standalone, literal option declarations on a named parser."""
    if not isinstance(statement, ast.Expr) or not isinstance(statement.value, ast.Call):
        return None
    call = statement.value
    if (not isinstance(call.func, ast.Attribute) or call.func.attr not in {"add_argument", "add_option"}
            or not isinstance(call.func.value, ast.Name) or not call.args
            or not all(isinstance(a, ast.Constant) and isinstance(a.value, str) for a in call.args)):
        return None
    return call.func.value.id


def _other_options(fn, edits, lines):
    """Keep the affected command, its factory, shared defaults and dynamic setup."""
    owners = set()
    covered = set()
    for stmt in fn.body:
        touched = edits.intersection(range(stmt.lineno - 1, stmt.end_lineno))
        if touched:
            receiver = _arguments(stmt)
            if not receiver:
                return
            owners.add(receiver)
            covered.update(touched)
    if covered != edits or not owners:
        return
    # Only sibling parsers initialized by the same factory under distinct
    # literal names qualify. Keep aliases and receivers used outside the
    # declarations, including any shared or conditional configuration.
    uses = Counter(n.id for n in ast.walk(fn) if isinstance(n, ast.Name))
    parsers = {}
    for stmt in fn.body:
        if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)
                and isinstance(stmt.value, ast.Call) and stmt.value.args
                and isinstance(stmt.value.func, (ast.Name, ast.Attribute))
                and isinstance(stmt.value.args[0], ast.Constant) and isinstance(stmt.value.args[0].value, str)):
            parsers[stmt.targets[0].id] = ast.dump(stmt.value.func), stmt.value.args[0].value
    if not owners <= parsers.keys():
        return
    groups = {}
    for stmt in fn.body:
        name = _arguments(stmt)
        if name in parsers and name not in owners:
            groups.setdefault(name, []).append(stmt)
    for name, calls in groups.items():
        factory, label = parsers[name]
        start, end = calls[0].lineno - 1, calls[-1].end_lineno
        if (uses[name] != len(calls) + 1 or len(calls) < 2
                or any(parsers[owner][0] != factory or parsers[owner][1] == label for owner in owners)
                or any(a.end_lineno + 1 != b.lineno for a, b in zip(calls, calls[1:]))
                or any(not _static_keyword(kw) for stmt in calls for kw in stmt.value.keywords)
                or any(";" in line for line in lines[start:end])
                or len("".join(lines[start:end])) < 512):
            continue
        yield start, end, {label, *(a.value for stmt in calls for a in stmt.value.args)}


def _static_keyword(kw):
    node = kw.value
    if not kw.arg:
        return False
    if isinstance(node, ast.Name):
        return kw.arg == "type"
    if isinstance(node, (ast.Tuple, ast.List)):
        return all(isinstance(item, ast.Constant) for item in node.elts)
    return isinstance(node, ast.Constant)


def _other_arms(fn, edits, lines):
    """Keep every guard and shared path. Consider only simple, terminating siblings."""
    from .project_focus import _selector

    arms = []
    for stmt in fn.body:
        if not isinstance(stmt, ast.If) or stmt.orelse or not isinstance(stmt.body[-1], (ast.Return, ast.Raise)):
            continue
        selector = _selector(stmt.test)
        if not selector or stmt.body[0].lineno <= stmt.test.end_lineno:
            continue
        arms.append((*selector, stmt.body[0].lineno - 1, stmt.end_lineno))
    changed = {}
    for name, labels, first, last in arms:
        if not edits.isdisjoint(range(first, last)):
            changed.setdefault(name, set()).update(labels)
            edits.difference_update(range(first, last))
    if edits or len(changed) != 1:
        return  # The selector, a guard or a common path also changed.
    key, = changed
    first_guard = min(first for name, _, first, _ in arms if name == key)
    if any(n.lineno > first_guard and isinstance(n.ctx, (ast.Store, ast.Del))
           for n in ast.walk(fn) if isinstance(n, ast.Name) and n.id == key):
        return
    for name, labels, first, last in arms:
        if name == key and labels.isdisjoint(changed[key]) and len("".join(lines[first:last])) >= 512:
            yield first, last, labels


def sibling_spans(tree, hunks, lines, appended_test):
    """Omit whole unrelated groups only when every edit is in a known arm or declaration."""
    if any(h.new_start == h.new_end for h in hunks):
        return []  # A deletion boundary cannot identify the former receiver or branch.
    changed = {i for h in hunks for i in range(h.new_start, h.new_end)}
    skipped = []
    for fn in tree.body:
        if not isinstance(fn, ast.FunctionDef) or fn.decorator_list:
            continue
        edits = changed.intersection(range(fn.lineno - 1, fn.end_lineno))
        if edits:
            skipped.extend(_other_options(fn, edits, lines))
            skipped.extend(_other_arms(fn, edits, lines))
    # Match command names as words (e.g. "__init__" is not a request for
    # "init"). Keep literal matching for punctuation-bearing option flags.
    words = set(re.findall(r"\w+", appended_test))
    if any(label in (words if label.isidentifier() else appended_test)
           for _, _, labels in skipped for label in labels):
        return []
    return [(start, end) for start, end, _ in skipped]


def _read_before(engine, path, source, seen, prior, parts, *, followup=False):
    """Match one exact recorded view. Never combine fragments from different turns."""
    from .project_focus import _excerpts

    sha = source["sha256"]
    if followup and reviewed(seen, path, sha, parts):
        # The current turn can already be narrower than the exact parent
        # receipt. Require every current line in both independently.
        return prior.get(path) == source or all(prior.get(q) == row for q, row in parts.items())
    if prior.get(path) == source and reviewed(seen, path, sha):
        return True

    def matches(view):
        return (bool(view) and all(prior.get(q) == row for q, row in view.items())
                and reviewed(seen, path, sha, view))

    # A previous supplement can require the wider view (e.g. it exercised
    # a sibling command). Reconstruct that whole view from Git before treating
    # it as repeat evidence. A partially overlapping read is insufficient.
    return matches(parts) or matches(_excerpts(engine, path, source, targeted=True))


def review_inputs(engine, payload, originals, *, followup=False):
    """Require a matching checkpoint and exact observations before reusing reads."""
    from .project_focus import _verified_repair

    task = engine.task
    review = payload["retrieval"].get("change_review", {})
    patch = review.get("modified_patch", "")
    role = payload["phase"]
    if (role not in {"tester", "architect_accept", "reviewer"}
            or not coordinated(engine.policy) or not task.get("review_checkpoint")
            or task.get("revision_hunks") or not patch or review.get("truncated") is not False
            or not followup and (task.get("requested_files") or task.get("context_rounds") or payload.get("omitted_paths"))
            or review.get("base") != task["base"] or review.get("head") != task["head"]
            or review.get("patch_sha256") != digest(patch.encode())):
        return {}, {}
    same = role in {"tester", "architect_accept"}
    frozen = task.get("frozen_tests") or {}
    if role == "tester":
        # A test return invalidates prior verification. It can reuse *reads*
        # on the very same revision, never that verification or a prior result.
        extra = task.get("supplement") or {}
        if (not task.get("test_repairs") or not extra.get("cases") or "unfixed_head" in extra
                or extra.get("frozen_hash") != fingerprint(frozen)
                or any(case.get("kind") not in {"testing", "evidence"} for case in extra["cases"])
                or any("content" not in originals.get(path, {}) for path in review["changed"])
                or any(originals.get(e["path"], {}).get("content") != e["content"] for e in frozen["edits"])):
            return {}, {}
    else:
        if (task.get("supplement") or (not same and not task.get("test_repairs"))
                or not _verified_repair(task, review, originals)
                or task["acceptance"].get("baseline_receipt_hash") != fingerprint(task["independent_baseline"])
                or task["acceptance"].get("candidate_receipt_hash") != fingerprint(task["candidate_evidence"])):
            return {}, {}
    seen = reviewer_reads(engine.state, task, role)
    return seen, _prior_input(engine, review, same_head=same) if seen else {}


def narrow_review(engine, payload, originals):
    """Use only current Git sources, without carrying forward a prior verdict."""
    from .project_focus import _excerpts, bind_review_windows
    from .project_windows import supplied

    task, role = engine.task, payload["phase"]
    followup = (role == "reviewer" and task.get("context_rounds") and task.get("requested_files")
                and task.get("context_activity") and task["context_activity"][-1].get("kind") == "need_context")
    seen, prior = review_inputs(engine, payload, originals, followup=followup)
    if not prior:
        return
    review = payload["retrieval"]["change_review"]
    frozen = task["frozen_tests"]
    same = role in {"tester", "architect_accept"}
    # A preserved command may be exercised only by an older frozen test
    # or explicitly named in the owner's compatibility criteria.
    references = "\n".join(edit["content"] for edit in frozen["edits"])
    references += canonical(payload.get("goal", {})).decode()
    if role == "tester":
        references += canonical(task["supplement"]).decode()
    sources = payload["sources"]
    pinned = explicit({"context": task.get("context", [])}) | set(engine.policy["test_paths"])
    requested = task.get("requested_files", [])
    trimmed = []
    for path in review["modified_originals"]:
        if (path in pinned or path in requested or path not in task["working_set"]
                or not path.endswith(".py") or "#L" in path):
            continue
        source = originals[path]
        rows = {k: v for k, v in sources.items() if k == path or v.get("excerpt") and k.startswith(path + "#L")}
        parts = _excerpts(engine, path, source, targeted=True, appended_test=references)
        if (not parts or len(sources) - len(rows) + len(parts) > engine.policy["limits"]["context_files"]
                or len(canonical(parts)) + 512 >= len(canonical(rows))):
            continue
        if (any(not supplied(q, parts) for q in requested if q.startswith(path + "#L"))
                or not _read_before(engine, path, source, seen, prior, parts, followup=followup)):
            continue
        for key in rows:
            del sources[key]
        sources.update(parts)
        trimmed.append(path)
    if trimmed:
        if followup:
            from .project_repeats import focus_frozen
            focus_frozen(engine.policy, task, payload, seen)
        review["focused_files"] = list(dict.fromkeys(review.get("focused_files", []) + trimmed))
        bind_review_windows(engine, payload)
        if same:
            review["incremental"] = dict(same_head=True, paths=trimmed)
            review["source_note"] = ("Excerpts omit unchanged functions, unrelated dispatch bodies and option "
                                     "declarations. Check the complete patch and all tests independently. "
                                     "Request full paths if needed or block.")
        else:
            review["incremental"] = dict(added_test=frozen["edits"][-1]["path"], paths=trimmed)
            review["source_note"] = ("Only a test module was added since the preceding review. Excerpts omit "
                                     "unchanged functions, unrelated dispatch bodies and option declarations. Recheck the "
                                     "complete patch and all tests. Request full paths if needed or block.")
