"""Normalize operational recovery inputs once for projections and owner actions."""
import copy

from control_plane_core import CoreError, fingerprint, recovery_actions
from control_plane_core.execution import technical_recovery
from .context import role_view
from .contracts import ROLE_SCHEMAS
from .io import Closed, NotDispatched
from .authorization import risk_exceeded

TERMINAL = frozenset({"COMPLETED", "CANCELLED"})
MAX_OWNER_REPLANS = 2


def pending_model_frame(state, binding):
    """Check the exact request and reconstruct the pre-hold frame without mutating state."""
    pending = state.get("pending")
    if not pending or pending.get("kind") != "model" or pending.get("id") != binding:
        raise Closed("Model reconciliation must name the exact pending effect")
    request = pending["request"]
    task = state["task"] or {}
    expected = {"kind": "model", "policy_hash": state["policy_hash"],
                "runtime_hash": state["runtime_hash"], "run_id": state["run_id"],
                "epoch": state["effect_epoch"], "item": task.get("id"),
                "attempt": task.get("attempt"), "turn": task.get("turn", 0)}
    if (fingerprint(request) != binding
            or any(request.get(key) != value for key, value in expected.items())):
        raise Closed("Pending model receipt authority or attempt differs")
    payload = request["payload"]
    phase = payload.get("phase")
    goal = state["goal"]
    if phase == "tester" and task.get("supplement"):
        from .project_checks import supplement_goal
        goal = supplement_goal(state["policy"], goal, task)
    if phase not in ROLE_SCHEMAS or payload.get("goal") != goal:
        raise Closed("Pending model request phase or goal differs")
    holder = state["task"] if state["task"] is not None else state.get("discovery")
    if not isinstance(holder, dict) or not isinstance(payload.get("task"), dict):
        raise Closed("Pending model execution frame is missing")
    restored = copy.deepcopy(holder)
    # hold() changes only these fields. Never roll back source, memory,
    # acceptance, policy or other business data to make a receipt fit.
    if state["task"] and holder.get("phase") == "await_human":
        if holder.get("resume_phase") != phase:
            raise Closed("Held model phase differs from original request")
        for key in ("phase", "resume_phase", "hold_kind", "approvable", "retryable"):
            if key in payload["task"]:
                restored[key] = copy.deepcopy(payload["task"][key])
            else:
                restored.pop(key, None)
    if role_view(restored, phase) != payload["task"]:
        raise Closed("Model execution frame changed; cannot reuse old evidence")
    return holder, restored


def can_cancel_pending_model(state):
    """Local terminal stop only. Never retire an unresolved publication or worker."""
    task, pending = state.get("task") or {}, state.get("pending") or {}
    dispatch = pending.get("dispatch_state")
    cancellable = ((dispatch == "dispatched" and state["status"] == "BLOCKED_POLICY")
                   or (dispatch == "not_started" and state["status"] in
                       {"RUNNING", "WAITING_EXTERNAL", "FAILED", "BLOCKED_POLICY"}))
    return (cancellable and not state.get("owner_intent") and pending.get("kind") == "model"
            and state["policy"]["publication"]["kind"] == "local"
            and not task.get("pr") and not task.get("merge_sha")
            and state["policy"]["reasoning"].get("worker") is None
            and not state.get("external_budget"))


def require_model_budget(state):
    if state["model_calls"] >= state["policy"]["limits"]["model_calls"]:
        raise Closed("Model call budget exhausted. A new attempt cannot reset it.", code="MODEL_BUDGET_EXHAUSTED")


def require_replan(state):
    """Check a new owner intent under the lock and when advertising it."""
    task = state.get("task") or {}
    if state.get("status") in TERMINAL:
        raise Closed("This run has already ended")
    if task.get("merge_sha") or state.get("projection", {}).get("satisfied"):
        raise Closed("Merged work cannot be replanned. Review the merged revision and its evidence.")
    if risk_exceeded(state):
        raise Closed("Replanning cannot lower risk above the hard goal ceiling", code="RISK_CEILING")
    if state.get("owner_intent") or state.get("pending"):
        raise Closed("Reconcile pending effects and owner intent before replanning")
    if (state.get("technical_recovery") or {}).get("exhausted"):
        raise Closed("Technical retry budget exhausted. Continue the exact episode before replanning.")
    if task and state.get("owner_replans", {}).get(task["id"], 0) >= MAX_OWNER_REPLANS:
        raise Closed("Owner replan budget exhausted")
    require_model_budget(state)


def can_replan(state):
    try:
        require_replan(state)
    except Closed:
        return False
    return True


def technical_status(state, now):
    """Project persisted retry deadlines without resetting any work budget."""
    return technical_recovery(state.get("technical_recovery", {}), now=now)


def technical_failure(engine, exc, now):
    """A dispatched model without a receipt remains an explicit owner boundary."""
    state, pending = engine.state, engine.state.get("pending")
    if (pending and pending.get("kind") == "model"
            and pending.get("dispatch_state") != "not_started"
            and not (engine.root / "receipts" / (pending["id"] + ".json")).exists()):
        raise Closed("Indeterminate model call; explicit retry-effect must name " + pending["id"]
                     + "; provider failure: " + str(exc), code="MODEL_OUTCOME_UNKNOWN",
                     details=getattr(exc, "details", {})) from exc
    category = "not_dispatched" if isinstance(exc, NotDispatched) else "transport"
    previous = state.get("technical_recovery", {})
    decision = technical_recovery(previous, now=now, failure_kind=category,
                                  retry_after=getattr(exc, "retry_after", 0))
    state["technical_recovery"] = {**decision["checkpoint"],
        "policy_hash": state["policy_hash"], "runtime_hash": state["runtime_hash"],
        "pending_id": (pending or {}).get("id")}
    return decision


def reset_technical_recovery(state):
    """Explicit owner continuation may reset only an exhausted technical episode."""
    checkpoint = state.get("technical_recovery") or {}
    try:
        decision = technical_recovery(checkpoint, now=0)
    except CoreError as exc:
        raise Closed(str(exc)) from exc
    if decision["action"] != "exhausted":
        return False
    if (state.get("status") != "FAILED" or
            (state.get("diagnostic") or {}).get("code") != "TECHNICAL_RETRY_EXHAUSTED" or
            checkpoint.get("policy_hash") != state["policy_hash"] or
            checkpoint.get("runtime_hash") != state["runtime_hash"] or
            checkpoint.get("pending_id") != (state.get("pending") or {}).get("id")):
        raise Closed("Technical recovery reset does not match the current exhausted episode")
    task = state.get("task")
    if task:
        if task.get("phase") != "await_human" or task.get("hold_kind") != "FAILED":
            raise Closed("Technical recovery task changed before owner continuation")
        pending = state.get("pending") or {}
        if pending.get("kind") == "model":
            # A technical hold adds fields to the role payload. Reusing the
            # same reservation requires the exact original pre-hold frame.
            _, state["task"] = pending_model_frame(state, pending["id"])
        else:
            task["phase"] = task["resume_phase"]
            task["retryable"] = False
    state.setdefault("technical_recovery_history", []).append(dict(checkpoint))
    state.pop("technical_recovery")
    state.update(status="RUNNING")
    state.pop("reason", None)
    state.pop("diagnostic", None)
    return True


def task_recovery(state):
    """Do not mutate state or reset lifetime budgets while projecting recovery."""
    task = state.get("task") or {}
    policy_limits = state["policy"]["limits"]
    limits = {"max_agent_calls_per_task": policy_limits["model_calls"]}
    # Production policy requires this field. Preserve the core's legacy default
    # for minimal read-only projections instead of inventing a second default.
    if "context_rounds" in policy_limits:
        limits["max_context_rounds"] = policy_limits["context_rounds"]
    diagnostic = state.get("diagnostic") or {}
    view = {**task, "pending": state.get("pending"), "agent_calls": state["model_calls"],
            "owner_replans": state.get("owner_replans", {}).get(task.get("id"), 0),
            "failure_code": diagnostic.get("code", task.get("failure_code"))}
    limits["max_owner_replans"] = MAX_OWNER_REPLANS if can_replan(state) else 0
    return recovery_actions(view, limits)
