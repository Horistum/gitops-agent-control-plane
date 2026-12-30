"""One bounded chief architect decision on a specific blocked project role.

This is a detour, never a successful planning gate or acceptance observation.
The same model transport, identity, ledger and recovery rules apply.
"""
from __future__ import annotations

from control_plane_core import fingerprint
from control_plane_core.schema import validate_instance

from . import project_checks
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
    return (enabled(policy) and phase in ROLES and not task.get("revision_hunks")
            and task.get("repairs", 0) < policy["limits"]["repairs"]
            and not any(row["role"] == phase for row in task.get("consultations", [])))


def _identity(task):
    return fingerprint([task[key] for key in ("id", "attempt", "head", "base", "spec_hash", "repairs")])


def request(engine, role, reason, *, kind="blocked"):
    """Never broker a pending effect, hard policy failure or repeated consultation."""
    task, state, policy = engine.task, engine.state, engine.policy
    if not task or task["phase"] != role or not can_consult(policy, task, role):
        return False
    if (state.get("pending") or task.get("merge_sha") or task.get("consultation")
            or task.get("context_retrieval") or risk_exceeded(state)):
        return False
    # A referral is not another lookup. It never renews the repair allowance.
    issue = dict(role=role, kind=kind, reason=reason[:1200], binding=_identity(task))
    if kind == "stalled":
        entries = task.get("memory", {}).get(role, {}).get("entries", [])
        if entries:
            issue["last_question"] = entries[-1]["summary"][:600]
    else:
        row = task.get("role_results", {}).get(role, {})
        findings = [f for f in row.get("findings", []) if f["severity"] in {"medium", "high", "critical"}]
        # Bound the text, never the kinds that constrain the routes.
        issue["kinds"] = sorted({f["kind"] for f in findings})
        issue["findings"] = [dict(kind=f["kind"], severity=f["severity"], description=f["description"][:400])
                             for f in findings[:6]]
        issue["gaps"] = sorted({r["criterion_id"] for r in row.get("acceptance_evidence", [])
                                if r["status"] == "gap"})
    task.update(consultation=issue, phase="chief_plan")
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
        reason = "\n".join([f["description"] for f in issue.get("findings", [])] + [issue["reason"]])
        project_checks.request_extension(state["policy"], amended, reason, criteria)
    if action != "test":
        amended["supplement"]["unfixed_head"] = task["head"]
    return dict(state, task=amended)


def _routes(engine):
    task, policy = engine.task, engine.policy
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
    available = policy["limits"]["model_calls"] - engine.state["model_calls"]
    if engine.state.get("pending"):
        available += 1  # Already reserved this exact consultation.
    routes = {}
    supportable = False
    for action, target in options.items():
        state = _return_state(engine.state, action)
        if not state:
            continue
        supportable = True
        if available >= 2 + len(downstream_roles(state, target)):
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
    retrieval = {**project_profile(policy), "context_followups_remaining": 0,
                 "architect_consultation": dict(routes=routes, issue=issue, seen=sorted(seen)[:24])}
    if task.get("supplement"):
        retrieval["frozen_test"] = policy["test_paths"][0]
        retrieval["supplement_path"] = policy["test_paths"][1]
        retrieval["review_gap"] = task["supplement"]["reason"]
    return dict(phase="chief_plan", goal=engine.goal, task=role_view(task, "chief_plan"),
                sources=sources, retrieval=retrieval, omitted_paths=omitted,
                authority={k: policy[k] for k in ("allowed_paths", "protected_paths", "test_paths", "path_syntax")})


def _admit(engine, payload):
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
    for action, role in list(routes.items()):
        required = {"chief_plan": estimate}
        returning = _return_state(state, action)
        for step in [role, *downstream_roles(returning, role)]:
            required[step] = required.get(step, 0) + ledger.estimate(reserve_request(returning, step))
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
        summary=answer["summary"], head=task["head"], effect_id=engine.store.last_effect_id))
    # Re-enter the actual requesting phase before reducing risk. No chief
    # completion flag, review verdict or plan approval is created by advice.
    task.pop("consultation")
    task["phase"] = role
    transition(engine, {"kind": "risk", "risk": answer["risk"]})
    if risk_exceeded(engine.state):
        raise Closed("Chief assessment exceeds the goal risk ceiling.", code="RISK_CEILING")
    if not target:
        engine.hold(answer["summary"], kind="FAILED")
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
        task["repairs"] += 1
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
