"""Read-only token scenarios for one local project goal. No provider or Git access."""
from __future__ import annotations

from dataclasses import dataclass, replace

from .change_review import MAX_PATCH, REVIEW_ROLES
from .contracts import ROLE_SCHEMAS
from .io import canonical
from .project import TOKEN_ALLOWANCES
from .project_capacity import capacity, observed_cost
from .project_consult import CONSULT_BYTES, recovery_routes
from .project_context import PLAN_SEED_BYTES, downstream_roles, reserve_request
from .project_test_sources import SEED_BYTES
from .token_budget import admission_estimate


@dataclass(frozen=True)
class _Cost:
    role: str
    base: int
    context: int
    followup: int


def _priced_proposal(state):
    """Preview the review inputs while a proposed suite awaits its negative control.

    Only the forecast sees this copy. An apply proposal contains new edits,
    while independent_baseline already has the complete prefix. Neither is
    verified evidence or permission to skip an execution.
    """
    from .project_repairs import coordinated
    task = state.get("task") or {}
    phase = task.get("phase")
    if (state.get("pending") or not coordinated(state["policy"])
            or phase not in {"apply_tester", "independent_baseline"}):
        return state
    draft = task.get("proposal" if phase == "apply_tester" else "proposed_tests") or {}
    if not draft.get("checks") or not draft.get("edits") or draft.get("restore_primary"):
        return state
    old = task.get("frozen_tests") or {}
    if old and not task.get("supplement"):
        return state
    edits = draft["edits"]
    if phase == "apply_tester":
        edits = [*old.get("edits", []), *edits]
    tests = dict(edits=edits, checks=draft["checks"], bindings=draft["bindings"])
    projected = dict(task, frozen_tests=tests)
    projected.pop("supplement", None)
    return dict(state, task=projected)


def remaining_roles(state):
    """Include the current request once. Apply steps already have a proposal."""
    if state.get("completed"):
        return []
    task = state.get("task") or {}
    phase = task.get("phase", "discovery")
    if phase == "await_human":
        phase = task["resume_phase"]
    if phase in {"apply_developer", "apply_tester"}:
        if phase == "apply_tester" and task.get("proposal", {}).get("restore_primary"):
            return ["tester", *downstream_roles(state, "tester")]
        return downstream_roles(state, phase.removeprefix("apply_"))
    if phase == "baseline" and task.get("saved_candidate"):
        phase = "verify"
    current = phase in ROLE_SCHEMAS and not (phase == "tester" and task.get("frozen_tests")
                                             and not task.get("supplement"))
    return ([phase] if current else []) + downstream_roles(state, phase)


def _context_bytes(state, role, *, followup=False):
    """Fill the normal source windows and allow for bounded review evidence."""
    policy = state["policy"]
    size = policy["limits"]["context_bytes"]
    if not followup:
        if role == "discovery" and not state["goal"]["items"][0]["context"]:
            size = 0
        elif role in {"architect", "chief_plan"}:
            extra = 0
            if role == "architect" and policy["project_workflow"].get("delivery_economy") == "v1":
                from .project_navigation import NAMED_BYTES
                extra = NAMED_BYTES
            size = min(size, PLAN_SEED_BYTES + extra)
        elif role == "test_design":
            size = min(size, PLAN_SEED_BYTES + SEED_BYTES)
    task = state.get("task") or {}
    patch = ("draft_digest" in policy["project_workflow"] or
             (task.get("repairs") and task.get("head") != task.get("base")))
    if role in REVIEW_ROLES or role == "tester" or (role == "developer" and patch):
        size += MAX_PATCH
    return size


def _next_request(state, estimate, later_minimum):
    if state.get("pending"):
        return estimate  # The replacement quote comes from the ledger.
    diagnostic = state.get("diagnostic") or {}
    if diagnostic.get("code") != "TOKEN_BUDGET_EXHAUSTED":
        return None
    details = diagnostic["details"]
    # A later role's immutable ceiling can prevent the current call. Its
    # estimate belongs to the later row, not to the current role.
    if details.get("deferred_by"):
        return None
    # The current request includes the delivery reserve in the admission
    # diagnostic. Only extra context included it in legacy diagnostics.
    frame = state.get("task") or state.get("discovery") or {}
    included = details.get("delivery_reserve")
    if included is None:
        included = later_minimum if details["scope"] == "run" and frame.get("context_rounds") else 0
    return details["estimated"] - included


def _forecast(state, roles, overhead, output, estimate):
    frame = state.get("task") or state.get("discovery") or {}
    rows = []
    for role in roles:
        consultation = bool(not rows and role == "chief_plan" and frame.get("consultation"))
        minimum = reserve_request(state, role, consultation=consultation)
        size = len(canonical(minimum))
        # Frozen tests are inside the source window, not additional to it.
        fixed = sum(len(row["content"].encode()) for row in minimum["input"].get("sources", {}).values())
        issue = frame.get("consultation") or {}
        retry = role == "developer" and issue.get("retry_bytes")
        if retry:
            # A first implementation on the untouched base has no patch.
            size = max(size, issue["retry_bytes"])
            fixed = issue["retry_region_bytes"] + (0 if issue.get("fresh_evidence") else MAX_PATCH)
        followup = max(0, _context_bytes(state, role, followup=True) - fixed)
        active_lookup = not rows and (frame.get("context_rounds") or frame.get("requested_files"))
        window = followup if active_lookup else max(0, _context_bytes(state, role) - fixed)
        if consultation:
            window = min(window, CONSULT_BYTES)
        rows.append(_Cost(role, admission_estimate(size, overhead, output),
                          admission_estimate(size + window, overhead, output),
                          0 if consultation or retry else admission_estimate(size + followup, overhead, output)))
    quote = _next_request(state, estimate, sum(row.base for row in rows[1:]))
    if quote is not None:
        rows[0] = replace(rows[0], base=quote, context=quote)
    return rows


def _shortfall(state, rows, budget):
    remaining = state["policy"]["limits"]["model_calls"] - state.get("model_calls", 0)
    if len(rows) > remaining:
        return "insufficient calls"
    if budget:
        for role in state["policy"]["limits"].get("tokens", {}).get("limits", {}):
            if sum(r.base for r in rows if r.role == role) > budget["by_role"][role]["remaining"]:
                return "insufficient role allowance for " + role
    return ""


def _scenarios(state, roles, overhead, output, estimate, budget):
    """Price a specific return route, including any newly mandatory supplement."""
    if not (state.get("task") or {}).get("consultation"):
        return [(None, _forecast(state, roles, overhead, output, estimate))]
    scenarios = []
    for action, _, amended, steps in recovery_routes(state):
        rows = _forecast(amended, ["chief_plan", *steps], overhead, output, estimate)
        if budget and state["task"]["consultation"].get("fresh_evidence"):
            for index, row in enumerate(rows[1:], 1):
                floor = observed_cost(row.role, row.base, budget["by_role"])
                rows[index] = replace(row, base=floor, context=max(floor, row.context))
        scenarios.append((action, rows))
    return sorted(scenarios, key=lambda pair: (bool(_shortfall(state, pair[1], budget)),
                                                sum(r.base for r in pair[1])))


def _review_forecast(state, budget, rows, replacement=None, *, brief=False):
    """Quote alternative paths, never sum the review plan and full recovery."""
    from .project_review_plan import plan
    if not budget or not rows:
        return ""
    costs = [(r.role, r.base) for r in rows]
    current = _next_request(state, replacement, 0) is not None
    estimate = plan(state, budget, costs, current=current)
    # High-risk work cannot use the joint two-review shortcut. A separate
    # proof transfer may still be available through *all* mandatory reviews.
    proof = None
    delivery = estimate.delivery if estimate else None
    if (state.get("task") or {}).get("frozen_tests") and costs[0][0] in {"tester", *REVIEW_ROLES}:
        if not current:
            role, floor = costs[0]
            costs[0] = role, observed_cost(role, floor, budget["by_role"])
        room = capacity(state, budget, costs)
        if room and room.proof_plan:
            proof = room.proof_plan
            if delivery is None:
                delivery = sum(price for _, price in costs) + room.delivery_margin
    if delivery is None:
        return ""
    calls = state["policy"]["limits"]["model_calls"] - state.get("model_calls", 0)

    def alternative(name, tokens, route):
        text = f" | {name} ~{tokens} ({route.calls} calls)"
        if tokens > budget["remaining"]:
            text += f" short ~{tokens - budget['remaining']} tokens"
        if route.calls > calls:
            missing = route.calls - calls
            text += f" short {missing} {'call' if missing == 1 else 'calls'}"
        if route.short_roles:
            text += " role limits " + ", ".join(route.short_roles)
        return text

    text = f"one pass ~{delivery}"
    if delivery > budget["remaining"]:
        text += f" short ~{delivery - budget['remaining']} tokens"
    if proof:
        text += alternative("with chief test transfer and fresh reviews", proof.tokens, proof)
        if brief or not estimate:
            return text
    if estimate.evidence_retry:
        text += alternative("with production repair and evidence retry", estimate.evidence_retry.tokens,
                            estimate.evidence_retry)
        if brief:
            return text
    if estimate.chief_retry:
        text += alternative("with production repair and chief-guided return", estimate.chief_retry.tokens,
                            estimate.chief_retry)
        if brief:
            return text
    if estimate.repair:
        text += alternative("with production repair", estimate.repair.tokens, estimate.repair)
        if brief:
            return text
    if estimate.coordinated:
        text += alternative("with joint review and test correction", estimate.coordinated, estimate)
    if estimate.mixed:
        text += alternative("with joint review and production repair", estimate.mixed.tokens, estimate.mixed)
    return text


def progress_estimate(state, budget):
    """A read-only progress suffix. Never interrupt a completed tick for a forecast."""
    from .io import Closed
    from .project_repairs import coordinated
    if not budget or not coordinated(state["policy"]) or state.get("pending"):
        return ""
    try:
        if state["status"] != "RUNNING":
            return ""
        roles = remaining_roles(state)
        if not roles:
            return ""
        preview = _priced_proposal(state)
        prefix = " | proposed tests included" if preview is not state else ""
        output = state["policy"]["limits"]["tokens"]["output_reserve"]
        scenarios = _scenarios(preview, roles, budget["calibrated_overhead"], output, None, budget)
        value = _review_forecast(preview, budget, scenarios[0][1], brief=True) if scenarios else ""
        return prefix + " | remaining " + value if value else ""
    except (Closed, ValueError, KeyError, TypeError):
        return " | forecast unavailable"


def status_forecast(state, budget):
    """A current one-pass estimate. Do not treat already reserved requests as new work."""
    if (state["policy"].get("project_workflow", {}).get("quality_control") != "v2"
            or state.get("pending") or state["status"] not in {"RUNNING", "BLOCKED_POLICY"}
            or (state["status"] == "BLOCKED_POLICY"
                and (state.get("diagnostic") or {}).get("code") != "TOKEN_BUDGET_EXHAUSTED")):
        return []
    roles = remaining_roles(state)
    if not roles:
        return []
    preview = _priced_proposal(state)
    proposed = preview is not state
    state = preview
    limits = state["policy"]["limits"]
    quotes = _scenarios(state, roles, budget["calibrated_overhead"], limits["tokens"]["output_reserve"],
                        None, budget)
    if not quotes:
        return []
    # Show the range of structural alternatives. Actual dispatch also enforces
    # the remaining call allowance, per-role limits and the full request size.
    cost = sum(row.base for row in quotes[0][1])
    planning = max(sum(row.context for row in rows) for _, rows in quotes)
    line = f"remaining base {cost} | context estimate {planning} | one pass"
    if proposed:
        line += " | proposed tests included"
    blocked = _shortfall(state, quotes[0][1], budget)
    if blocked:
        line += " | " + blocked
    if cost > budget["remaining"]:
        line += f" | short by {cost - budget['remaining']} at base"
    elif planning > budget["remaining"]:
        line += " | context may exceed budget"
    result = [("Token forecast", line)]
    route = _review_forecast(state, budget, quotes[0][1])
    if route:
        result.append(("Working estimate", route))
    return result


def _show_contingency(state, budget, rows, base, context):
    """Keep discretionary headroom separate from the mandatory route and ledger."""
    room = capacity(state, budget, [(row.role, row.base) for row in rows])
    if not room or not (room.repairs or room.test_repairs or room.initial_correction or room.delivery_margin):
        return
    targets = f"repairs {room.repairs}"
    if state["policy"].get("project_workflow", {}).get("evidence_review") == "v1":
        targets = f"production repairs {room.repairs} | test repairs {room.test_repairs}"
    if room.initial_correction:
        targets += " | initial test correction 1"
    if room.delivery_margin:
        print("Observed later role costs above base", room.delivery_margin, "| protected from optional reads")
    print("Recovery target |", targets, "| chief advice", int(room.chief),
          "| additional calls", room.extra_calls, "| estimated additional tokens", room.extra_tokens)
    print("With recovery | base", base + room.extra_tokens + room.delivery_margin,
          "| context plus recovery", max(context, base + room.delivery_margin) + room.extra_tokens)
    print("Protected from optional lookups at base | calls", room.protected_calls,
          "| estimated tokens", room.protected_tokens, "| no charge or guarantee")
    if room.repair_lookup:
        print("Includes one developer repair lookup | estimated tokens", room.repair_lookup)
    if room.short_tokens or room.short_calls or room.short_roles:
        print("Full recovery target short at base | tokens", room.short_tokens, "| calls", room.short_calls,
              "| role limits", ", ".join(room.short_roles) or "-")


def _print_forecast(state, roles, budget=None, estimate=None):
    preview = _priced_proposal(state)
    if preview is not state:
        print("Review forecast includes proposed tests pending independent verification.")
        state = preview
    limits = state["policy"]["limits"]
    settings = limits.get("tokens", TOKEN_ALLOWANCES)
    overhead = budget["calibrated_overhead"] if budget else settings["overhead"]
    charged = budget["charged"] if budget else 0
    limit = budget["limit"] if budget else settings.get("total")
    available = limits["model_calls"] - state.get("model_calls", 0)
    if not roles:
        print("Token forecast | no further model calls on the normal route.")
        return charged
    options = _scenarios(state, roles, overhead, settings["output_reserve"], estimate, budget)
    if not options:
        print("No permitted consultation return path. More tokens cannot grant additional test authority.")
        return charged
    action, rows = options[0]
    if action:
        for choice, alternative in options:
            print("Chief route", choice, "|", " -> ".join(r.role for r in alternative),
                  "| calls", len(alternative), "| base", sum(r.base for r in alternative),
                  "| with context", sum(r.context for r in alternative),
                  _shortfall(state, alternative, budget))
        print("Detail favors routes within the call and role limits, then the lowest base estimate.")
    minimum = sum(row.base for row in rows)
    context = sum(row.context for row in rows)
    print("Token forecast | one pass |", len(rows), "call" if len(rows) == 1 else "calls", "| overhead", overhead,
          "| output reserve", settings["output_reserve"], "per call")
    print(f"  {'Role':<18} {'Base':>12} {'With context':>14}")
    planned = {}
    for row in rows:
        # A consultation and a later mandatory plan review share one cap.
        planned[row.role] = planned.get(row.role, 0) + row.context
        cap = settings.get("limits", {}).get(row.role)
        if cap is not None and budget:
            cap = budget["by_role"][row.role]["remaining"]
        warning = f"  exceeds role balance {cap}" if cap is not None and planned[row.role] > cap else ""
        print(f"  {row.role:<18} {row.base:>12} {row.context:>14}{warning}")
    print(f"  {'Remaining':<18} {minimum:>12} {context:>14}")
    if budget:
        print("Estimated total including later role minimums", charged + minimum)
    route = _review_forecast(state, budget, rows, estimate)
    if route:
        print("Remaining work |", route)
        print("Each estimate includes the remaining work once. Repairs include independent tests and "
              "fresh reviews. Joint review adds an opinion before correction. These alternatives do not stack.")
    total = charged + context
    print("Planning total with context", total, "| including charges so far", charged)
    _show_contingency(state, budget, rows, charged + minimum, total)
    if limit is None:
        print("No token cap configured. Estimates use the project defaults.")
    elif total > limit:
        print("With context the plan exceeds the run limit by", total - limit, "tokens.")
        if charged + minimum > limit:
            print("Even the base estimate exceeds the run limit by", charged + minimum - limit, "tokens.")
    else:
        print("With context the run limit leaves", limit - total, "tokens.")
    if available < len(rows):
        print("Missing model calls", len(rows) - available, "| increasing tokens cannot change the call limit.")
    elif available > len(rows) and limits["context_rounds"] > 1:
        extra = max(row.followup for row in rows)
        print("One extra full context turn could add about", extra, "tokens | planning total", total + extra)
    print("Base includes the goal, role instructions, schema and required frozen tests. "
          "Context fills the remaining source and patch windows.")
    if _next_request(state, estimate, 0) is not None:
        print("Both columns use the known estimate for the next request.")
    print("Actual usage may differ. Extra turns, risk escalation and repairs can cost more.")
    return total


def print_run_forecast(policy, goal, plan, *, recovery=None):
    item, = plan["items"]
    state = {"policy": policy, "goal": goal}
    if recovery is not None:
        from .project_recovery import carried
        state.update(carried(goal, policy, recovery, "0" * 40))
    elif policy.get("project_workflow", {}).get("coordinated_review") == "v1":
        # Quote the coordinated route even before the first reservation.
        # No ledger, model call, source read or credit is created here.
        settings = policy["limits"].get("tokens")
        if settings:
            state["task"] = dict(risk=goal["items"][0]["risk"])
            balances = {role: dict(remaining=cap) for role, cap in settings["limits"].items()}
            budget = dict(charged=0, remaining=settings["total"], limit=settings["total"],
                          by_role=balances, calibrated_overhead=settings["overhead"])
            _print_forecast(state, item["roles"], budget)
            return
    _print_forecast(state, item["roles"])


def policy_hold(state):
    """A policy failure has no automatic return to the interrupted role."""
    return (state.get("status") == "BLOCKED_POLICY" and not state.get("pending")
            and (state.get("diagnostic") or {}).get("code") != "TOKEN_BUDGET_EXHAUSTED")


@dataclass(frozen=True)
class _Replan:
    summary: str
    details: tuple[str, ...]
    fits: bool
    total: int
    tokens_only: bool = False


def replan_quote(state, budget):
    """Project the actual retirement path, independently of the failed request."""
    from .planning import replan_roles
    from .recovery import can_replan

    if not can_replan(state):
        return _Replan("Owner replan unavailable for this run.", (), False, budget["charged"])

    task = state.get("task") or {}
    # Only independently bound obligations survive the new attempt. A failed
    # lookup, proposed edits, pending chief route or diagnostic do not transfer.
    carried = {key: task[key] for key in ("frozen_tests", "supplement", "check_boundaries", "risk")
               if key in task}
    fresh = dict(state, task=carried or None, discovery=None, diagnostic=None)
    roles = replan_roles(state)
    settings = state["policy"]["limits"]["tokens"]
    rows = _forecast(fresh, roles, budget["calibrated_overhead"], settings["output_reserve"], None)
    base = sum(row.base for row in rows)
    measured = sum(observed_cost(row.role, row.base, budget["by_role"]) for row in rows)
    context = sum(row.context for row in rows)
    available = state["policy"]["limits"]["model_calls"] - state["model_calls"]
    total = context + budget["charged"]
    summary = f"Owner replan | fresh attempt | minimum calls {len(rows)} | available {available} | base {base}"
    details = ["  " + " -> ".join(roles),
               f"  Additional tokens | base {base} | observed role costs {measured} | with context {context}",
               f"  Total with prior charges | base {base + budget['charged']} | with context {total}"]
    warning = _shortfall(state, rows, budget)
    if warning:
        summary += " | " + warning
    elif available == len(rows):
        details.append("Replan leaves no spare calls for lookups or repairs.")
    short = base + budget.get("overrun", 0) - budget["remaining"]
    if short > 0:
        summary += f" | short at base by {short} tokens"
    elif not warning:
        summary += " | fits at base"
        if max(measured, context) > budget["remaining"]:
            summary += " | may exceed the token limit"
    return _Replan(summary, tuple(details), not warning and short <= 0, total,
                   tokens_only=not warning and short > 0 and base + budget["charged"] <= 10**12)


def policy_recovery(state, quote, *, detailed=False):
    """Do not present a rejected role as the next payable step."""
    from .reverification import recovery_binding

    yield "Current candidate", "Policy hold. Raising tokens cannot resume this attempt."
    yield "Recovery", quote.summary
    if detailed:
        for line in quote.details:
            yield "", line
    if quote.tokens_only:
        yield "Replan funding", "A higher run limit could fund a separate owner replan. The hold would remain."
    elif (not quote.fits and not state.get("owner_intent") and not recovery_binding(state)
          and not (state.get("technical_recovery") or {}).get("exhausted")):
        yield "Options", "No viable recovery within current limits. Inspect agentctl diff. Only agentctl cancel remains."
        task = state.get("task") or {}
        if task.get("frozen_tests") and not task.get("supplement") and not task.get("repair_proof"):
            yield "New run", "For a reproducible defect, preview agentctl recover ID --correct DEFECT --dry-run before cancelling."


def print_remaining_forecast(state, budget, estimate):
    if policy_hold(state):
        quote = replan_quote(state, budget)
        for label, message in policy_recovery(state, quote, detailed=True):
            print(f"{label} | {message}" if label else message)
        return quote.total
    held = (state.get("status") == "FAILED" and not state.get("pending")
            and state["policy"].get("project_workflow", {}).get("autonomous_repair") == "v1")
    if held:
        print("Current candidate | hypothetical continuation only. Raising the limit does not resume a failed run.")
    total = _print_forecast(state, remaining_roles(state), budget, estimate)
    if held:
        quote = replan_quote(state, budget)
        print(quote.summary)
        for detail in quote.details:
            print(detail)
        total = quote.total
    return total
