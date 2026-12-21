"""Offline lower bound for a complete goal, derived from the runtime graph."""
from control_plane_core import merge_authority

from .contracts import ROLE_SCHEMAS, validate_configuration
from .explain import workflow_path
from .paths import LEGACY
from .verification import validate_selectors


def delivery_plan(policy, goal):
    validate_configuration(policy, goal)
    validate_selectors(policy["execution"]["junit"])
    items = []
    for item in goal["items"]:
        route = workflow_path(risk=item["risk"], adaptive=policy.get("adaptive_agent_graph", True),
                              challenge=policy["challenge"])
        roles = ["discovery", *(phase for phase in route if phase in ROLE_SCHEMAS)]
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
