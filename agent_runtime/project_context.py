"""Context for one local project goal. No source or spend authority lives here."""
from __future__ import annotations

from control_plane_core import risk_rank

from .context import observed_lines
from .contracts import ROLE_SCHEMAS
from .git import EXCERPT, EXCERPT_LINES, safe_path
from .io import Closed, canonical
from .paths import SEGMENTS, edit_scope, may_write
from .planning import workflow_path
from .reasoning import provider_request
from .token_budget import BudgetExceeded

# Speculative reads are narrower than the normal window. An explicit request
# can still use the full owner-configured allowance on the next turn.
PLAN_SEED_FILES = 6
PLAN_SEED_BYTES = 48_000
TEST_ROLES = {"test_design", "tester"}

# Only controller-produced codes may appear in public context reports.
LOOKUP_LIMITS = {
    "rounds": "role round limit",
    "chief": "single return with chief guidance",
    "repair_read": "one correction with verified Git excerpts",
    "stalled": "no further retrieval progress",
    "synthesis": "requested evidence already supplied",
    "overlap": "repeated direct reads with only small search additions",
    "calls": "remaining calls needed for delivery",
    "capacity": "calls protected for recovery",
    "coordination": "preserving a joint review and verified correction",
    "measured": "observed delivery or recovery costs",
    "tokens": "remaining tokens needed for delivery",
    "role": "role token limit",
}


# Retained with the reservation for operators, never derived from model prose.
LOOKUP_REASONS = {
    "ordinary": "ordinary role allowance applies",
    "initial": "first opportunity to request dependencies",
    "repair": "active correction may need additional evidence",
    "recovery": "previous retrieval needs resolution",
    "search": "search incomplete or without matches",
    "incomplete": "requested or required content not fully supplied",
    "review": "full change and independent tests not confirmed",
    "anchors": "planning targets not fully supplied",
    "surplus": "estimated room beyond the protected review and correction",
    "calls": "call allowance only, no token ledger",
}


def is_project(state, *, allow_legacy=False):
    """Match the indexed single-goal profile used by agentctl init."""
    policy = state["policy"]
    return ((allow_legacy or "project_workflow" in policy)
            and policy.get("context_mode") == "indexed" and policy.get("path_syntax") == SEGMENTS
            and policy["publication"]["kind"] == "local" and policy["execution"]["kind"] == "podman"
            and policy["auto_merge_ceiling"] == "none" and len(state["goal"]["items"]) == 1
            and not state.get("external_budget"))


def requested_windows(requests, slots):
    """Split model lookups before packing. Never expand a long range beyond available slots."""
    paths = []
    spare = max(0, slots - len(requests))
    split = rejected = 0
    for query in requests:
        match = EXCERPT.fullmatch(query)
        if not match:
            paths.append(query)
            continue
        path = safe_path(match[1])
        start, end = int(match[2]), int(match[3])
        extra = (end - start) // EXCERPT_LINES
        if extra < 0 or extra > spare:
            rejected += 1
        elif extra == 0:
            paths.append(query)
        else:
            split += 1
            spare -= extra
            for line in range(start, end + 1, EXCERPT_LINES):
                last = min(line + EXCERPT_LINES - 1, end)
                paths.append(f"{path}#L{line}-L{last}")
    return list(dict.fromkeys(paths)), split, rejected


def _recent_reads(previous, exclude, *, priority=()):
    """Reopen recent evidence from this role and revision, never old text or omissions."""
    seen = set(exclude)
    remaining = 40_000
    for path in priority:
        seen.add(path)
        remaining -= previous["sources"][path]["observed_bytes"]
        yield path
    for entry in reversed(previous.get("entries", [])):
        for path in entry["source_paths"]:
            row = previous["sources"].get(path, {})
            size = row.get("observed_bytes", 0)
            if path in seen or not 0 < size <= remaining:
                continue
            seen.add(path)
            remaining -= size
            yield path


def _planning_targets(policy):
    scope = edit_scope(policy, tester=False)
    return [p for p in policy["allowed_paths"]
            if not any(c in p for c in "*?[") and "#L" not in p and may_write(p, **scope)]


def planning_reads(policy, task, objective, previous):
    """Use one ordering for selection and compaction of verified planner reads."""
    from .project_handoff import planning_dependencies

    seen = previous["sources"]
    targets = [p for p in _planning_targets(policy) if seen.get(p, {}).get("observed_sha256")]
    seeds = targets[:PLAN_SEED_FILES]
    priority = ()
    if policy.get("project_workflow", {}).get("delivery_economy") == "v1":
        priority = planning_dependencies(policy, task, objective, previous, seeds)
    return seeds, priority


def project_seeds(policy, task, phase, previous, retained, *, repo=None, objective="", policy_hash=None):
    """Use literal owner choices first. Never expand a broad write grant into a source dump."""
    maximum = policy["limits"]["context_bytes"]
    if phase == "developer":
        # Legacy adapters need originals after a lookup. The scoped protocol
        # substitutes nearby excerpts before resolving this list.
        return task.get("working_set", []), maximum
    if phase in TEST_ROLES and repo is not None:
        from .project_test_sources import SEED_BYTES, test_sources
        # A Codex turn is ephemeral. Each must see the actual test conventions
        # and public implementation together, even following a narrow search.
        # The controller already pins the complete first test module on each
        # supplement turn. Prefer this live fixture to speculative examples.
        supplemental = phase == "tester" and task.get("supplement")
        fixtures = [] if supplemental else test_sources(
            repo, policy, task, objective=objective, policy_hash=policy_hash)
        working = task.get("working_set", [])
        # Scoped designs receive excerpts of the working set. Read-only
        # dependencies and fixture references cannot broaden those regions.
        if phase == "test_design" and task.get("edit_regions"):
            working = []
        seeds = fixtures + working
        fresh = task.get("context", []) + task.get("requested_files", [])
        if phase == "test_design" and not previous and not fresh:
            return seeds, min(maximum, PLAN_SEED_BYTES + SEED_BYTES)
        return seeds + list(_recent_reads(previous, seeds + fresh)), maximum
    if (phase == "architect" and not previous and task.get("requested_files")
            and task.get("consultations") and policy.get("project_workflow", {}).get("delivery_economy") == "v1"):
        # A chief referral clears the planner checkpoint. Its explicit reads
        # take priority, but the new session still needs the original anchors.
        referral = task["consultations"][-1]
        if (referral["target"] == phase and referral["head"] == task["head"]
                and referral["turn"] == task["turn"]):
            from .project_repeats import explicit
            supplied = explicit(task)
            targets = [p for p in _planning_targets(policy) if p not in supplied]
            return targets[:PLAN_SEED_FILES], maximum
    if phase == "architect" and previous:
        # Keep observed edit targets together with dependencies. The caller
        # binds previous to this role and revision, and packs fresh paths first.
        fresh = task.get("context", []) + task.get("requested_files", [])
        seeds, priority = planning_reads(policy, task, objective, previous)
        return seeds + list(_recent_reads(previous, seeds + fresh, priority=priority)), maximum
    if (previous or task.get("context") or task.get("requested_files")
            or phase not in {"architect", "test_design", "chief_plan"}):
        return retained, maximum
    if phase == "architect":
        candidates = _planning_targets(policy)
    else:
        candidates = task.get("working_set", [])
    return candidates[:PLAN_SEED_FILES], min(maximum, PLAN_SEED_BYTES)


def read_sources(repo, head, paths, omitted, maximum, *, observed=None):
    """Pack each Git line once while retaining all successfully supplied evidence."""
    from .project_windows import read_windows
    sources, omitted = read_windows(repo, head, paths, omitted, maximum)
    if observed:
        # A displaced target is an omission in this input. Do not overwrite
        # the checkpoint used to validate an earlier observation of that blob.
        displaced = [k for k, row in sources.items() if row.get("omitted")
                     and observed.get(k, {}).get("observed_sha256")]
        for key in displaced:
            del sources[key]
        omitted = displaced + omitted
    return sources, omitted


def remember_requests(task, phase, payload):
    """Keep provenance of delivered files, never the requests for the next turn."""
    activity = task.get("context_activity", [])
    if phase != "developer" or not activity or activity[-1]["kind"] != "need_context":
        return
    last = activity[-1]
    count = last.get("direct_count")
    if count is None:
        return
    entry = task["memory"][phase]["entries"][-1]
    entry["requested_sources"] = [
        path for path in task["requested_files"][:count]
        if path in entry["source_paths"] and "content" in payload["sources"].get(path, {})
    ]


def compact_memory(previous, sources):
    """Send notes and provenance, not duplicate file metadata. Keep the durable checkpoint intact."""
    if not previous:
        return previous
    visible = {}
    for query, prior in previous["sources"].items():
        if "content" in sources.get(query, {}):
            continue
        if prior.get("excerpt") and prior.get("observed_sha256"):
            # A full Git read already supplies the exact lines. Retain the
            # original selector in the checkpoint, not as a missing source.
            full = sources.get(query.rsplit("#L", 1)[0], {})
            if ("content" in full and not full.get("excerpt") and prior.get("sha256")
                    and prior["sha256"] == full.get("sha256")):
                continue
        visible[query] = prior
    memory = {**previous, "sources": visible}
    if any("requested_sources" in row for row in previous.get("entries", [])):
        # Local ranking metadata would repeat paths already sent to the model.
        memory["entries"] = [{k: v for k, v in row.items() if k != "requested_sources"}
                             for row in previous["entries"]]
    return memory


def _known(query, row, seen):
    """A full read covers its excerpts. A partial read cannot cover the full file."""
    name = query.rsplit("#L", 1)[0] if "excerpt" in row else query
    if seen.get(name, {}).get("observed_sha256") == row["sha256"]:
        return True
    if "excerpt" not in row:
        return False
    part = row["excerpt"]
    return observed_lines(seen, name, row["sha256"], part["start"], part["end"])


def lookup_stalled(task, previous, sources, *, economy=False, repo=None):
    """Compare actual bytes across the role's window, not the wording/order of requests."""
    activity = task.get("context_activity", [])
    if not previous or not activity:
        return False
    latest = activity[-1]
    if latest["kind"] != "need_context" and not latest.get("rejected"):
        return False
    seen = previous["sources"]
    for query, row in sources.items():
        if row.get("content") and not _known(query, row, seen):
            # A role can alternate a whole file with complementary excerpts.
            # Require coverage of every real line of this exact Git blob.
            if (economy and "excerpt" not in row
                    and observed_lines(seen, query, row["sha256"], 1, len(row["content"].splitlines()))):
                continue
            if repo is not None:
                from .project_windows import blank_extension
                if blank_extension(repo, task["head"], query, row, seen):
                    continue
            return False
    # Give the first rejected window one chance to be corrected. Alternating
    # invalid selectors must not buy further rounds without new evidence.
    if latest.get("rejected"):
        return any(event.get("rejected") for event in activity[:-1])
    # Give a search one chance to select a secondary hit. The same unopened
    # paths must not keep granting turns when only the search wording changes.
    if (not any(event.get("searches") for event in activity[:-1])
            and any(match["path"] not in seen and match["path"] not in sources
                    and match.get("excerpt") not in seen and match.get("excerpt") not in sources
                    for result in task.get("search_results", {}).values() for match in result["matches"])):
        return False
    # Give a first miss one chance to select another path or a smaller excerpt.
    # A repeated read of supplied text can go directly to the decision turn.
    from .project_windows import supplied
    requested = task.get("requested_files", [])
    return len(activity) > 1 or bool(requested and all(supplied(q, sources) for q in requested))


def downstream_roles(state, phase):
    """Count the next normal path with the same reducer as the controller."""
    policy = state["policy"]
    task = state.get("task") or {}
    item, = state["goal"]["items"]
    if phase == "architect_accept" and task.get("coverage_review"):
        # A blind opinion never completes a gate. A mixed review must
        # also leave a slot for development before independent testing.
        from .project_coordination import production_required
        repair = ["developer"] if production_required(task["coverage_review"]["review"]) else []
        return [*repair, "tester", *downstream_roles(state, "tester")]
    # A consultation borrows chief_plan for one call. It does not replace
    # the original blocked role, or a later mandatory chief plan review.
    resume = (task.get("consultation") or {}).get("role") if phase == "chief_plan" else None
    if resume:
        phase = resume
    carried = state.get("carried_risks", {}).get(item["id"], "low")
    route = workflow_path(
        start="baseline" if phase == "discovery" else phase,
        risk=task.get("risk") or max((item["risk"], carried), key=risk_rank),
        adaptive=policy.get("adaptive_agent_graph", True), challenge=policy["challenge"],
        critical=task.get("critical", False), return_phase=task.get("risk_gate_return"))
    frozen = task.get("frozen_tests") or state.get("carried_tests", {}).get(item["id"])
    extra = task.get("supplement") or state.get("carried_checks", {}).get(item["id"], {}).get("supplement")
    remaining = route if resume else route[1:]
    return [role for role in remaining if role in ROLE_SCHEMAS and (role != "tester" or not frozen or extra)]


def reserve_request(state, role, *, consultation=False):
    """Use the same goal, instructions and role schema in planning and follow-up protection."""
    from .change_review import REVIEW_ROLES
    from .project_checks import add_contract
    from .project_consult import can_consult
    from .project_edits import scoped_provider
    from .prompts import project_profile
    payload = {"phase": role, "goal": state["goal"]}
    if is_project(state):
        task = state.get("task") or {}
        if not task and state.get("carried_tests"):
            key = state["goal"]["items"][0]["id"]
            task = dict(state.get("carried_checks", {}).get(key, {}),
                        frozen_tests=state["carried_tests"].get(key))
        if role in {"developer", "tester"} and task.get("coverage_review") and not task.get("supplement"):
            from .project_coordination import preview_extension
            task = preview_extension(state, task)
        retrieval = dict(project_profile(state["policy"]))
        if role in {"architect", "developer"} and scoped_provider(state["policy"]):
            retrieval["edit_protocol"] = "regions/v1"
        if consultation:
            issue = task["consultation"]
            retrieval["architect_consultation"] = dict(issue=issue, routes={"ready": issue["role"]})
        elif can_consult(state["policy"], task, role):
            retrieval["can_consult"] = True
        if role == "developer" and not consultation:
            from .project_repair_reads import can_offer
            if can_offer(state["policy"], task):
                retrieval["can_request_evidence"] = True
                retrieval["context_followups_remaining"] = 0
        if state["policy"]["project_workflow"].get("delivery_economy") == "v1" and not consultation:
            retrieval["delivery_economy"] = "v1"
        if retrieval:
            payload["retrieval"] = retrieval
        add_contract(dict(state, task=task), payload)
        frozen = task.get("frozen_tests") or {}
        if ((role in REVIEW_ROLES and frozen.get("checks"))
                or (role == "tester" and task.get("supplement"))):
            # Price the frozen suite as serialized for this role.
            payload["sources"] = {edit["path"]: {"content": edit["content"]}
                                  for edit in frozen.get("edits", []) if "content" in edit}
            if state["policy"]["project_workflow"].get("delivery_economy") == "v1":
                from .project_repeats import reserve_frozen
                reserve_frozen(state, task, payload)
    return provider_request(payload)


def reserve_tokens(ledger, state, phase):
    """Admission floor only. Future sources, responses, escalation and repairs can cost more."""
    return sum(ledger.estimate(reserve_request(state, role)) for role in downstream_roles(state, phase))


def protect_delivery(engine, payload, previous, *, original_sources=None):
    """Leave a minimum budget for the remaining route before every fresh dispatch."""
    state = engine.state
    retrieval = payload["retrieval"]
    key = "context_followups_remaining"
    phase = payload["phase"]
    workflow = engine.policy.get("project_workflow", {})
    economy = workflow.get("delivery_economy") == "v1"
    if economy:
        retrieval["delivery_economy"] = "v1"

    autonomous = economy and workflow.get("autonomous_repair") == "v1"
    coordinated = autonomous and workflow.get("coordinated_review") == "v1"
    pending = state.get("pending")
    replay = pending and pending["kind"] == "model"
    from .prompts import PROJECT_PROFILE
    if (coordinated and previous and retrieval.get("codex_profile") == PROJECT_PROFILE
            and (not replay or "memory_index" in pending["request"]["payload"]["retrieval"])):
        retrieval["memory_index"] = "v1"

    def limit_followups(count, reason="rounds"):
        previous_count = retrieval[key]
        retrieval[key] = min(previous_count, max(0, count))
        if autonomous and (retrieval[key] < previous_count or (not previous_count and "lookup_limit" not in retrieval)):
            retrieval["lookup_limit"] = reason
        if phase in TEST_ROLES:
            retrieval["final_test_turn"] = retrieval[key] == 0
        elif phase == "architect":
            retrieval["final_architect_turn"] = retrieval[key] == 0

    from .project_repair_reads import attach, can_offer
    direct_read = phase == "developer" and attach(engine, payload)
    if (phase == "developer" and not direct_read and not retrieval.get("final_correction")
            and can_offer(engine.policy, engine.task)
            and (not replay or pending["request"]["payload"]["retrieval"].get("can_request_evidence"))):
        retrieval["can_request_evidence"] = True
    if autonomous:
        limit_followups(retrieval[key])
    frame = engine.task or state.get("discovery") or {}
    if frame.get("coverage_review") and phase == "architect_accept":
        limit_followups(0)
    from .project_windows import developer_window, synthesis_ready
    bounded = economy and developer_window(engine.policy, frame, phase)
    if ((economy or phase == "architect" or phase in TEST_ROLES)
            and lookup_stalled(frame, previous, payload["sources"], economy=economy,
                               repo=engine.repo if bounded else None)):
        retrieval["stalled"] = True
        limit_followups(0, "stalled")
    elif bounded and previous and not payload.get("omitted_paths") and retrieval.get("editable_regions"):
        from .project_efficiency import converged
        if synthesis_ready(frame, previous, payload["sources"]):
            retrieval["synthesis_turn"] = True
            limit_followups(0, "synthesis")
        elif (coordinated and retrieval[key] and converged(frame, previous, payload["sources"])
              and (not replay or pending["request"]["payload"]["retrieval"].get("lookup_limit") == "overlap")):
            retrieval["synthesis_turn"] = True
            limit_followups(0, "overlap")
    retrieval["guidance"] = (
        "Use supplied content first. Inventory, omissions and prior hashes are not file contents. "
        "Batch essential lookups in one request. Do not repeat unchanged requests or ask for test execution. "
        "If no follow-up remains, decide from available evidence or report a concrete blocker."
    )
    limits = engine.policy["limits"]
    optional = {}
    repair_evidence = False
    if (economy and workflow.get("evidence_review") == "v1" and not previous
            and phase in {"reviewer", "architect_accept"} and original_sources):
        from .project_navigation import named_dependency
        # A read-only API explicitly named by the owner can otherwise cost
        # another complete review turn. Resolve its import on the original
        # Git inputs before focusing, then price the result like any lookup.
        if len(payload["sources"]) < limits["context_files"]:
            optional = named_dependency(engine, payload, import_sources=original_sources)
    if (phase == "tester" and not previous and original_sources and workflow.get("autonomous_repair") == "v1"):
        from .project_navigation import named_dependency
        optional = named_dependency(engine, payload, import_sources=original_sources)
    elif ((phase == "developer" and not direct_read) or (phase == "test_design" and not previous)
            or (economy and phase in {"architect", "tester"} and not previous)):
        from .project_handoff import developer_evidence, shared_sources
        limit_followups(retrieval[key])  # Include the final-turn flag when sizing optional data.
        optional = shared_sources(engine, payload)
        if coordinated and phase == "developer" and not frame.get("context_rounds"):
            enriched = developer_evidence(engine, payload, optional)
            repair_evidence = enriched != optional
            optional = enriched
        if autonomous and phase == "developer" and not previous and frame.get("repairs") and not optional:
            from .project_repair_sources import repair_sources
            optional = repair_sources(engine, payload)
            repair_evidence = bool(optional)
    if ("validation_paths" in retrieval
            and len(canonical(payload)) > limits["context_bytes"] + 200_000):
        retrieval.pop("validation_paths")
    if optional and len(canonical({**payload, "sources": {**payload["sources"], **optional}})) > (
            limits["context_bytes"] + 200_000):
        optional = {}
    from .project_requested import recover_reads
    if replay:
        # Rebuild from Git. Freeze only the prior capacity decisions because the
        # ledger now includes this reservation. Store still checks exact identity.
        original = pending["request"]["payload"]
        if "validation_paths" not in original["retrieval"]:
            retrieval.pop("validation_paths", None)
        saved = original["retrieval"][key]
        if type(saved) is not int or not 0 <= saved <= retrieval[key]:
            raise Closed("Invalid follow-up limit in the pending model request")
        accepted = {q: row for q, row in optional.items() if q in original["sources"]}
        if not economy:
            payload["sources"].update(accepted)
        reason = original["retrieval"].get("lookup_limit", "rounds")
        if not isinstance(reason, str) or reason not in LOOKUP_LIMITS:
            raise Closed("Invalid pending context limit reason.")
        limit_followups(saved, reason)
        if autonomous and "lookup_limit" in original["retrieval"]:
            retrieval["lookup_limit"] = reason
        if "lookup_reason" in original["retrieval"]:
            why = original["retrieval"]["lookup_reason"]
            if not (coordinated and saved and isinstance(why, str) and why in LOOKUP_REASONS):
                raise Closed("Invalid pending lookup allowance.")
            retrieval["lookup_reason"] = why
        if "delivery_compaction" in original["retrieval"]:
            from .project_compaction import restore
            restore(engine, payload, previous, original_sources, original["retrieval"]["delivery_compaction"])
        if economy:
            payload["sources"].update(accepted)
        if coordinated:
            recover_reads(engine, payload, lambda q, _: "content" in original["sources"].get(q, {}))
        if "symbol_locations" in original["retrieval"]:
            from .project_map import navigation
            payload["retrieval"]["symbol_locations"] = navigation(engine, payload)
        return
    later = downstream_roles(state, phase)
    reserved = len(later)
    spare = limits["model_calls"] - state["model_calls"] - 1 - reserved
    if spare < 0:
        raise Closed(f"Insufficient model calls for {phase} and the remaining route. "
                     f"Need {1 + reserved}, remaining {limits['model_calls'] - state['model_calls']}.",
                     code="MODEL_BUDGET_EXHAUSTED")
    limit_followups(spare, "calls")
    # A final planning turn must see complete edit targets. Decide the
    # allowance first on planner follow-ups, both here and during replay.
    ledger = engine.store.token_budget
    if economy:
        from .project_capacity import capacity
        if ledger is None:
            room = capacity(state, None, [(role, 0) for role in [phase, *later]])
            if room:
                limit_followups(room.optional_calls, "capacity")
    deferred = economy and phase == "architect" and bool(previous) and ledger is not None
    if economy and not deferred:
        # Price the reduced envelope first. A cheaper deterministic view may
        # preserve a needed lookup. Add speculative imports only afterwards.
        from .project_compaction import compact
        candidate = compact(engine, payload, previous, original_sources)
        if candidate and len(canonical(provider_request(candidate))) < len(canonical(provider_request(payload))):
            payload.update(candidate)
            retrieval = payload["retrieval"]
            slots = max(0, limits["context_files"] - len(payload["sources"]))
            optional = dict(list(optional.items())[:slots])
    if ledger is None:
        payload["sources"].update(optional)
        if coordinated:
            if retrieval[key]:
                retrieval["lookup_reason"] = "calls"
            recover_reads(engine, payload, lambda q, view: True)
        return
    report = ledger.report()
    remaining = report["remaining"]
    current = ledger.estimate(provider_request({**payload, "effect_id": "0" * 64}))
    floors = [(role, ledger.estimate(reserve_request(state, role))) for role in later]
    reserve = sum(cost for role, cost in floors)
    cap = report["by_role"][phase] if phase in limits["tokens"]["limits"] else None
    available = remaining - reserve
    if cap is not None:
        available = min(available, cap["remaining"])
    # Discretionary context yields to an estimated correction and its
    # independent checks. Only the actual route below can hold delivery.
    discretionary = available
    if economy:
        room = capacity(state, report, [(phase, current), *floors])
        if room:
            limit_followups(room.optional_calls, "capacity")
            discretionary = min(discretionary, current + room.optional_tokens)
    # Prioritize the disputed field in this dispatch over a hypothetical
    # future cycle. Always respect actual caps and measured delivery costs.
    allowance = discretionary
    if repair_evidence and room:
        allowance = min(available, remaining - reserve - room.delivery_margin)
    # Never displace a required role or use up the last affordable lookup.
    turns = 2 if not repair_evidence and retrieval[key] and 2 * current <= discretionary else 1
    for query, source in optional.items():
        candidate = {**payload, "effect_id": "0" * 64, "sources": {**payload["sources"], query: source}}
        cost = ledger.estimate(provider_request(candidate))
        if turns * cost > allowance:
            if coordinated:
                # A large optional dependency may precede an affordable
                # declaration. Price the latter against the same ceiling.
                continue
            break
        payload["sources"][query] = source
        current = cost
    if coordinated and retrieval[key]:
        # Include the dependency actually accepted in the price of this turn.
        # A first review can otherwise spend its only affordable repair on
        # rereading a complete candidate before making any decision.
        from .project_review_plan import lookup_decision
        bound, why = lookup_decision(state, report, [(phase, current), *floors], payload, previous,
                                     original_sources=original_sources)
        if bound is not None:
            limit_followups(bound, "coordination")
    reason = "role" if cap and available == cap["remaining"] else "tokens"
    limit_followups(discretionary // current - 1, "measured" if discretionary < available else reason)
    if coordinated and retrieval[key]:
        retrieval["lookup_reason"] = why
    elif not retrieval[key]:
        turns = 1
    adaptive = workflow.get("quality_control") == "v2"
    if adaptive or retrieval.get("final_test_turn") or retrieval.get("final_architect_turn"):
        # The final schema is narrower. Apply both guards to the actual request.
        current = ledger.estimate(provider_request({**payload, "effect_id": "0" * 64}))
    if adaptive and (deferred or (not economy and current > available)):
        # Reprice the final envelope under the original floors and caps.
        from .project_compaction import compact
        candidate = compact(engine, payload, previous, original_sources)
        if candidate:
            reduced = ledger.estimate(provider_request({**candidate, "effect_id": "0" * 64}))
            if reduced < current:
                payload.update(candidate)
                current = reduced
    if current > available and "validation_paths" in payload["retrieval"]:
        payload["retrieval"].pop("validation_paths")
        current = ledger.estimate(provider_request({**payload, "effect_id": "0" * 64}))
    if coordinated and current < allowance:
        # Only the final compacted view can tell us how much room is left.
        def admit_read(query, view):
            nonlocal current
            quote = ledger.estimate(provider_request({**view, "effect_id": "0" * 64}))
            if turns * quote > allowance:
                return False
            current = quote
            return True

        recover_reads(engine, payload, admit_read)
    # Navigation hints are optional. Price them after compaction so they
    # never evict a requested line or the last affordable follow-up.
    if coordinated and current < allowance and payload["retrieval"][key]:
        from .project_map import navigation
        hints = navigation(engine, payload)
        if hints:
            payload["retrieval"]["symbol_locations"] = hints
            quote = ledger.estimate(provider_request({**payload, "effect_id": "0" * 64}))
            if turns * quote > allowance or len(canonical(payload)) > limits["context_bytes"] + 200_000:
                payload["retrieval"].pop("symbol_locations")
            else:
                current = quote
    if cap is not None and current > cap["remaining"]:
        # The ledger reports the immutable role cap before the run cap.
        return
    for role, cost in floors:
        if role in limits["tokens"]["limits"] and cost > report["by_role"][role]["remaining"]:
            balance = report["by_role"][role]["remaining"]
            raise BudgetExceeded(
                f"Cannot start {phase}. Later role {role} needs about {cost} tokens, "
                f"its role balance is {balance}.",
                code="TOKEN_BUDGET_EXHAUSTED",
                details=dict(scope="role", role=role, estimated=cost, remaining=balance,
                             deferred_by=phase))
    needed = current + reserve
    if needed > remaining:
        raise BudgetExceeded(
            f"Cannot start {phase}. Estimated {current} for this request plus {reserve} "
            f"for {reserved} later roles, total {needed}, remaining {remaining}.",
            code="TOKEN_BUDGET_EXHAUSTED",
            details=dict(scope="run", role=phase, estimated=needed, remaining=remaining,
                         delivery_reserve=reserve))
