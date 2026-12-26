"""Owner-only re-observation of exact completed verification inputs."""
from control_plane_core import CoreError, fingerprint
from control_plane_core.reverification import MAX_REVERIFICATIONS, authority, binding, failed_observation, resume
from .io import Closed


def current_authority(state):
    return authority(state.get("task") or {}, policy=state["policy_hash"],
                     goal=fingerprint(state["goal"]), runtime=state["runtime_hash"])


def recovery_binding(state):
    if (state.get("pending") or state.get("owner_intent")
            or (state.get("technical_recovery") or {}).get("exhausted")):
        return None
    if tip_can_be_observed_again(state):
        return fingerprint({"authority": current_authority(state), "completion": state["completion_recovery"]})
    if not (state.get("task") or {}).get("verification_recovery"):
        return None
    return binding(state.get("task") or {}, current_authority(state))


def tip_can_be_observed_again(state):
    """A finished goal has no task. Its last observation concerns the tip of the base branch."""
    record = state.get("completion_recovery")
    return bool(record and state["status"] == "WAITING_EXTERNAL" and record["reverifications"] < MAX_REVERIFICATIONS)


def record_failure(engine, phase, receipt):
    engine.task["verification_recovery"] = failed_observation(current_authority(engine.state), phase, receipt)


def reverify(engine, expected):
    if not expected or recovery_binding(engine.state) != expected:
        raise Closed("Reverification binding is stale, unavailable or exhausted")
    if tip_can_be_observed_again(engine.state):
        engine.state["completion_recovery"]["reverifications"] += 1
        engine.state["effect_epoch"] += 1  # Otherwise the receipt of the failed observation would answer.
        engine.state.update(status="RUNNING")
        return
    try:
        result = resume(engine.task, current_authority(engine.state), expected)
    except CoreError as exc:
        raise Closed(str(exc)) from exc
    engine.task.setdefault("verification_recovery_history", []).append(result["record"])
    engine.task.pop("verification_recovery")
    engine.task.update(phase=result["phase"], reverifications=result["reverifications"], retryable=False)
    engine.task.pop("hold_kind", None)
    engine.state.update(status="RUNNING")
    # Only verification receipts get a new key. Model identities and budgets stay intact.
