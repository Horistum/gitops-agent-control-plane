"""Offline lower bound for a complete goal, derived from the runtime graph."""
from control_plane_core import merge_authority, workflow_transition

from .contracts import ROLE_SCHEMAS, validate_configuration
from .io import Closed
from .paths import LEGACY
from .verification import validate_selectors


def workflow_path(*, risk="low", adaptive=True, critical=False, challenge=False,
                  start="baseline", return_phase=None):
    """Derive the normal or remaining route directly from the workflow reducer."""
    frame = {"phase": start, "risk": risk, "adaptive": adaptive,
             "critical": critical, "challenge": challenge, "return_phase": return_phase}
    phases = []
    for _ in range(64):
        phase = frame["phase"]
        if phase in phases:
            raise Closed("Workflow route unexpectedly loops")
        phases.append(phase)
        if phase == "done":
            return phases
        frame = workflow_transition(frame, {"kind": "advance"})
    raise Closed("Workflow route exceeds presentation limit")


def model_roles(policy, risk):
    route = workflow_path(risk=risk, adaptive=policy.get("adaptive_agent_graph", True),
                          challenge=policy["challenge"])
    return ["discovery", *(phase for phase in route if phase in ROLE_SCHEMAS)]


def replan_roles(state):
    """Derive a fresh route per unfinished item, crediting retained tests only."""
    active = state.get("task") or {}
    completed = set(state["completed"])
    roles = []
    for item in state["goal"]["items"]:
        key = item["id"]
        if key in completed:
            continue
        current = active if key == active.get("id") else {}
        risk = current.get("risk") or state.get("carried_risks", {}).get(key) or item["risk"]
        frozen = current.get("frozen_tests") or state.get("carried_tests", {}).get(key)
        extra = current.get("supplement") or state.get("carried_checks", {}).get(key, {}).get("supplement")
        roles.extend(role for role in model_roles(state["policy"], risk) if role != "tester" or not frozen or extra)
    return roles


def replan_minimum(state):
    return len(replan_roles(state))


def delivery_plan(policy, goal):
    validate_configuration(policy, goal)
    validate_selectors(policy["execution"]["junit"])
    items = []
    for item in goal["items"]:
        roles = model_roles(policy, item["risk"])
        authority = merge_authority(item["risk"], risk_ceiling=goal["risk_ceiling"],
                                    auto_merge_ceiling=goal["auto_merge_ceiling"])
        items.append({"id": item["id"], "risk": item["risk"], "roles": roles,
                      "minimum_calls": len(roles), "work_approval": item["risk"] == "high",
                      "merge_approval": authority["requires_approval"]})
    minimum = sum(row["minimum_calls"] for row in items)
    limit = policy["limits"]["model_calls"]
    return {"goal": goal["id"], "items": items, "model_calls": limit, "minimum_calls": minimum,
            "fits_budget": minimum <= limit, "remaining": limit - minimum,
            "path_syntax": policy.get("path_syntax", LEGACY),
            "note": "Assumes one successful pass at declared risk. Extra context, repairs and higher risk "
                    "can add calls. Critical paths and severe findings can require approval. "
                    "No model or repository access."}


def plan_table(plan):
    from .formatting import table
    rows = [("Goal", plan["goal"]), ("Path policy", plan["path_syntax"]),
            ("Minimum model calls", f"{plan['minimum_calls']} of {plan['model_calls']}"),
            ("Spare calls" if plan["fits_budget"] else "Missing calls", abs(plan["remaining"]))]
    lines = [table(rows), ""]
    for item in plan["items"]:
        gate = "owner approval for merge" if item["merge_approval"] else "auto-merge subject to checks and scope"
        if item["work_approval"]:
            gate = "owner approval for plan and merge"
        lines.extend([f"{item['id']}  /  {item['risk']} risk  /  {item['minimum_calls']} calls  /  {gate}",
                      "  " + " -> ".join(item["roles"])])
    if not plan["fits_budget"]:
        lines.append("\nBLOCKED  Split the goal or increase the call limit within policy.")
    return "\n".join(lines) + "\n\n" + plan["note"]
