"""Bounded chief architect decisions on specific blocked project roles.

This is a detour, never a successful planning gate or acceptance observation.
The same model transport, identity, ledger and recovery rules apply.
"""
from __future__ import annotations

from control_plane_core import fingerprint
from control_plane_core.schema import validate_instance

from . import project_checks, project_repairs
from .authorization import risk_exceeded
from .change_review import REVIEW_ROLES
from .context import role_view
from .contracts import normalize_role_output, response_schema
from .git import EXCERPT, EXCERPT_LINES, safe_path
from .io import Closed
from .project_context import downstream_roles, reserve_request
from .project_edits import region_sources
from .project_windows import read_windows
from .prompts import project_profile
from .reasoning import provider_request
from .token_budget import BudgetExceeded
from .workflow import transition


CONSULT_BYTES = 9000
ROLES = {"architect", "test_design", "developer", "tester", "reviewer", "challenge_review", "architect_accept"}


def enabled(policy):
    return policy.get("project_workflow", {}).get("architect_consultation") == "v1"


def can_consult(policy, task, phase):
    earlier = [row for row in task.get("consultations", []) if row["role"] == phase]
    if earlier:
        # A second referral requires progress and a distinct cause. The
        # latter can be checked only after seeing the actual blocker.
        if (not project_repairs.autonomous(policy)
                or len(earlier) >= 2 or not earlier[0].get("causes")
                or not task.get("head") or earlier[0].get("head") == task["head"]):
            return False
    return (enabled(policy) and phase in ROLES and not task.get("revision_hunks")
            and (project_repairs.available(policy, task, "developer")
                 or ((phase == "tester" or phase in REVIEW_ROLES)
                     and project_repairs.available(policy, task, "tester"))))


def causes(task, output):
    """Conservative recurrence signals, never grounds to dismiss a finding.

    An exact isolated trial identifies the same guard after a test-only
    change. For free text require matching kind and normalized wording.
    A shared criterion, unrelated repair or generic verdict is insufficient.
    """
    guards = {f"G{i}": row for i, row in enumerate(task.get("guard_checks", []), 1)}
    keys = set()
    for row in output.get("guard_assessments", []):
        guard = guards.get(row["id"])
        if (row["status"] == "gap" and guard and guard.get("mutated_sha256")
                and guard.get("original_sha256") and guard["status"] != "detected"):
            keys.add(fingerprint(["guard", guard["path"], guard["original_sha256"], guard["mutated_sha256"]]))
    for finding in output.get("findings", []):
        if finding["severity"] in {"medium", "high", "critical"} and finding["description"].strip():
            keys.add(fingerprint(["finding", finding["kind"], " ".join(finding["description"].split())]))
    if not keys:
        for row in output.get("acceptance_evidence", []):
            if row["status"] == "gap" and row.get("evidence", "").strip():
                keys.add(fingerprint(["gap", row["criterion_id"], " ".join(row["evidence"].split())]))
    return sorted(keys)


def _identity(task):
    keys = ("id", "attempt", "head", "base", "spec_hash", "repairs")
    if "test_repairs" in task:
        keys += ("test_repairs",)
    if "baseline_repairs" in task:
        keys += ("baseline_repairs",)
    return fingerprint([task[key] for key in keys])


def request(engine, role, reason, *, kind="blocked", review=None):
    """Never broker a pending effect, hard policy failure or repeated consultation."""
    task, state, policy = engine.task, engine.state, engine.policy
    if not task or task["phase"] != role or not can_consult(policy, task, role):
        return False
    if (state.get("pending") or task.get("merge_sha") or task.get("consultation")
            or task.get("context_retrieval") or risk_exceeded(state)):
        return False
    # A referral is not another lookup. It never renews the repair allowance.
    issue = dict(role=role, kind=kind, reason=reason[:1200], binding=_identity(task))
    row = review if review is not None else task.get("role_results", {}).get(role, {})
    if kind == "stalled":
        entries = task.get("memory", {}).get(role, {}).get("entries", [])
        if entries:
            issue["last_question"] = entries[-1]["summary"][:600]
    else:
        # A guard assessment can add an evidence gap after the raw provider
        # receipt was recorded. Route the effective findings, not a stale copy.
        findings = [f for f in row.get("findings", []) if f["severity"] in {"medium", "high", "critical"}]
        # Bound the text, never the kinds that constrain the routes.
        issue["kinds"] = sorted({f["kind"] for f in findings})
        if policy["project_workflow"].get("quality_control") == "v2":
            first = {}
            rest = []
            for finding in findings:
                if finding["kind"] in first:
                    rest.append(finding)
                else:
                    first[finding["kind"]] = finding
            if policy["project_workflow"].get("delivery_economy") == "v1":
                # Repeated gap wording must not displace a second distinct defect.
                known = {" ".join(f["description"].casefold().split()) for f in first.values()}
                distinct = []
                for finding in sorted(rest, key=lambda f: f["kind"] not in {"correctness", "security"}):
                    key = " ".join(finding["description"].casefold().split())
                    if key not in known:
                        distinct.append(finding)
                        known.add(key)
                rest = distinct
            findings = [*first.values(), *rest]
            if not findings:
                details = [r["evidence"][:300] for r in row.get("acceptance_evidence", [])
                           if r["status"] == "gap" and r.get("evidence")]
                if details:
                    issue["gap_details"] = details[:3]
        issue["findings"] = [dict(kind=f["kind"], severity=f["severity"], description=f["description"][:400])
                             for f in findings[:6]]
        if project_repairs.separate(policy) and len(findings) > len(issue["findings"]):
            # Keep the chief's sample bounded. Share the tester's fixed handoff
            # space across *all* distinct examples, including late guard gaps.
            issue["more_findings"] = len(findings) - len(issue["findings"])
            issue["supplement_reason"] = project_checks.repair_reason(findings, reason, policy=policy)
        issue["gaps"] = sorted({r["criterion_id"] for r in row.get("acceptance_evidence", [])
                                if r["status"] == "gap"})
        if project_repairs.separate(policy) and row.get("verdict") == "replan":
            issue["requires_replan"] = True
    if project_repairs.autonomous(policy):
        keys = causes(task, row) if kind != "stalled" else []
        issue["causes"] = keys or [fingerprint([kind, " ".join(reason.split())])]
        for old in task.get("consultations", []):
            if old["role"] == role and not set(issue["causes"]).isdisjoint(old["causes"]):
                return False
    if project_repairs.separate(policy):
        # A testing-only finding cannot be "fixed" by spending an unused
        # production allowance, or vice versa. Do not spend a chief call either.
        projected = dict(state, task=dict(task, consultation=issue))
        if not route_options(projected):
            return False
    task.update(consultation=issue, phase="chief_plan")
    return True


def quality_referral(engine, role, output, blocking):
    """Escalate systemic or repeated defects and evidence gaps before repair.

    This referral is optional. The ordinary evidence-preserving repair remains
    available if paying for advice would displace a required role. An explicit
    blocked verdict still uses the mandatory, fail-closed request path.
    """
    task = engine.task
    if (engine.policy.get("project_workflow", {}).get("quality_control") != "v2"
            or role not in REVIEW_ROLES or not task.get("frozen_tests")
            or any(f["severity"] in {"high", "critical"} for f in blocking)
            or not project_checks.can_extend(engine.policy, task)):
        return False
    kinds = {f["kind"] for f in blocking}
    gaps = any(r["status"] == "gap" for r in output["acceptance_evidence"])
    if not gaps and kinds <= {"architecture", "scope"}:
        # Structural refactors use the normal replan and regression suite.
        return False
    repeated = project_repairs.repaired(task)
    if project_repairs.autonomous(engine.policy):
        prior = {key for row in task.get("feedback", []) + task.get("consultations", [])
                 for key in row.get("causes", [])}
        repeated = not prior.isdisjoint(causes(task, output))
    if repeated and (kinds or gaps):
        kind = "repeat_finding"
    elif project_checks.systemic_finding(engine.policy, task, output, blocking):
        kind = "systemic_finding"
    elif gaps and kinds <= {"evidence"} and output["verdict"] == "ready":
        kind = "coverage_gap"
    else:
        return False
    review = output if project_repairs.separate(engine.policy) else None
    if not request(engine, role, output["summary"], kind=kind, review=review):
        return False
    issue = task["consultation"]
    # A mandatory replan cannot be downgraded to a cheaper source edit.
    if output["verdict"] == "replan":
        issue["requires_replan"] = True
    try:
        _admit(engine, _payload(engine), optional=True)
    except Closed as exc:
        if exc.code not in {"MODEL_BUDGET_EXHAUSTED", "TOKEN_BUDGET_EXHAUSTED"}:
            raise
        task.pop("consultation")
        task["phase"] = role
        task.setdefault("consultation_skips", []).append(
            dict(role=role, kind=kind, head=task["head"], code=exc.code))
        return False
    return True


def _return_state(state, action):
    """Quote a source repair with its required supplemental tests, without touching live state."""
    task = state["task"]
    if action not in {"fix", "replan", "test"} or not task.get("frozen_tests"):
        return state
    current = task.get("supplement")
    if current and current.get("unfixed_head"):
        return state
    if not current and not project_checks.can_extend(state["policy"], task):
        return None
    # A reviewer may be blocked on a defect even though all initial checks passed.
    # No consultation can waive reproducing that defect on the actual old head.
    amended = dict(task, memory=dict(task.get("memory", {})), role_results=dict(task["role_results"]))
    issue = task["consultation"]
    rows = state["goal"]["items"][0]["acceptance"]
    criteria = [r["id"] for r in rows if r["kind"] in {"behavior", "compatibility"}
                and r["id"] in issue.get("gaps", [])] or [r["id"] for r in rows if r["kind"] == "behavior"]
    if current:
        amended["supplement"] = dict(current, criteria=current["criteria"] or criteria)
    else:
        summary = "\n".join([*issue.get("gap_details", []), issue["reason"]])
        reason = issue.get("supplement_reason") or project_checks.repair_reason(
            issue.get("findings", []), summary, policy=state["policy"])
        project_checks.request_extension(state["policy"], amended, reason, criteria)
    if action != "test":
        amended["supplement"]["unfixed_head"] = task["head"]
    return dict(state, task=amended)


def route_options(state):
    """Structural alternatives for admission and forecasts. Never consult a provider."""
    task = state["task"]
    issue = task["consultation"]
    role = issue["role"]
    options = {"ready": role}
    if role != "architect" and not task.get("supplement"):
        options["replan"] = "architect"
    if role == "tester" or role in REVIEW_ROLES:
        options["fix"] = "developer"
    if role in REVIEW_ROLES:
        kinds = set(issue.get("kinds", []))
        if kinds or issue.get("gaps"):
            # Guidance alone cannot clear an outstanding finding. A distinct
            # coverage-only path avoids changing sound production code.
            options.pop("ready")
            if kinds <= {"testing", "evidence"}:
                options = {"test": "tester"}
            elif kinds & {"architecture", "scope"}:
                options.pop("fix")
    if issue.get("requires_replan"):
        options = {"replan": "architect"}
    policy = state.get("policy", {})
    if project_repairs.separate(policy):
        return {action: target for action, target in options.items()
                if project_repairs.available(policy, task, target)}
    return options


def recovery_routes(state):
    """Include the new evidence obligations that each possible return would incur."""
    for action, target in route_options(state).items():
        amended = _return_state(state, action)
        if amended:
            if action != "ready" and "risk_gate_return" in amended["task"]:
                # The repair transition invalidates the old risk-gate shortcut.
                task = dict(amended["task"])
                task.pop("risk_gate_return")
                amended = dict(amended, task=task)
            yield action, target, amended, [target, *downstream_roles(amended, target)]


def _routes(engine):
    available = engine.policy["limits"]["model_calls"] - engine.state["model_calls"]
    if engine.state.get("pending"):
        available += 1  # Already reserved this exact consultation.
    routes = {}
    supportable = False
    for action, target, _, steps in recovery_routes(engine.state):
        supportable = True
        if available >= 1 + len(steps):
            routes[action] = target
    if not supportable:
        raise Closed("Independent coverage gap remains. Frozen tests cannot be replaced.")
    return routes


def _payload(engine):
    task, policy = engine.task, engine.policy
    issue = task["consultation"]
    if task["phase"] != "chief_plan" or issue["binding"] != _identity(task) or not enabled(policy):
        raise Closed("Chief consultation no longer matches the blocked attempt.")
    limits = policy["limits"]
    pending = engine.state.get("pending")
    # Call counts can change on reservation. Rebuild everything else from the
    # current revision and compare the entire request in Store.effect.
    routes = _routes(engine)
    if pending:
        offered = pending["request"]["payload"]["retrieval"]["architect_consultation"]["routes"]
        if not offered.items() <= routes.items():
            raise Closed("Pending consultation no longer has the same recovery authority.")
        routes = offered
    if not routes:
        raise Closed("Insufficient calls for consultation and recovery.", code="MODEL_BUDGET_EXHAUSTED")
    plan = task.get("current_regions") or task.get("edit_regions") or {}
    seen = task.get("memory", {}).get(issue["role"], {}).get("sources", {})
    paths = region_sources(plan.get("spans", [])) or sorted(seen)
    paths = paths[:min(6, limits["context_files"])]
    sources, omitted = read_windows(engine.repo, task["head"], paths, [], min(CONSULT_BYTES, limits["context_bytes"]))
    visible = {key: value for key, value in issue.items() if key not in {"supplement_reason", "causes"}}
    retrieval = {**project_profile(policy), "context_followups_remaining": 0,
                 "architect_consultation": dict(routes=routes, issue=visible, seen=sorted(seen)[:24])}
    if task.get("supplement"):
        retrieval["frozen_test"] = policy["test_paths"][0]
        retrieval["supplement_path"] = project_checks.test_path(policy, task)
        retrieval["review_gap"] = task["supplement"]["reason"]
    if policy.get("project_workflow", {}).get("quality_control") == "v2":
        from .project_handoff import quality_facts
        retrieval["quality_handoff"] = quality_facts(task)
        if policy["project_workflow"].get("delivery_economy") == "v1" and issue.get("findings"):
            retrieval["repair_scope"] = project_checks.FAMILY_GUIDANCE
        if project_repairs.separate(policy) and (issue.get("gaps") or issue.get("findings")):
            retrieval["repair_scope"] = (project_checks.FAMILY_GUIDANCE +
                " Group the open findings into one correction. For each disputed guard, "
                "identify a passing control and one change that isolates it. Exclude unrelated "
                "reasons for rejection. Keep frozen tests and call out any unresolved gaps.")
    return dict(phase="chief_plan", goal=engine.goal, task=role_view(task, "chief_plan"),
                sources=sources, retrieval=retrieval, omitted_paths=omitted,
                authority={k: policy[k] for k in ("allowed_paths", "protected_paths", "test_paths", "path_syntax")})


def _costs(ledger, state, steps, estimate, *, balances=None):
    required = {"chief_plan": estimate}
    for step in steps:
        minimum = ledger.estimate(reserve_request(state, step))
        if balances is not None:
            from .project_capacity import recovery_estimate
            minimum = recovery_estimate(minimum, balances.get(step, {}))
        required[step] = required.get(step, 0) + minimum
    return required


def _measured_advice(state):
    return (project_repairs.autonomous(state["policy"])
            and state["task"]["consultation"]["kind"] not in {"blocked", "stalled"})


def replacement_reserve(ledger, state, estimate, *, strict):
    """A lost chief request still costs one more call in addition to its return route."""
    available = state["policy"]["limits"]["model_calls"] - state["model_calls"]
    caps = state["policy"]["limits"]["tokens"]["limits"]
    balances = ledger.report()["by_role"]
    options = []
    for _, _, returning, steps in recovery_routes(state):
        charges = _costs(ledger, returning, steps, estimate,
                         balances=balances if _measured_advice(state) else None)
        fits = 1 + len(steps) <= available and all(
            charges.get(role, 0) <= balances[role]["remaining"] for role in caps)
        options.append((not fits, sum(charges.values()) - estimate))
    if strict and (not options or min(options)[0]):
        raise Closed("No chief return route fits the remaining calls and fixed role allowances.")
    return min(options)[1] if options else 0


def _admit(engine, payload, *, optional=False):
    """Protect the least expensive allowed return route. Each real step rechecks admission."""
    ledger = engine.store.token_budget
    if ledger is None or engine.state.get("pending"):
        return
    state = engine.state
    estimate = ledger.estimate(provider_request(dict(payload, effect_id="0" * 64)))
    report = ledger.report()
    remaining = report["remaining"]
    routes = payload["retrieval"]["architect_consultation"]["routes"]
    reserves = {}
    for action, _, returning, steps in recovery_routes(state):
        if action not in routes:
            continue
        required = _costs(ledger, returning, steps, estimate)
        for key in engine.policy["limits"]["tokens"]["limits"]:
            balance = report["by_role"][key]["remaining"]
            if required.get(key, 0) > balance:
                del routes[action]
                if not routes:
                    raise BudgetExceeded("Consultation would exhaust a required role allowance.",
                        code="TOKEN_BUDGET_EXHAUSTED",
                        details=dict(scope="role", role=key, deferred_by="chief_plan", estimated=required[key], remaining=balance))
                break
        else:
            reserves[action] = sum(required.values()) - estimate
    for action, reserve in reserves.items():
        if estimate + reserve > remaining:
            del routes[action]
    if not routes:
        reserve = min(reserves.values())
        raise BudgetExceeded("Chief consultation would consume the remaining delivery budget.",
                             code="TOKEN_BUDGET_EXHAUSTED",
                             details=dict(scope="run", role="chief_plan", estimated=estimate + reserve,
                                          remaining=remaining, delivery_reserve=reserve))
    bounded = _measured_advice(state)
    if (optional or bounded) and engine.policy["project_workflow"].get("delivery_economy") == "v1":
        # For new discretionary referrals, apply the same measured floors
        # when constructing the actual offer. Explicit blockers and pending
        # requests still use the original recovery contract.
        balances = report["by_role"]
        supported = {}
        for action, _, returning, steps in recovery_routes(state):
            if action not in routes:
                continue
            required = _costs(ledger, returning, steps, estimate, balances=balances)
            if sum(required.values()) <= remaining and all(
                    required.get(key, 0) <= balances[key]["remaining"]
                    for key in engine.policy["limits"]["tokens"]["limits"]):
                supported[action] = routes[action]
        if supported:
            if bounded:
                routes.clear()
                routes.update(supported)
            return
        raise BudgetExceeded("No advisory return route fits the observed costs.",
                             code="TOKEN_BUDGET_EXHAUSTED")


def _reads(engine, requests):
    if not requests:
        return []
    tree = engine.repo.tree(engine.task["head"])
    for query in requests:
        part = EXCERPT.fullmatch(query)
        if part and not 0 <= int(part[3]) - int(part[2]) < EXCERPT_LINES:
            raise Closed("Invalid chief consultation excerpt.")
        if safe_path(part[1] if part else query) not in tree:
            raise Closed("Consultation requested a path absent from the candidate.")
    return list(dict.fromkeys(requests))


def decide(engine):
    from .roles import repair
    task = engine.task
    issue = task["consultation"]
    role = issue["role"]
    payload = _payload(engine)
    _admit(engine, payload)
    result = engine.dispatch_model(payload)
    task["turn"] += 1
    if result.get("protocol_error"):
        raise Closed("Invalid chief consultation response.", code="PROVIDER_PROTOCOL_ERROR")
    answer = normalize_role_output(result["result"])
    validate_instance(answer, response_schema(payload))
    action = answer["verdict"]
    target = payload["retrieval"]["architect_consultation"]["routes"].get(action)
    returning = _return_state(engine.state, action)
    if not returning:
        raise Closed("Cannot expand the frozen suite for this consultation.")
    task.setdefault("consultations", []).append(dict(issue, decision=action, target=target,
        summary=answer["summary"], head=task["head"], effect_id=engine.store.last_effect_id,
        turn=task["turn"], offered=sorted(payload["retrieval"]["architect_consultation"]["routes"])))
    # Re-enter the actual requesting phase before reducing risk. No chief
    # completion flag, review verdict or plan approval is created by advice.
    task.pop("consultation")
    task["phase"] = role
    transition(engine, {"kind": "risk", "risk": answer["risk"]})
    if risk_exceeded(engine.state):
        raise Closed("Chief assessment exceeds the goal risk ceiling.", code="RISK_CEILING")
    if not target:
        blocker = Closed(answer["summary"], code="PLANNING_BLOCKED") if role == "architect" else None
        engine.hold(answer["summary"], kind="FAILED", exc=blocker)
        return
    # Preserve the remedy even if risk increased. After a repair the normal
    # phase entry check recalculates any missing planning gates before work.
    reads = _reads(engine, answer["requested_files"])
    advice = dict(phase=target, kind="chief_guidance", head=task["head"], detail=answer["summary"])
    if issue.get("findings") and target != "tester":
        advice["findings"] = issue["findings"]
    if target == role:
        # This is another attempt at the same role, not an advance. A blocked
        # review cannot approve itself or change the independent tests.
        project_repairs.charge(engine.policy, task, target)
        if "causes" in issue:
            advice.update(repair_target=target, repair_counter=project_repairs.counter(engine.policy, target))
        task["feedback"].append(advice)
    else:
        if returning is not engine.state:
            task["supplement"] = returning["task"]["supplement"]
            task.get("memory", {}).pop("tester", None)
            task["role_results"].pop("tester", None)
        repair(engine, target, advice)
    task["role_results"].pop(role, None)
    for key in ("context_rounds", "context_activity", "search_results", "external_facts"):
        task.pop(key, None)
    task["requested_files"] = reads
    task.get("memory", {}).pop(target, None)
