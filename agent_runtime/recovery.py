"""Normalize operational recovery inputs once for projections and owner actions."""
import copy

from control_plane_core import CoreError, recovery_actions
from control_plane_core.execution import technical_recovery
from .io import Closed, NotDispatched
from .authorization import risk_exceeded


def technical_status(state, now):
    """Project persisted retry deadlines without resetting any work budget."""
    return technical_recovery(state.get("technical_recovery", {}), now=now)


def technical_failure(engine, exc, now):
    """A dispatched model without a receipt remains an explicit owner boundary."""
    state, pending = engine.state, engine.state.get("pending")
    if (pending and pending.get("kind") == "model"
            and pending.get("dispatch_state") != "not_started"
            and not engine.store.recorded(pending["id"])):
        raise Closed("Indeterminate model call; explicit retry-effect must name " + pending["id"]
                     + "; provider failure: " + str(exc), code="MODEL_OUTCOME_UNKNOWN",
                     details=getattr(exc, "details", {})) from exc
    category = "not_dispatched" if isinstance(exc, NotDispatched) else "transport"
    previous, delay = state.get("technical_recovery", {}), getattr(exc, "retry_after", 0)
    decision = technical_recovery(previous, now=now, failure_kind=category)
    state["technical_recovery"] = {**decision["checkpoint"],
        # The core knows only its own delays. A longer one that the provider names is respected.
        "next_attempt": max(decision["checkpoint"]["next_attempt"], now + delay), "asked_to_wait": delay > 0,
        "policy_hash": state["policy_hash"], "runtime_hash": state["runtime_hash"],
        "pending_id": (pending or {}).get("id")}
    return decision


def release_hold(task, reserved):
    """hold() changes only these fields. Give them the values that a reserved model request shows."""
    for key in ("phase", "resume_phase", "hold_kind", "approvable", "retryable"):
        if key in reserved:
            task[key] = copy.deepcopy(reserved[key])
        else:
            task.pop(key, None)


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
        if pending.get("dispatch_state") == "not_started":
            # The same request has to be sent, or its reservation would be lost.
            release_hold(task, pending["request"]["payload"]["task"])
        else:
            task["phase"] = task["resume_phase"]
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
    # An unanswered effect does not keep the owner in the attempt. Only an earlier cancel does.
    view = {**task, "pending": state.get("owner_intent") == "cancel", "agent_calls": state["model_calls"],
            "owner_replans": state.get("owner_replans", {}).get(task.get("id"), 0),
            "failure_code": diagnostic.get("code", task.get("failure_code"))}
    if risk_exceeded(state) or state["model_calls"] >= policy_limits["model_calls"]:
        limits["max_owner_replans"] = 0
    return recovery_actions(view, limits)
