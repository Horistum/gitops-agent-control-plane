"""Purpose-bound approval identities and one decision projection for CLI and web."""
from __future__ import annotations

import copy
from control_plane_core import fingerprint
from .recovery import TERMINAL, can_cancel_pending_model, can_replan, reset_technical_recovery
from .io import Closed
from .discovery import discovery_document
from .diagnostics import current_diagnostic
from .authorization import approval_binding, approval_findings, work_binding, work_critical_paths
from .observations import latest_completed
from .reverification import recovery_binding


def technical_continue_allowed(state):
    """Project the same exact episode check that the owner command executes."""
    if state["status"] in TERMINAL or not state.get("technical_recovery"):
        return False
    try:
        # Reset touches the active task and episode history only. Copying all
        # archived observations would scale each read with the full run.
        return reset_technical_recovery({**state, "task": copy.copy(state.get("task")),
                                         "technical_recovery_history": []})
    except Closed:
        return False


def owner_actions(state, diagnostic=None):
    pending = state.get("pending")
    if (diagnostic or {}).get("code") == "AUTHORITY_CHANGED":
        return []
    if (diagnostic or {}).get("code") == "RUNTIME_CHANGED":
        return [] if state["paused"] else ["pause"]
    allowed = ["continue" if state["paused"] else "pause"]
    if state["status"] in TERMINAL:
        return allowed  # Maintenance for backup or upgrade only.
    if technical_continue_allowed(state) and "continue" not in allowed:
        allowed.append("continue")
    if (not pending and state.get("owner_intent") in {None, "cancel"}) or can_cancel_pending_model(state):
        allowed.append("cancel")
    if (state.get("technical_recovery") or {}).get("exhausted"):
        return allowed
    if pending:
        if pending["kind"] != "model":
            allowed.append("reconcile")
        elif pending.get("dispatch_state") != "not_started":
            allowed.append("reconcile-effect")
            if state["model_calls"] < state["policy"]["limits"]["model_calls"]:
                allowed.append("retry-effect")
        return allowed
    if can_replan(state):
        allowed.append("replan")
    if recovery_binding(state):
        allowed.append("reverify")
    return allowed


def decision_document(state):
    task = state.get("task") or {}
    # Historical evidence is display-only. All authority inputs, in particular
    # the candidate/plan binding, continue to use the active task exclusively.
    archived = latest_completed(state) if state["status"] == "COMPLETED" and not task else None
    shown = task or archived or {}
    frame = shown or state.get("discovery") or {}
    item = next((row for row in state["goal"]["items"] if row["id"] == shown.get("id")), None)
    purpose = task.get("approval_purpose") if state["status"] == "NEEDS_DECISION" else None
    work = purpose == "work-plan"
    binding = (work_binding(state) if work else approval_binding(state)) if task else None
    required = task.get("work_approval_required" if work else "approval_required")
    merge_hold = purpose == "candidate-merge" and task.get("resume_phase") == "merge"
    diagnostic = current_diagnostic(state)
    drift = (diagnostic or {}).get("code") in {"RUNTIME_CHANGED", "AUTHORITY_CHANGED"}
    document = {"schema": 1, "run_id": state["run_id"], "status": state["status"],
        "paused": state["paused"], "phase": task.get("phase", state["phase"]),
        "reason": state.get("reason"), "item": item, "attempt": shown.get("attempt"),
        "archived": archived is not None, "merge_sha": shown.get("merge_sha"),
        "head": shown.get("head"), "base": shown.get("base"), "risk": shown.get("risk"),
        "spec_hash": shown.get("spec_hash"), "policy_hash": state["policy_hash"],
        "runtime_hash": state["runtime_hash"], "binding": binding, "approval_purpose": purpose,
        "approval_action": "approve-work" if work else "approve",
        "approval_findings": (state.get("approval_findings", {}).get(archived["id"], [])
                              if archived else approval_findings(state)),
        "work_plan": {"steps": shown.get("plan", []), "scenarios": shown.get("test_design", []),
                      "working_files": shown.get("working_set", []),
                      "critical_paths": work_critical_paths(state) if task else shown.get("candidate_critical_paths", [])},
        "approvable": bool(task.get("approvable") and state["status"] == "NEEDS_DECISION"
            and (work or merge_hold) and required == binding and not state.get("pending")
            and not state.get("owner_intent") and not drift),
        "diagnostic": diagnostic,
        "technical_recovery": state.get("technical_recovery"),
        "reverification_binding": recovery_binding(state),
        "verification_recovery": task.get("verification_recovery"),
        "technical_continue_allowed": not drift and technical_continue_allowed(state),
        "reviews": frame.get("role_results", {}), "feedback": frame.get("feedback", []),
        "discovery": discovery_document(state),
        "previous_discovery": state.get("discovery_retry"),
        "evidence": {key: shown[key] for key in ("baseline", "candidate_evidence", "independent_baseline",
            "independent_evidence", "candidate_obligations", "integration_obligations",
            "obligations", "acceptance", "ci_evidence", "integration_evidence",
            "postmerge_evidence", "postmerge_checks") if key in shown},
        "pull_request": shown.get("pr")}
    if "goal_evidence" in state:
        document["evidence"]["goal_evidence"] = state["goal_evidence"]
    document["actions"] = owner_actions(state, diagnostic)
    if document["approvable"]:
        document["actions"].append(document["approval_action"])
    document["pending_effect"] = (state.get("pending") or {}).get("id")
    document["recent_actions"] = state.get("human_actions", [])[-30:]
    document["decision_hash"] = fingerprint(document)
    return copy.deepcopy(document)
