"""Bounded private draft corrections before the first independent suite is frozen."""
from __future__ import annotations

from copy import deepcopy
from pathlib import PurePosixPath

from control_plane_core import fingerprint

from . import project_checks, project_repairs
from .io import Closed, canonical
from .project_navigation import NAMED_BYTES
from .project_repeats import explicit


_COMMON = (
    "Correct the rejected initial unittest draft in retrieval.test_correction. "
    "Keep the public contract and all checks. "
    "Supply corrections only as unique, nonempty original substrings and their replacements. "
    "Match against the unchanged source including indentation. No overlapping changes. "
    "Return complete bindings and probes. "
    "Use corrections=[] for binding-only fixes. Never weaken a test to fit observed behavior. "
    "New behavior must fail by assertion on the base, regressions must pass there. Both must pass on "
    "the candidate. Assert public status before parsing. The controller regenerates the probe class "
    "and reruns the entire suite. Leave acceptance_evidence empty. Never edit production or other tests. "
    "For context requests return empty corrections, bindings and probes."
)


def instructions(draft):
    if draft.get("preflight"):
        return _COMMON + (
            " No execution yet. Resolve the test_binding rejection in feedback. "
            "Check every method, binding and required helper together. Preserve unrelated tests.")
    return _COMMON + (
        " Use test_mismatch and execution observations. Keep bindings and probes in their original "
        "order with the same criteria and helpers. Only correct an unexecuted test ID or a mistaken "
        "base expectation when justified by the evidence.")


def _identity(task, draft, index=None):
    fields = {key: task[key] for key in ("id", "attempt", "head", "base", "spec_hash")}
    if index is not None:
        fields["feedback_index"] = index
    return fingerprint(dict(fields, draft=draft))


def remember(policy, task, raw, *, preflight=False):
    """Keep one uncompiled, authorized primary submission, never a frozen suite or supplement."""
    task.pop("test_correction", None)
    if not project_repairs.autonomous(policy) or task.get("frozen_tests") is not None or task.get("supplement"):
        return
    coordinated = project_repairs.coordinated(policy)
    if not project_repairs.baseline_available(policy, task) and not (
            coordinated and project_repairs.available(policy, task, "tester")):
        return
    if (preflight and not coordinated) or len(raw.get("edits", [])) != 1:
        return
    edit, = raw["edits"]
    if (edit["path"] != policy["test_paths"][0] or edit["delete"] or edit["expected_sha256"]
            or not edit["content"] or len(edit["content"].encode()) > policy["limits"]["edit_bytes"]):
        return
    draft = dict(path=edit["path"], source=edit["content"], probes=raw["probes"], bindings=raw["bindings"])
    if preflight:
        draft["preflight"] = True
    if len(canonical(draft)) <= min(64_000 if coordinated else 32_000, policy["limits"]["context_bytes"]):
        index = len(task["feedback"]) if coordinated else None
        saved = task["test_correction"] = dict(identity=_identity(task, draft, index), draft=draft)
        if coordinated:
            saved["feedback_index"] = index


def _current(policy, task):
    saved = task.get("test_correction")
    if (not saved or not project_repairs.autonomous(policy) or task.get("baseline_repairs") != 1
            or task.get("frozen_tests") is not None or task.get("supplement")
            or task.get("phase") != "tester"):
        return None
    draft, index = saved["draft"], saved.get("feedback_index")
    if draft["path"] != policy["test_paths"][0] or saved["identity"] != _identity(task, draft, index):
        return None
    if index is None and not draft.get("preflight"):
        # A legacy draft can refer only to the single initial negative control.
        index = next((i for i, row in enumerate(task["feedback"])
                      if row.get("repair_counter") == "baseline_repairs" and "test_mismatch" in row), None)
    if type(index) is not int or not 0 <= index < len(task["feedback"]):
        return None
    # Do not let a previous observation authorize a change to the next draft.
    # Context or protocol retries may append feedback after this rejection.
    reason = task["feedback"][index]
    if (reason.get("repair_target") != "tester"
            or reason.get("repair_counter") not in {"baseline_repairs", "test_repairs"}
            or any("repair_counter" in row and row.get("kind") != "test_binding"
                   for row in task["feedback"][index + 1:])):
        return None
    if draft.get("preflight"):
        if project_repairs.coordinated(policy) and reason.get("kind") == "test_binding":
            return draft, reason
    elif reason.get("kind") == "baseline_mismatch" and "test_mismatch" in reason:
        return draft, reason
    return None


def prepare(policy, task, payload):
    """Offer the rejected draft instead of redundant examples when the view fits."""
    current = _current(policy, task)
    if not current:
        return
    draft, _ = current
    pinned = explicit(task) | set(task["working_set"])
    sources = {}
    for key, row in payload["sources"].items():
        name = key.rsplit("#L", 1)[0] if row.get("excerpt") else key
        path = PurePosixPath(name)
        if (name not in pinned and path.name.startswith("test_") and path.suffix == ".py"
                and path.stem not in draft["source"] and row.get("content")):
            continue
        sources[key] = row
    size = sum(len(row.get("content", "").encode()) for row in sources.values())
    # The tester may still receive a small optional named dependency at admission.
    if size + len(draft["source"].encode()) + NAMED_BYTES > policy["limits"]["context_bytes"]:
        return
    retrieval = dict(payload["retrieval"], test_correction=deepcopy(draft))
    retrieval.pop("inventory", None)
    if len(canonical(dict(payload, retrieval=retrieval, sources=sources))) <= policy["limits"]["context_bytes"] + 200_000:
        payload.update(retrieval=retrieval, sources=sources)


def _replace(source, corrections):
    """Match all literals before editing, so a replacement cannot manufacture its next target."""
    spans = []
    for row in corrections:
        before, after = row["original"], row["replacement"]
        start = source.find(before)
        if not before or start < 0 or source.find(before, start + 1) >= 0 or before == after:
            raise Closed("Each test correction needs a unique original substring and a real change.")
        spans.append((start, start + len(before), after))
    result = []
    cursor = 0
    for start, stop, after in sorted(spans):
        if start < cursor:
            raise Closed("Overlapping test corrections.")
        result.extend((source[cursor:start], after))
        cursor = stop
    return "".join([*result, source[cursor:]])


def apply(policy, task, output):
    """Rebuild a normal tester proposal. Assembly, authority and actual verification still apply."""
    current = _current(policy, task)
    if not current or "edits" in output:
        raise Closed("No matching unfrozen test draft is available.")
    draft, previous = current
    if not draft.get("preflight"):
        _preserve_observed(draft, output, previous)
    source = _replace(draft["source"], output["corrections"])
    probes = output["probes"] != draft["probes"] if draft.get("preflight") else any(
        set(a["base_failures"]) != set(b["base_failures"]) for a, b in zip(draft["probes"], output["probes"]))
    if source == draft["source"] and output["bindings"] == draft["bindings"] and not probes:
        raise Closed("A test correction must resolve a mismatch.")
    result = dict(output, edits=[dict(path=draft["path"], content=source, expected_sha256="", delete=False)])
    del result["corrections"]
    return result


def _preserve_observed(draft, output, previous):
    """Only real observations can justify a mode change after a negative control."""
    observed = previous["observation"]["junit"]
    ran = set(observed["executed_identities"])
    errors = set(observed["error_identities"]) | set(observed.get("skipped_identities", []))
    failed = set(observed["failed_identities"])
    clean = ran - errors

    def matches(test_id, new_behavior):
        return test_id in clean and (test_id in failed) == new_behavior

    bindings, probes = output["bindings"], output["probes"]
    if (len(bindings) != len(draft["bindings"])
            or any(a["criterion_id"] != b["criterion_id"]
                   or (a["test_id"] != b["test_id"] and a["test_id"] in ran)
                   or (a["mode"] != b["mode"] and not matches(b["test_id"], b["mode"] == "new_behavior"))
                   for a, b in zip(draft["bindings"], bindings))):
        raise Closed("Keep every executed method on its criterion. Only correct mismatched modes.")
    if (len(probes) != len(draft["probes"])
            or any(a[k] != b[k] for a, b in zip(draft["probes"], probes)
                   for k in ("kind", "criterion_id", "helper"))):
        raise Closed("Keep every probe helper in order on its original criterion and kind.")
    prefix = PurePosixPath(draft["path"]).stem + "." + project_checks.GENERATED
    for index, (old, new) in enumerate(zip(draft["probes"], probes), 1):
        for variant in set(old["base_failures"]) ^ set(new["base_failures"]):
            if not matches(f"{prefix}:test_{index}_{variant}", variant in new["base_failures"]):
                raise Closed("Only correct probe expectations that differed from actual assertion outcomes.")
