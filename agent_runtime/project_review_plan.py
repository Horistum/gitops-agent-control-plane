"""Plan the cost of collecting both opinions before spending on repeat reads.

This is a discretionary window inside the existing budget. It is an alternative
to a speculative repair scenario. Never add both estimates to the ledger.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace

from . import project_repairs
from .change_review import MAX_PATCH
from .io import canonical, digest
from .project_capacity import advice_size, observed_cost, repair_state
from .project_context import PLAN_SEED_BYTES, reserve_request
from .project_test_sources import SEED_BYTES
from .project_windows import supplied
from .token_budget import admission_estimate


@dataclass(frozen=True)
class RepairQuote:
    tokens: int
    calls: int
    headroom: int
    short_roles: tuple[str, ...]
    lookup_tokens: int


@dataclass(frozen=True)
class ReviewPlan:
    delivery: int
    coordinated: int
    calls: int
    headroom: int
    short_roles: tuple[str, ...]
    repair: RepairQuote | None = None
    mixed: RepairQuote | None = None
    lookup_tokens: int = 0
    evidence_retry: RepairQuote | None = None
    chief_retry: RepairQuote | None = None


def _quote(role, floor, balances, window):
    """Use a measured role or its prior reviewer proxy once available."""
    row = balances.get(role, {})
    if role == "architect_accept" and row.get("reserved", 0) <= row.get("not_dispatched", 0):
        row = balances.get("reviewer", {})
    if row.get("reserved", 0) > row.get("not_dispatched", 0):
        return observed_cost(role, floor, balances)
    return floor + (window + 2) // 3


def _working_windows(task, policy, source_bytes):
    """Price a first review with production files *and* independent tests.

    The planning checkpoint may retain several overlapping reads. Count a
    complete target only once, even if several roles saw it. Never assume
    a dependency, excerpt or the size of the whole repository is writable.
    """
    cap = policy["limits"]["context_bytes"]
    targets = set(task.get("working_set") or policy["allowed_paths"])
    sizes = {}
    largest = source_bytes
    for checkpoint in task.get("memory", {}).values():
        rows = checkpoint.get("sources", {})
        largest = max(largest, sum(row.get("observed_bytes", 0) for row in rows.values()))
        for path in targets.intersection(rows):
            row = rows[path]
            if (not row.get("excerpt") and not row.get("truncated") and row.get("sha256")
                    and row["sha256"] == row.get("observed_sha256")):
                sizes[path] = max(sizes.get(path, 0), row.get("observed_bytes", 0))
    window = min(cap, PLAN_SEED_BYTES, largest or PLAN_SEED_BYTES)
    production = sum(sizes.values())
    frozen = task.get("frozen_tests") or {}
    fixed = sum(len(e.get("content", "").encode()) for e in frozen.get("edits", []))
    # Until a suite exists, use a test reference window scaled to the
    # product. A frozen suite is already priced in each review's floor.
    suite = fixed if frozen else min(SEED_BYTES, production)
    review = min(cap, max(window, production + suite))
    return window, max(0, window - fixed) + MAX_PATCH, max(0, review - fixed) + MAX_PATCH


def plan(state, budget, roles, *, current=False, source_bytes=0):
    """Price a clean pass and separate production and proof correction paths.

    The ordinary path already includes final acceptance. The initial reviewer
    and tester can be repeated, at their observed price or at a working source
    window until charged. Explicit role floors and receipts always win.
    """
    from .project_repair_reads import direct_credit, eligible_scope

    task, policy = state.get("task") or {}, state["policy"]
    if (not roles or not budget or not project_repairs.coordinated(policy)
            or not project_repairs.autonomous(policy) or task.get("consultation")
            or task.get("revision_hunks")
            or task.get("critical") or task.get("candidate_critical_paths")
            or task.get("risk") not in {"low", "medium"}):
        return None
    limits = policy["limits"]
    balances = budget["by_role"]
    window, test_window, review_window = _working_windows(task, policy, source_bytes)
    frozen = task.get("frozen_tests") or {}
    estimates = {}
    normal = Counter()
    for i, (role, floor) in enumerate(roles):
        size = {"discovery": 0, "tester": test_window, "reviewer": review_window,
                "architect_accept": review_window}.get(role, window)
        cost = floor if current and not i else _quote(role, floor, balances, size)
        normal[role] += cost
        # A known dispatch is priced exactly once. A later fresh review
        # cannot rely on the same discount as a narrow follow-up.
        estimates[role] = observed_cost(role, cost, balances) if current and not i else cost
    delivery = normal.total()
    single = ReviewPlan(delivery, 0, len(roles), budget["remaining"] - delivery, ())
    occupied = max(1, len(frozen.get("edits", []))) + bool(task.get("supplement"))
    if task.get("coverage_review") or not {"reviewer", "architect_accept"} <= estimates.keys():
        return single
    reasoning = policy.get("reasoning", {})
    planned = (task.get("edit_regions") and project_repairs.separate(policy)
               and policy["project_workflow"].get("delivery_economy") == "v1"
               and reasoning.get("kind") == "codex" and reasoning.get("worker") is None)
    # A failed production check can authorize a correction before a tester
    # has written the first suite. It need not have a frozen supplement.
    active_repair = planned and roles[0][0] == "developer" and eligible_scope(policy, task)
    if not active_repair and len(policy["test_paths"]) <= occupied:
        return single

    def quote(costs, calls):
        short = tuple(sorted(role for role in limits.get("tokens", {}).get("limits", {})
                             if costs[role] > balances[role]["remaining"]))
        headroom = budget["remaining"] - costs.total()
        # A repeat spends the current role's balance as well as the run's.
        # Keep the displayed global shortfall independent of role caps.
        active = roles[0][0]
        spare = headroom
        if active in limits["tokens"]["limits"]:
            spare = min(spare, balances[active]["remaining"] - costs[active])
        return RepairQuote(costs.total(), calls, headroom, short, max(0, spare))

    def projected_cost(projected, role, size):
        settings = limits["tokens"]
        overhead = budget.get("calibrated_overhead", settings["overhead"])
        floor = admission_estimate(len(canonical(reserve_request(projected, role))), overhead,
                                   settings["output_reserve"])
        return _quote(role, floor, balances, size)

    initial = (not frozen and planned and not project_repairs.repaired(task)
               and roles[0][0] in {"test_design", "developer", "tester"})
    reviewing = frozen and "tester" not in estimates and roles[0][0] == "reviewer"
    if frozen and "tester" not in estimates:
        # A first test was written without seeing its own source. Its mean
        # cost alone can be lower than just reopening the suite and contract.
        proof = repair_state(state, task, production=False)
        if proof is None:
            return single
        estimates["tester"] = projected_cost(proof, "tester", test_window)
    if "tester" not in estimates:
        return single

    # Keep one batched dependency read for each implementation role still
    # ahead of this turn. These roles have no automatic read after a return.
    alternate = normal.copy()
    calls = len(roles)
    for role in ("test_design", "developer"):
        if role in estimates and roles[0][0] != role:
            alternate[role] += estimates[role]
            calls += 1
    alternate["reviewer"] += estimates["reviewer"]
    alternate["architect_accept"] += estimates["architect_accept"]
    calls += 3  # Supplemental tester and both fresh opinions.
    if len(policy["test_paths"]) > occupied and project_repairs.available(policy, task, "tester"):
        proof = alternate.copy()
        proof["tester"] += estimates["tester"]
        joint = quote(proof, calls)
        single = replace(single, coordinated=joint.tokens, calls=calls, headroom=joint.headroom,
                         short_roles=joint.short_roles, lookup_tokens=joint.lookup_tokens)

    # A test-only first opinion can become a production defect at acceptance.
    # Price that path as soon as the edit plan exists. A direct correction
    # skips the old candidate's acceptance, never the fresh one.
    if (initial or reviewing) and project_repairs.available(policy, task, "developer"):
        amended = repair_state(state, task, production=True)
        if amended is None:
            return single
        developer = projected_cost(amended, "developer", window + MAX_PATCH)
        alternate["developer"] += developer
        alternate["tester"] += (projected_cost(amended, "tester", test_window)
                                if frozen else estimates["tester"])
        direct = alternate.copy()
        direct["architect_accept"] -= estimates["architect_accept"]
        single = replace(single, repair=quote(direct, calls))
        if policy["project_workflow"].get("architect_consultation") != "v1":
            return single
        calls += 1
        single = replace(single, mixed=quote(alternate, calls))
    elif active_repair:
        # This source repair is already in delivery. Do not price it twice.
        alternate, calls, developer = normal.copy(), len(roles), estimates["developer"]
    else:
        return single

    # A direct evidence retry and a chief-guided return are alternatives.
    # Each adds just one developer response to the same charged correction.
    alternate["developer"] += developer
    if planned and direct_credit(task):
        single = replace(single, evidence_retry=quote(alternate, calls + 1))
    advice = advice_size(state, task, "developer") if planned else None
    if not advice:
        return single
    role, size = advice
    settings = limits["tokens"]
    overhead = budget.get("calibrated_overhead", settings["overhead"])
    cost = admission_estimate(size, overhead, settings["output_reserve"])
    alternate[role] += observed_cost(role, cost, balances)
    return replace(single, chief_retry=quote(alternate, calls + 2))


def _review_windows(state, payload, originals, sources):
    """Distinguish intentional review excerpts from incomplete scheduled reads.

    Only the controller has the pre-focus Git inputs. Never credit a partial
    response to an explicit request, a prior read or an omitted frozen test.
    """
    from .project_focus import _verified_repair, review_windows_hash
    from .project_probe_runner import preamble

    task = state["task"]
    retrieval = payload["retrieval"]
    review = retrieval["change_review"]
    if (not originals or not _verified_repair(task, review, originals)
            or not project_repairs.separate(state["policy"])
            or not project_repairs.coordinated(state["policy"])):
        return set()
    production = set(review.get("focused_files", ())).intersection(review.get("modified_originals", ()))
    if production and review.get("focused_ranges_hash") != review_windows_hash(production, sources):
        return set()
    frozen = retrieval.get("frozen_excerpts", {}).get("omitted_lines", {})
    delivered = set()
    for path in production | set(frozen):
        source = originals.get(path, {})
        text = source.get("content", "")
        parts = [(r["excerpt"]["start"], r["excerpt"]["end"], r) for q, r in sources.items()
                 if r.get("excerpt") and q.rsplit("#L", 1)[0] == path]
        parts.sort(key=lambda item: item[0])
        if (not text or not parts or source.get("excerpt") or digest(text.encode()) != source.get("sha256")
                or any(source.get(k) for k in ("truncated", "omitted", "missing", "binary"))):
            continue
        lines = text.splitlines(keepends=True)
        if any(row.get("sha256") != source["sha256"] or row["excerpt"].get("total_lines") != len(lines)
               or not 1 <= start <= end <= len(lines) or "".join(lines[start-1:end]) != row["content"]
               for start, end, row in parts):
            continue
        if path in frozen:
            adapter = preamble(state["policy"])
            if text.count(adapter) != 1 or "".join(r["content"] for _, _, r in parts) != text.replace(adapter, ""):
                continue
        delivered.add(path)
    return delivered


def _investigation(state, payload, previous, original_sources=None):
    """Explain why a role still needs the ordinary retrieval allowance."""
    from .context import search_excerpts
    from .project_context import _planning_targets

    task = state.get("task") or {}
    phase = payload["phase"]
    if phase not in {"architect", "test_design", "developer", "tester", "reviewer"}:
        return "ordinary"
    if task.get("supplement") or (phase != "reviewer" and project_repairs.repaired(task)):
        return "repair"
    if not previous and phase != "reviewer":
        return "initial"

    # Check what was actually scheduled. A missing optional seed cannot buy
    # another round. An explicit request for a secondary hit still must fit.
    sources = {q: row for q, row in payload["sources"].items() if row.get("content")
               and not any(row.get(k) for k in ("truncated", "missing", "omitted", "binary"))}
    required = list(task.get("context", []))
    if phase == "reviewer":
        review = payload["retrieval"].get("change_review", {})
        tests = (task.get("frozen_tests") or {}).get("edits", [])
        if (not tests or not review.get("changed") or review.get("truncated") is not False
                or review.get("head") != task.get("head") or review.get("base") != task.get("base")):
            return "review"
        windows = _review_windows(state, payload, original_sources, sources)
        required.extend(path for path in review["changed"] if path not in windows)
        required.extend(edit["path"] for edit in tests if edit["path"] not in windows)
    if previous:
        activity = task.get("context_activity") or []
        last = activity[-1] if activity else {}
        if last.get("kind") != "need_context" or last.get("rejected") or last.get("facts"):
            return "recovery"
        searches = task.get("search_results", {})
        hits = search_excerpts(searches)
        if len(searches) != last.get("searches", 0):
            return "search"
        if len(hits) != len(searches):
            # A complete zero-hit index response is an answer, not a lost
            # lookup. Only price a planner's optional reread this way after
            # a real file request. Preserve the negative search results and
            # require all anchors, direct reads and positive hits below.
            if (phase != "architect" or not last.get("files")
                    or state["policy"].get("context_mode") != "indexed"
                    or any(row["matches"] != [] or row.get("truncated") is not False
                           or type(row.get("total_files")) is not int or row["total_files"] != 0
                           for row in searches.values() if not row["matches"])):
                return "search"
        if not task.get("requested_files"):
            return "incomplete"
        required.extend(hits)
    elif task.get("context_rounds"):
        return "recovery"
    required.extend(task.get("requested_files", []))
    if any(not supplied(q, sources) for q in required):
        return "incomplete"
    if phase == "architect":
        targets = _planning_targets(state["policy"])
        if not targets or not all(supplied(q, sources) for q in targets):
            return "anchors"
    return None


def lookup_decision(state, budget, roles, payload, previous, *, original_sources=None):
    """Price a repeat separately from the evidence that must be delivered now."""
    reason = _investigation(state, payload, previous, original_sources)
    if reason:
        return None, reason
    size = sum(len(row.get("content", "").encode()) for row in payload["sources"].values())
    route = plan(state, budget, roles, current=True, source_bytes=size)
    if not route or not (route.coordinated or route.repair):
        return None, "ordinary"
    spare = state["policy"]["limits"]["model_calls"] - state["model_calls"]
    # Preserve a production fix and a proof-only cycle as alternative outcomes
    # of this review. Never add them together or decline the actual review.
    routes = ([route] if route.coordinated else []) + ([route.repair] if route.repair else [])
    # Preserve the most complete affordable return, falling back to a
    # cheaper path when the chief or the extra developer turn cannot fit.
    if route.evidence_retry or route.chief_retry:
        for extra in (route.chief_retry, route.evidence_retry, route.mixed):
            if extra and extra.calls <= spare and extra.headroom >= 0 and not extra.short_roles:
                routes.append(extra)
                break
    bound = min(0 if r.short_roles else min(spare - r.calls, r.lookup_tokens // roles[0][1]) for r in routes)
    return max(0, bound), "surplus"
