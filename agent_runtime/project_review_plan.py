"""Plan the cost of collecting both opinions before spending on repeat reads.

This is a discretionary window inside the existing budget. It is an alternative
to a speculative repair scenario. Never add both estimates to the ledger.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from . import project_repairs
from .change_review import MAX_PATCH
from .project_capacity import observed_cost
from .project_context import PLAN_SEED_BYTES
from .project_windows import supplied


@dataclass(frozen=True)
class ReviewPlan:
    delivery: int
    coordinated: int
    calls: int
    headroom: int
    short_roles: tuple[str, ...]


def _quote(role, floor, balances, window):
    """Use a measured role or its prior reviewer proxy once available."""
    row = balances.get(role, {})
    if role == "architect_accept" and row.get("reserved", 0) <= row.get("not_dispatched", 0):
        row = balances.get("reviewer", {})
    if row.get("reserved", 0) > row.get("not_dispatched", 0):
        return observed_cost(role, floor, balances)
    return floor + (window + 2) // 3


def plan(state, budget, roles, *, current=False, source_bytes=0):
    """Quote one pass and one blind acceptance + supplemental test + fresh review.

    The ordinary path already includes final acceptance. The initial reviewer
    and tester can be repeated, at their observed price or at a working source
    window until charged. Explicit role floors and receipts always win.
    """
    task, policy = state.get("task") or {}, state["policy"]
    if (not roles or not budget or not project_repairs.coordinated(policy)
            or not project_repairs.autonomous(policy) or task.get("consultation")
            or task.get("coverage_review") or task.get("revision_hunks")
            or task.get("critical") or task.get("candidate_critical_paths")
            or task.get("risk") not in {"low", "medium"}):
        return None
    limits = policy["limits"]
    balances = budget["by_role"]
    # Do not project a full planning window onto a small project. Only
    # count paths actually observed on this attempt, without summing the
    # same module across roles. There is no discount on the admission floor.
    observations = (m.get("sources", {}) for m in task.get("memory", {}).values())
    largest = max((sum(row.get("observed_bytes", 0) for row in rows.values())
                   for rows in observations), default=0)
    window = min(limits["context_bytes"], PLAN_SEED_BYTES, max(source_bytes, largest) or PLAN_SEED_BYTES)
    estimates = {}
    normal = Counter()
    for i, (role, floor) in enumerate(roles):
        size = window + (MAX_PATCH if role in {"tester", "reviewer", "architect_accept"} else 0)
        if role == "discovery":
            size = 0
        cost = floor if current and not i else _quote(role, floor, balances, size)
        normal[role] += cost
        estimates[role] = cost
    delivery = normal.total()
    # At review time testing is no longer in the ordinary route. Use an
    # actual tester charge for the possible supplement, never a free call.
    if "tester" not in estimates and (prior := observed_cost("tester", 0, balances)):
        estimates["tester"] = prior
    frozen = task.get("frozen_tests") or {}
    occupied = max(1, len(frozen.get("edits", []))) + bool(task.get("supplement"))
    if (not {"tester", "reviewer", "architect_accept"} <= estimates.keys()
            or not project_repairs.available(policy, task, "tester")
            or len(policy["test_paths"]) <= occupied):
        return ReviewPlan(delivery, 0, len(roles), budget["remaining"] - delivery, ())
    alternate = normal.copy()
    for role in ("architect_accept", "tester", "reviewer"):
        alternate[role] += estimates[role]
    # Keep one batched dependency read for each implementation role still
    # ahead of this turn. These roles have no automatic read after a return.
    calls = len(roles) + 3
    for role in ("test_design", "developer"):
        if role in estimates and roles[0][0] != role:
            alternate[role] += estimates[role]
            calls += 1
    short = tuple(sorted(role for role in limits.get("tokens", {}).get("limits", {})
                         if alternate[role] > balances[role]["remaining"]))
    return ReviewPlan(delivery, alternate.total(), calls, budget["remaining"] - alternate.total(), short)


def lookup_limit(state, budget, roles, payload, previous):
    """Bound further lookups only after the current requested evidence arrived."""
    task = state.get("task") or {}
    activity = task.get("context_activity") or []
    if (not previous or not activity or activity[-1].get("kind") != "need_context"
            or activity[-1].get("rejected") or activity[-1].get("facts")
            or task.get("supplement") or project_repairs.repaired(task)
            or payload["phase"] not in {"architect", "test_design", "developer", "tester"}):
        return None
    requested, sources = task.get("requested_files", []), payload["sources"]
    if (not requested or not all(supplied(q, sources) for q in requested)
            or any(not row.get("content") or row.get("truncated") for row in sources.values())):
        return None
    searches = task.get("search_results", {})
    if (len(searches) != activity[-1].get("searches", 0)
            or any(not result["matches"] or any(not supplied(hit["excerpt"], sources)
                    for hit in result["matches"]) for result in searches.values())):
        return None
    if payload["phase"] == "architect":
        from .project_context import _planning_targets
        targets = _planning_targets(state["policy"])
        if not targets or not all(supplied(q, sources) for q in targets):
            return None
    size = sum(len(row["content"].encode()) for row in sources.values())
    quote = plan(state, budget, roles, current=True, source_bytes=size)
    if not quote or not quote.coordinated:
        return None
    spare = state["policy"]["limits"]["model_calls"] - state["model_calls"] - quote.calls
    return max(0, min(spare, quote.headroom // roles[0][1])) if not quote.short_roles else 0
