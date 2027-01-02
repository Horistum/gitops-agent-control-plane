"""One read-only status projection for CLI, supervisor and embedded clients."""
from .recovery import task_recovery
from .discovery import can_replan_discovery, discovery_document
from .io import Closed
from .diagnostics import current_diagnostic


def latest_completed(state):
    """Select a merge from the completion ledger, never a retired attempt."""
    completed = set(state.get("completed", ()))
    return next((row for row in reversed(state.get("archive", ()))
                 if row.get("merge_sha") and row.get("id") in completed), None)


def attempt_history(state, limit):
    """Summarize bounded history without exposing prompts or replacing live work."""
    completed = set(state.get("completed", ()))
    rows = []
    for row in state.get("archive", [])[-limit:]:
        done = row.get("merge_sha") and row.get("id") in completed
        proof = row.get("postmerge_evidence") or {}
        tests = proof.get("junit", {}).get("executed_identities")
        rows.append({"item": row.get("id"), "attempt": row.get("attempt"),
                     "status": "COMPLETED" if done else "RETIRED", "risk": row.get("risk"),
                     "base": row.get("base"), "head": row.get("head"), "merge_sha": row.get("merge_sha"),
                     "tests_passed": len(tests) if done and proof.get("passed") and tests is not None else None})
    return rows


def product_document(root, state):
    """Observe only the run-owned local ref; never fetch or touch the checkout."""
    from pathlib import Path
    from .git import GitRepository
    from .diagnostics import safe_text
    policy = state["policy"]
    repository = Path(root).resolve() / "product.git"
    ref = "refs/heads/" + policy["base_branch"]
    result = {"source_checkout": policy["product"], "repository": str(repository),
              "base_ref": ref, "base_ref_sha": None, "inspection_error": None,
              "publication": policy["publication"]["kind"],
              "note": "The source checkout is unchanged. This is the run-owned local ref, not a live remote observation."}
    try:
        result["base_ref_sha"] = GitRepository(repository, policy["base_branch"]).resolve(ref)
    except Exception as exc:
        result["inspection_error"] = safe_text(exc)
    return result


def status_document(state, root=None):
    if not isinstance(state, dict):
        raise Closed("Run state must be a JSON object")
    for name in ("task", "pending", "discovery"):
        if state.get(name) is not None and not isinstance(state[name], dict):
            raise Closed("Invalid run state object: " + name)
    if (not isinstance(state.get("archive"), list)
            or any(not isinstance(row, dict) for row in state["archive"])
            or not isinstance(state.get("policy"), dict)
            or not isinstance(state["policy"].get("limits"), dict)):
        raise Closed("Invalid run state history or policy")
    task = state.get("task") or {}
    discovery = discovery_document(state)
    last = latest_completed(state) or {}
    diagnostic = current_diagnostic(state)
    approval = task if state["status"] == "NEEDS_DECISION" else {}
    recovery = task_recovery(state) if task else {"retry": False, "replan": can_replan_discovery(state)}
    if (diagnostic or {}).get("code") in {"AUTHORITY_CHANGED", "RUNTIME_CHANGED"}:
        recovery["replan"] = False
        approval = {}
    result = {"run_id": state["run_id"], "status": state["status"],
            "phase": task.get("phase", state["phase"]), "paused": state["paused"],
            "revision": state.get("revision", 0), "updated_at": state.get("updated_at"),
            "item": last.get("id") if state["status"] == "COMPLETED" else task.get("id"),
            "head": task.get("head", (discovery or {}).get("head", state["base"])),
            "merge_sha": task.get("merge_sha", last.get("merge_sha")),
            "completed": state["completed"], "model_calls": state["model_calls"],
            "reason": state.get("reason"), "approval": approval.get("work_approval_required"
                if approval.get("approval_purpose") == "work-plan" else "approval_required"),
            "approval_purpose": approval.get("approval_purpose"),
            "diagnostic": diagnostic,
            "technical_recovery": state.get("technical_recovery"),
            "pending_effect": (state.get("pending") or {}).get("id"),
            "discovery": discovery,
            "recovery": recovery}
    if root is not None:
        result["product"] = product_document(root, state)
    return result
