"""Purpose-bound owner authority normalized for the portable core."""
from control_plane_core import candidate_authorization, risk_rank, work_authorization
from .paths import is_critical


def _policy(state):
    return {"policy_hash": state["policy_hash"], "runtime_hash": state["runtime_hash"],
            "run_id": state["run_id"]}


def work_critical_paths(state):
    task = state["task"]
    working = task.get("working_set", [])
    planned = [path for path in working if is_critical(path, state["policy"])]
    return sorted(set(planned) | set(task.get("candidate_critical_paths", [])))


def work_binding(state):
    task = state["task"]
    policy = _policy(state)
    if "edit_regions" in task:
        policy["edit_regions"] = task["edit_regions"]
    return work_authorization({**task, "plan": task.get("plan", []), "working_files": task.get("working_set", []),
        "scenarios": task.get("test_design", [])}, policy=policy, goal=state["goal"],
        critical_paths=work_critical_paths(state))


def risk_exceeded(state):
    """Replanning cannot lower a risk that survives retirement of the attempt."""
    task = state.get("task")
    if task:
        return "risk" in task and risk_rank(task["risk"]) > risk_rank(state["goal"]["risk_ceiling"])
    return any(risk_rank(risk) > risk_rank(state["goal"]["risk_ceiling"])
               for item, risk in state.get("carried_risks", {}).items()
               if item not in state["completed"])


def approval_findings(state):
    """Keep severe finding history scoped to the item, outside role inputs."""
    item = (state.get("task") or {}).get("id")
    return state.get("approval_findings", {}).get(item, [])


def approval_binding(state):
    policy = _policy(state)
    findings = approval_findings(state)
    if findings:
        policy["approval_findings"] = findings
    return candidate_authorization(state["task"], policy=policy, goal=state["goal"],
        critical_paths=state["task"].get("candidate_critical_paths", []))


def work_gate(engine):
    """Planning is reviewable before authorization; every later effect rechecks it."""
    task = engine.task
    if task["risk"] != "high":
        return True
    binding = work_binding(engine.state)
    if task.get("work_approval") == binding:
        return True
    task.update(work_approval_required=binding, approval_purpose="work-plan")
    engine.hold("Owner authorization required for this work plan and scope", kind="NEEDS_DECISION", approvable=True)
    return False
