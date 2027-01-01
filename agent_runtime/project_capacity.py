"""Protect potential repairs from speculative project reads. No authority or reservations."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from . import project_checks, project_repairs
from .change_review import REVIEW_ROLES
from .io import Closed, canonical
from .project_context import downstream_roles, reserve_request
from .token_budget import admission_estimate


@dataclass(frozen=True)
class Capacity:
    repairs: int
    chief: bool
    extra_calls: int
    extra_tokens: int
    protected_calls: int
    protected_tokens: int
    short_calls: int
    short_tokens: int
    short_roles: tuple[str, ...]
    optional_calls: int
    optional_tokens: int | None
    test_repairs: int = 0
    initial_correction: bool = False
    delivery_margin: int = 0
    repair_lookup: int = 0


def repair_state(state, task, *, production):
    """Project a supplement without changing the live controller or granting test paths."""
    projected = dict(task, memory={}, role_results={})
    if task.get("frozen_tests") and not task.get("supplement"):
        if not project_checks.can_extend(state["policy"], projected):
            return None
        criteria = [r["id"] for r in state["goal"]["items"][0]["acceptance"] if r["kind"] == "behavior"]
        project_checks.request_extension(state["policy"], projected, "", criteria)
        if production:
            projected["supplement"]["unfixed_head"] = task.get("head") or "0" * 40
    return dict(state, task=projected)


def _repair_work(state, roles):
    """Quote corrections at the next review, preserving the already priced tail.

    A medium-risk reviewer finding adds developer, supplemental tester and
    reviewer. Architect acceptance is already in the normal route. A later
    finding at acceptance also needs a fresh acceptance. Never count a test
    module already frozen or currently being written as another free slot.
    """
    from .project_consult import CONSULT_BYTES, can_consult

    policy = state["policy"]
    task = state.get("task") or {}
    if task.get("coverage_review"):
        # Until the blind opinion lands, the current correction is already
        # in downstream_roles but its path and counter have not been charged.
        # Quote new contingencies only after the actual route is committed.
        return 0, 0, [], None
    if not task and state.get("carried_tests"):
        key = state["goal"]["items"][0]["id"]
        task = dict(state.get("carried_checks", {}).get(key, {}), frozen_tests=state["carried_tests"].get(key))
    frozen = task.get("frozen_tests") or {}
    occupied = max(1, len(frozen.get("edits", []))) + bool(task.get("supplement"))
    available = max(0, len(policy["test_paths"]) - occupied)
    repairs = min(project_repairs.remaining(policy, task, "developer"), available)
    tests = 0
    if project_repairs.separate(policy):
        tests = min(project_repairs.remaining(policy, task, "tester"), available - repairs)
    next_review = next((role for role, _ in roles if role in REVIEW_ROLES), None)
    if not (repairs or tests) or not next_review or task.get("revision_hunks"):
        return 0, 0, [], None
    amended = repair_state(state, task, production=bool(repairs))
    if amended is None:
        return 0, 0, [], None
    cycle = ["developer", *downstream_roles(amended, "developer")]
    if next_review not in cycle:
        raise Closed("Cannot price the review path against this project risk.")
    steps = cycle[:cycle.index(next_review) + 1]
    work = [(role, len(canonical(reserve_request(amended, role)))) for role in steps]
    # One potential advice call is distinct from an obligatory chief_plan.
    # An active consultation already has its own admission and return route.
    advice = None
    if can_consult(policy, task, next_review):
        advisory = dict(state, task=dict(task, consultation={"role": next_review}))
        size = len(canonical(reserve_request(advisory, "chief_plan", consultation=True)))
        advice = ("chief_plan", size + min(CONSULT_BYTES, policy["limits"]["context_bytes"]))
    return repairs, tests, work, advice


def recovery_estimate(minimum, row):
    """Include unknown charges, exclude non-dispatches, never discount the floor."""
    billed = row.get("reserved", 0) - row.get("not_dispatched", 0)
    return max(minimum, (row["charged"] + billed - 1) // billed) if billed else minimum


def observed_cost(role, minimum, balances):
    """Use a prior review for unobserved acceptance of the same candidate.

    All review roles receive the patch and independent evidence. A measured
    cost for this specific role always supersedes the proxy.
    """
    row = balances.get(role, {})
    if role in REVIEW_ROLES and row.get("reserved", 0) <= row.get("not_dispatched", 0):
        row = balances.get("reviewer", {})
    return recovery_estimate(minimum, row)


def capacity(state, budget, roles):
    """Read-only optional headroom for (role, quote) pairs including this request.

    Future repairs are estimates, never a hard barrier to completing a clean
    route. Use observed mean charges when larger than a repair's minimum.
    Recompute after each real observation, including owner budget changes.
    """
    from .project import TOKEN_ALLOWANCES

    policy = state["policy"]
    if (policy.get("project_workflow", {}).get("delivery_economy") != "v1"
            or not roles or (state.get("task") or {}).get("consultation")):
        return None
    limits = policy["limits"]
    settings = limits.get("tokens", TOKEN_ALLOWANCES)
    overhead = budget["calibrated_overhead"] if budget else settings["overhead"]
    balances = budget["by_role"] if budget else {}
    remaining = budget["remaining"] if budget else settings.get("total")
    calls = limits["model_calls"] - state.get("model_calls", 0) - len(roles)
    repairs, tests, work, advice = _repair_work(state, roles)
    task = state.get("task") or {}
    automatic = project_repairs.autonomous(policy)
    primary = (project_repairs.baseline_available(policy, task)
               and not state.get("carried_tests") and any(role == "tester" for role, _ in roles))
    planned = Counter()
    for index, (role, cost) in enumerate(roles):
        # Price the current request exactly. Before offering another read,
        # protect the measured cost of finishing a repair through acceptance.
        # No additional ledger entry and no hard stop on a historical mean.
        if index and automatic:
            cost = observed_cost(role, cost, balances)
        planned[role] += cost
    caps = {role: (balances[role]["remaining"] if budget else cap)
            for role, cap in settings.get("limits", {}).items()}

    def quote(role, size):
        cost = admission_estimate(size, overhead, settings["output_reserve"])
        return recovery_estimate(cost, balances.get(role, {}))

    cycle = {role: quote(role, size) for role, size in work}
    advice_cost = quote(*advice) if advice else 0
    initial_cost = planned["tester"] if primary else 0
    normal = sum(planned.values())
    margin = normal - sum(cost for _, cost in roles)

    def headroom(count, proof_only, chief, initial=False):
        # A proof-only correction starts at the tester. All independent reviews
        # on its return path are still required.
        extra_calls = count * len(work) - proof_only + int(chief)
        extra_tokens = count * sum(cycle.values()) - proof_only * cycle.get("developer", 0)
        extra_tokens += advice_cost if chief else 0
        room = None if remaining is None else remaining - normal - extra_tokens
        head = {role: balance - planned[role] - count * cycle.get(role, 0)
                for role, balance in caps.items()}
        if "developer" in head:
            head["developer"] += proof_only * cycle.get("developer", 0)
        if chief and "chief_plan" in head:
            head["chief_plan"] -= advice_cost
        if initial:
            extra_calls += 1
            extra_tokens += initial_cost
            if room is not None:
                room -= initial_cost
            if "tester" in head:
                head["tester"] -= initial_cost
        return extra_calls, extra_tokens, room, head

    # If all contingencies cannot fit, keep as many whole evidence-bearing
    # cycles as possible. Leave at most one lookup on this constrained turn.
    # A hypothetical consultation alone cannot deliver a repair.
    chief = bool(advice)
    target_calls, target_tokens, room, cap_room = headroom(repairs + tests, tests, chief, primary)
    reserve_lookup = automatic and repairs and roles[0][0] in {"test_design", "tester", *REVIEW_ROLES}
    if reserve_lookup:
        target_calls += 1
        target_tokens += cycle["developer"]
        if room is not None:
            room -= cycle["developer"]
        if "developer" in cap_room:
            cap_room["developer"] -= cycle["developer"]
    short_calls = max(0, target_calls - calls)
    short_tokens = max(0, -(room or 0))
    short_roles = tuple(sorted(role for role, balance in cap_room.items() if balance < 0))

    def fits(quote, *, lookup=False):
        requests, _, tokens, caps_left = quote
        role, price = roles[0]
        return (requests + int(lookup) <= calls and (tokens is None or tokens >= (price if lookup else 0))
                and all(left >= (price if lookup and name == role else 0) for name, left in caps_left.items()))

    # Keep the original rolling horizon. Separating the two ceilings must
    # not starve planning by protecting twice as many hypothetical returns.
    # Prefer the costlier source route, then a smaller tester-only return.
    horizon = min(repairs + tests, limits["repairs"])
    # An active production fix has already been charged to the repair
    # allowance. Prefer one affordable dependency read to a hypothetical
    # later repair, but never borrow from the actual return route.
    active = (automatic and roles[0][0] == "developer" and task.get("repairs")
              and task.get("supplement") and not task.get("context_rounds")
              and not task.get("requested_files"))
    # After an expensive plan the first implementation can be left with
    # no dependency read at all. Give it precedence over a *second* repair
    # or advice only when one full recovery cycle still fits as well.
    initial_development = (automatic and project_repairs.coordinated(policy)
                           and roles[0][0] == "developer" and task.get("edit_regions")
                           and task.get("head") == task.get("base") and not task.get("repairs")
                           and not task.get("frozen_tests") and not task.get("context_rounds")
                           and not task.get("requested_files") and not task.get("revision_hunks"))
    first_implementation = bool(initial_development and repairs and fits(headroom(1, 0, False), lookup=True))
    first_developer_read = first_implementation or bool(active and fits(headroom(0, 0, False), lookup=True))
    windows = ((count, proof_only) for count in range(horizon, -1, -1)
               for proof_only in range(max(0, count - repairs), min(tests, count) + 1))
    for count, proof_only in windows:
        if first_implementation and count == proof_only:
            continue  # Keep the promised production repair, even if two test-only returns fit.
        protected = headroom(count, proof_only, False)
        if fits(protected, lookup=first_developer_read):
            break
    # Preserve the first planning lookup ahead of contingent work. A test
    # correction that can save the whole suite takes priority over advice.
    first_read = first_developer_read or (roles[0][0] == "architect" and not task.get("context_rounds")
                  and fits(protected, lookup=True))
    initial = primary and fits(headroom(count, proof_only, False, True), lookup=first_read)
    if initial:
        protected = headroom(count, proof_only, False, True)
    if count and chief:
        # Planning can need one dependency lookup before any correction is
        # possible. A speculative referral must not consume its only slot.
        with_advice = headroom(count, proof_only, True, initial)
        if fits(with_advice, lookup=first_read):
            protected = with_advice
    protected_calls, protected_tokens, room, cap_room = protected
    spare = max(0, calls - protected_calls)
    window_calls = horizon * len(work) - max(0, horizon - repairs) + int(chief) + int(primary)
    # Protect one developer evidence turn before speculative repeat lookups.
    # This is an allocation within discretionary space, never a ledger entry.
    # Subtract from global headroom before applying the requesting role's cap.
    lookup = 0
    if reserve_lookup and count > proof_only and spare:
        price = cycle["developer"]
        first_design = roles[0][0] == "test_design" and not task.get("context_rounds")
        if (cap_room.get("developer", price) >= price
                and (not first_design or spare > 1)
                and (room is None or room >= price + (roles[0][1] if first_design else 0))):
            lookup = price
            protected_tokens += price
            protected_calls += 1
            window_calls += 1
            spare -= 1
            if room is not None:
                room -= price
    if automatic and any(balance < 0 for balance in cap_room.values()):
        # A later role already lacks its observed allowance. Leave the hard
        # decision to actual admission and stop offering optional reads.
        room = 0
    elif roles[0][0] in cap_room:
        limit = cap_room[roles[0][0]]
        room = limit if room is None else min(room, limit)
    return Capacity(repairs, chief, target_calls, target_tokens, protected_calls, protected_tokens,
                    short_calls, short_tokens, short_roles, min(1, spare) if protected_calls < window_calls else spare,
                    None if room is None else max(0, room), tests, primary, margin, lookup)
