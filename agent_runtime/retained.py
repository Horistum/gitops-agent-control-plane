"""Revalidate completed items against the exact product being considered."""
from control_plane_core import CoreError, fingerprint, require_merge_identity, require_revision_identity

from .io import Closed, ExternalPending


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


def undocumented(repo, base, head, paths):
    """Documentation counts when it has changed since the base of its item and is not empty."""
    changed = repo.changed(base, head)
    return [path for path in paths if path not in changed or not (repo.read(head, path) or b"").strip()]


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
    junit = receipt["junit"]
    if receipt.get("spec_hash") != current["spec_hash"] or receipt.get("passed") is not True:
        broken = sorted({*junit["failed_identities"], *junit["error_identities"]})
        raise Closed("Current revision lacks passing verification"
                     + (f"; {len(broken)} failing, including {broken[0]}" if broken else ""))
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
        if not engine.repo.contains(head, previous["merge_sha"]):
            _reject(item, f"the revision does not contain its verified merge {previous['merge_sha']}", head)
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
                for path in undocumented(engine.repo, previous["base"], head, row["paths"]):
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
    """Never project historical booleans onto another branch tip: confirm the goal there once.

    Other people may commit after the last merge. Their revision needs what the merged commit
    needed, trusted checks and the same verification, but no model call. A tip that does not
    confirm the goal completes nothing and ends nothing: the run waits for a newer one, and its
    owner can have a failed observation repeated.
    """
    state, last, head = engine.state, engine.state["archive"][-1], engine.base_tip()
    if (state.get("completion_recovery") or {}).get("head") != head:
        state.pop("completion_recovery", None)  # That observation was about another tip.
    if head == last["merge_sha"]:
        require_retained(engine, head, last["postmerge_evidence"])
        if state.get("pending"):
            engine.store.release("the base branch shows the verified merge again")
        return

    def unconfirmed(reason):
        return ExternalPending(f"Base branch moved to {head}, and the goal is not confirmed there ({reason}); "
                               "waiting for a newer tip", code="GOAL_NOT_CONFIRMED", details={"head": head})

    if not engine.repo.contains(head, last["merge_sha"]):
        raise unconfirmed(f"it no longer contains the verified merge {last['merge_sha']}")
    if engine.github:
        status = engine.github.checks(head)["status"]
        if status == "pending":
            raise ExternalPending(f"Base branch moved to {head}; waiting for its trusted checks")
        if status != "success":
            raise unconfirmed(f"result of its trusted checks: {status}")
    from .lifecycle import observe
    try:
        receipt = observe(engine, "completion", head, external=True, task=last)
        require_retained(engine, head, receipt)
    except (Closed, CoreError) as exc:
        if getattr(exc, "code", None) == "PROCESS_FAILED":
            raise  # A broken tool on this machine says nothing about the tip.
        earlier = state.get("completion_recovery") or {"reverifications": 0}
        state["completion_recovery"] = {"head": head, "reason": str(exc), "receipt": engine.store.last_effect_id,
                                        "reverifications": earlier["reverifications"]}
        raise unconfirmed(exc) from exc
    if engine.base_tip() != head:
        raise ExternalPending("Base branch moved again during the observation; the next step observes the newer tip")
    state.pop("completion_recovery", None)
    state.update(base=head, criteria_head=head, cli_cases={key: row["passed"] for key, row in receipt["cli"].items()})
