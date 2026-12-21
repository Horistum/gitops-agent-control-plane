"""Revalidate completed items against the exact product being considered."""
from control_plane_core import fingerprint, require_merge_identity, require_revision_identity

from .io import Closed


def needs_integration(engine):
    """A later change cannot drop an earlier integration requirement."""
    relevant = set(engine.state["completed"])
    if engine.task:
        relevant.add(engine.task["id"])
    return any(row["kind"] == "ci" and "integration" in row["targets"]
               for item in engine.goal["items"] if item["id"] in relevant
               for row in item["acceptance"])


def _reject(item, reason, head):
    raise Closed(f"Retained evidence for {item} is invalid: {reason}",
                 code="RETAINED_EVIDENCE_CHANGED", details={"item": item, "head": head})


def require_retained(engine, head, receipt):
    """Check all earlier commitments, even if a fresh baseline no longer runs them.

    An accepted negative control belongs to its original base and specification.
    On subsequent revisions its test is a regression and must actually pass.
    """
    completed = engine.state["completed"]
    if not completed:
        return
    records = [row for row in engine.state["archive"] if row["phase"] == "done"]
    if [row["id"] for row in records] != completed:
        raise Closed("Completion ledger differs from retained evidence")
    current = engine.task or records[-1]
    require_revision_identity({"head": head, "base": current["base"]}, receipt)
    if receipt.get("spec_hash") != current["spec_hash"] or receipt.get("passed") is not True:
        raise Closed("Current revision lacks passing verification")

    junit = receipt["junit"]
    passed = set(junit["executed_identities"])
    for field in ("skipped_identities", "failed_identities", "error_identities"):
        passed.difference_update(junit[field])
    items = {item["id"]: item for item in engine.goal["items"]}
    tree = engine.repo.tree(head)
    for previous in records:
        item = previous["id"]
        original = previous["postmerge_evidence"]
        if (previous["spec_hash"] != fingerprint(items[item])
                or original["head"] != previous["merge_sha"]
                or original["base"] != previous["base"]
                or original["spec_hash"] != previous["spec_hash"]
                or original["passed"] is not True or previous["obligations"]["complete"] is not True):
            _reject(item, "missing or stale completion proof", head)
        frozen = previous["frozen_tests"]
        required = set(original["junit"]["executed_identities"])
        required.update(row["test_id"] for row in frozen["bindings"])
        missing = required - passed
        if missing:
            _reject(item, f"{len(missing)} tests missing, skipped or failing, including {min(missing)}", head)
        for edit in frozen["edits"]:
            path = edit["path"]
            # Compare all files using one Git tree. Older archives have only
            # the frozen bytes, so their assertions still get checked in full.
            entry = previous.get("frozen_entries", {}).get(path)
            if entry is None:
                intact = engine.repo.read(head, path) == edit["content"].encode()
            else:
                intact = tree.get(path) == tuple(entry)
            if not intact:
                _reject(item, f"frozen assertion changed at {path}", head)
        for row in items[item]["acceptance"]:
            if row["kind"] == "documentation":
                for path in row["paths"]:
                    if not (engine.repo.read(head, path) or b"").strip():
                        _reject(item, f"documentation disappeared at {path}", head)


def require_integration(engine):
    """Recheck the tested merge parents before authorizing a fresh merge."""
    task = engine.task
    receipt = task.get("integration_evidence", {})
    if (not receipt.get("head") or receipt.get("passed") is not True
            or receipt.get("spec_hash") != task["spec_hash"] or receipt.get("base") != task["base"]):
        raise Closed("Integration snapshot lacks current passing verification")
    require_merge_identity(task["base"], task["head"], engine.repo.parents(receipt["head"]))
    require_retained(engine, receipt["head"], receipt)


def require_goal_revision(engine):
    """Never project historical booleans onto another branch tip at completion."""
    head = engine.repo.remote_base() if engine.github else engine.repo.resolve(engine.policy["base_branch"])
    state = engine.state
    if head != state["base"] or head != state.get("criteria_head"):
        _reject(state["completed"][-1], "base moved after final verification", head)
    last = state["archive"][-1]
    require_retained(engine, head, last["postmerge_evidence"])
