"""Local cost comparisons for budget inspection. Never an input to model dispatch."""
from __future__ import annotations

from collections import Counter
from statistics import median_low

from .contracts import ROLE_SCHEMAS
from .project import Project
from .project_context import is_project
from .project_forecast import remaining_roles
from .project_usage import reported
from .store import Store, validate_authority
from .usage import usage_report


def _sample(project, run_id, policy, roles):
    root, state = project._run(run_id)
    if state["status"] != "COMPLETED" or state.get("pending") or not is_project(state):
        return
    validate_authority(state)
    other = state["policy"]
    # Compare like configurations only. Never read receipts of another
    # checkout, a different provider or a broader source scope.
    if (any(other[key] != policy[key] for key in
            ("reasoning", "challenge", "risk_ceiling", "allowed_paths", "protected_paths", "critical_paths"))
            or other["project_workflow"].get("quality_control") != "v2"):
        return
    report = usage_report(Store(root, state=state))
    total, partial = reported(report)
    if (partial or total is None or report["protocol_errors"] or report["not_dispatched"]
            or report["completed_items"] != 1):
        return
    counts, spent = Counter(), Counter()
    for row in report["calls"]:
        phase = row["phase"]
        if phase not in ROLE_SCHEMAS:
            return
        counts[phase] += 1
        spent[phase] += row["usage"]["input_tokens"] + row["usage"]["output_tokens"]
    if all(counts[role] for role in roles):
        # Price one call per remaining role. Do not extrapolate earlier
        # repair counts, extra lookups or provider cache discounts.
        return total, sum((spent[r] + counts[r] - 1) // counts[r] for r in roles)


def print_sample(state, charged):
    if state.get("pending") or (state.get("task") or {}).get("consultation"):
        return
    from .project_repairs import autonomous
    replan = state["status"] == "FAILED" and autonomous(state["policy"])
    if replan:
        from .planning import replan_roles
        from .recovery import can_replan
        if not can_replan(state):
            return
        roles = replan_roles(state)
    else:
        roles = remaining_roles(state)
    if not roles:
        return
    try:
        policy = state["policy"]
        project = Project(policy["product"])
        recent = project.history(status="COMPLETED", limit=3)
        costs = [_sample(project, row["run_id"], policy, roles) for row in recent]
    except (OSError, ValueError, RuntimeError, LookupError, TypeError, AttributeError, OverflowError):
        # A corrupt earlier observation cannot block a live run or disclose
        # the previous objective, receipt paths or provider diagnostics.
        print("Historical estimate unavailable. Check retained project evidence.")
        return
    samples = [pair for pair in costs if pair is not None]
    if samples:
        totals, remaining = zip(*samples)
        forecast = median_low(remaining)
        print("Comparable completed runs", len(samples), "| reported tokens", min(totals), "to", max(totals))
        label = "Historical replan estimate" if replan else "Historical one-pass estimate"
        print(label, "| remaining", forecast, "| including charges", charged + forecast)
        print("Uses the lower median of per-run role estimates. Advisory only. Excludes future extra turns.")
