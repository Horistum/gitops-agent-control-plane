"""Role proposals, scope gates and bounded repair; no fixture source templates."""
from __future__ import annotations

from control_plane_core import (CoreError, evidence_status_valid, fingerprint,
                                repair_target, test_criteria, validate_bindings)
from . import project_checks, project_repairs, project_test_correction
from .change_review import REVIEW_ROLES
from .contracts import criteria
from .io import Closed
from .paths import edit_scope, is_critical, may_write
from .workflow import transition
from .authorization import risk_exceeded, work_gate
from .project_context import is_project
from .project_edits import bind_regions, prepare_changes, scoped_provider


def repair(engine, target, feedback):
    task = engine.task
    if task.get("merge_sha"):
        raise Closed("Merged candidate requires explicit remediation authority")
    initial = ((feedback.get("phase") == "tester" and feedback.get("kind") == "test_binding")
               or (feedback.get("phase") == "independent_baseline" and "test_mismatch" in feedback))
    counter = project_repairs.charge(engine.policy, task, target, initial=initial)
    if project_repairs.autonomous(engine.policy):
        feedback = dict(feedback, repair_target=target, repair_counter=counter)
        if not initial or target != "tester":
            task.pop("test_correction", None)
    task["feedback"].append(feedback)
    transition(engine, {"kind": "repair", "target": target})


def _check_tests(engine, output):
    executable = test_criteria(criteria(engine.item()))
    bindings = output["bindings"]
    if not executable:
        if bindings or output["edits"]:
            raise Closed("Non-executable criteria must not invent acceptance test bindings")
        return
    validate_bindings([row["id"] for row in executable], bindings)
    for criterion in executable:
        modes = {row["mode"] for row in bindings if row["criterion_id"] == criterion["id"]}
        if ((criterion["kind"] == "behavior" and "new_behavior" not in modes)
                or (criterion["kind"] == "compatibility" and modes != {"regression"})):
            raise Closed("Test binding mode contradicts owner-authored criterion type")
    if is_project(engine.state):
        from .change_review import needs_regression
        prior = engine.task["baseline"]["junit"]
        existing = set(prior["executed_identities"]) | set(prior.get("skipped_identities", []))
        if not output["edits"] or any(row["test_id"] in existing for row in bindings):
            raise Closed("Supply new independent test methods. Existing baseline tests cannot be rebound.")
        if needs_regression(engine) and not any(row["mode"] == "regression" for row in bindings):
            raise Closed("Multi-file work needs a separate regression binding for preserved behavior, "
                         "passing on both the original and candidate.")


def _reuse_frozen(engine):
    """Reuse the immutable suite. A pending supplement still needs the tester."""
    task, policy = engine.task, engine.policy
    frozen = task["frozen_tests"]
    if (project_checks.can_extend(policy, task)
            and project_checks.requirements(task, criteria(engine.item())) - project_checks.probe_keys(frozen)):
        project_checks.request_extension(policy, task, "Cover the data boundary identified during replanning.", [])
    extending = bool(task.get("supplement"))
    if is_project(engine.state) and not extending:
        # A replan can expand the working set. Retained proof must still cover it.
        try:
            _check_tests(engine, frozen)
        except (Closed, CoreError) as exc:
            raise Closed(f"Retained tests cannot cover this plan. Start a new run. {exc}") from exc
    entries = [(engine.repo.read(task["head"], row["path"]), row["content"].encode())
               for row in frozen["edits"]]
    if all(actual == expected for actual, expected in entries):
        if extending:
            return False
        engine.advance()
    elif all(actual is None for actual, _ in entries):
        # A new attempt restores the full frozen prefix before requesting a supplement.
        task["proposal"] = dict(frozen, restore_primary=True) if extending else frozen
        task["phase"] = "apply_tester"
    else:
        raise Closed("Retained test paths conflict with the new candidate")
    return True


def role_step(engine):
    task, policy = engine.task, engine.policy
    phase = task["phase"]
    from . import project_consult
    if phase == "chief_plan" and task.get("consultation"):
        project_consult.decide(engine)
        return
    if transition(engine, {"kind": "risk"})["phase"] != phase:
        return
    planning = phase in {"architect", "test_design", "chief_plan"}
    if not planning and not work_gate(engine):
        return
    if phase == "tester" and task["frozen_tests"] and _reuse_frozen(engine):
        return
    try:
        output = engine.model(phase, task)
    except Closed as exc:
        activity = task.get("context_activity", [])
        if (exc.code == "CONTEXT_LIMIT" and "rounds_used" in (exc.details or {})
                and activity and activity[-1]["kind"] == "need_context"
                and project_consult.request(engine, phase, str(exc), kind="stalled")):
            return
        raise
    if output is None:
        return
    # A rejected proposal is repairable even when its defects are severe.
    # The item retains a separate human gate across repairs and new attempts.
    severe = [row for row in output["findings"] if row["severity"] in {"high", "critical"}]
    if severe:
        history = engine.state.setdefault("approval_findings", {}).setdefault(task["id"], [])
        history.append({"attempt": task["attempt"], "turn": task["turn"], "phase": phase,
                        "head": task["head"], "findings_hash": fingerprint(severe),
                        "severities": sorted({row["severity"] for row in severe}),
                        "kinds": sorted({row["kind"] for row in severe})})
    # A risk escalation can invalidate the trial evidence. Interpret the
    # response against what was actually sent, never against the next plan.
    reviewed = dict(task) if phase in REVIEW_ROLES and project_repairs.separate(policy) else None
    routed = transition(engine, {"kind": "risk", "risk": output["risk"]})
    if risk_exceeded(engine.state):
        raise Closed(f"Assessed change risk {task['risk']} exceeds hard goal ceiling "
                     f"{engine.goal['risk_ceiling']}. Cancel and review scope before a new run.",
                     code="RISK_CEILING")
    if reviewed is not None:
        from .project_evidence import review
        output = review(reviewed, output, batch=project_repairs.autonomous(policy))
    guarded = project_checks.enabled(policy)
    if guarded and phase in project_checks.CHECK_ROLES:
        boundaries = task.setdefault("check_boundaries", {})
        if boundaries.get(phase) not in {"external", "stored"}:
            boundaries[phase] = output["data_boundary"]
    if reviewed is not None and project_repairs.coordinated(policy):
        from .project_coordination import collect, combine
        if task.get("coverage_review"):
            output = combine(task, phase, output, acceptance=engine.item()["acceptance"])
        elif routed["phase"] == phase and collect(engine, phase, output):
            return
    blocking = [row for row in output["findings"] if row["severity"] in {"medium", "high", "critical"}]
    if output["verdict"] == "blocked":
        # A severe finding remains on the approval record. Only a bounded
        # repair route may take an eligible blocker back to work.
        if phase == "developer" and is_project(engine.state):
            from .project_repair_reads import offer
            if offer(engine, output):
                return
        if project_consult.request(engine, phase, output["summary"], review=output):
            return
        blocker = None
        reason = output["summary"]
        if phase == "architect" and is_project(engine.state):
            if severe:
                reason = "A high or critical finding requires owner review. " + reason
            blocker = Closed(reason, code="PLANNING_BLOCKED")
        elif phase in {"test_design", "tester"} and is_project(engine.state):
            blocker = Closed(reason, code="TEST_PROPOSAL_BLOCKED")
        engine.hold(reason, kind="FAILED", exc=blocker)
        return
    if guarded and phase in project_checks.CHECK_ROLES:
        if (phase in REVIEW_ROLES and (project_consult.enabled(policy)
                or (routed["phase"] == phase and output["verdict"] != "replan"))):
            if project_consult.quality_referral(engine, phase, output, blocking):
                return
            target = project_checks.route_gap(engine, output, blocking)
            if target:
                feedback = dict(phase=phase, kind="coverage", summary=output["summary"],
                                findings=output["findings"])
                if project_repairs.autonomous(policy):
                    feedback.update(head=task["head"], causes=project_consult.causes(task, output))
                repair(engine, target, feedback)
                return
    if output["verdict"] in {"fix", "replan"} or blocking:
        target = repair_target(phase, output["verdict"], output["findings"])
        if task.get("revision_hunks") and target != "developer":
            raise Closed("Selected correction cannot change planning scope. Review the current diff.")
        repair(engine, target,
               {"phase": phase, "summary": output["summary"], "findings": output["findings"]})
        return
    if output["verdict"] != "ready":
        raise Closed("Unsupported role transition")
    if routed["phase"] != phase:
        return
    if not planning and not work_gate(engine):
        return
    if phase in REVIEW_ROLES:
        from .candidate_receipts import remember
        remember(engine, phase)
        if guarded:
            if not project_checks.reviewed(task, output):
                raise Closed("Independent review must assess every generated probe exactly once.")
            task["role_results"][phase]["checked_probes"] = output["checked_probes"]
            if "guard_assessments" in output:
                task["role_results"][phase]["guard_assessments"] = output["guard_assessments"]
        expected = criteria(engine.item())
        rows = output["acceptance_evidence"]
        if len(rows) != len(expected) or {row["criterion_id"] for row in rows} != {row["id"] for row in expected}:
            raise Closed("Role must explicitly assess every acceptance criterion")
        if not all(evidence_status_valid(criterion, next(row for row in rows if row["criterion_id"] == criterion["id"])) for criterion in expected):
            raise Closed("Role acceptance claims evidence from an unavailable stage")
    if phase == "architect":
        working = output["working_set"]
        scope = edit_scope(policy, tester=False)
        if not working or len(set(working)) != len(working) or any(
                not may_write(path, **scope) for path in working):
            raise Closed("Architect working set exceeds source authority")
        if is_project(engine.state) and scoped_provider(policy):
            try:
                task["edit_regions"] = bind_regions(engine.repo, task, output, maximum=policy["limits"]["edit_bytes"])
                task.pop("current_regions", None)
            except Closed as exc:
                if exc.code == "EDIT_SIZE_LIMIT" or not project_repairs.available(policy, task, "architect"):
                    raise
                repair(engine, "architect", {"phase": phase, "kind": "anchor", "detail": str(exc)})
                return
        task["working_set"], task["plan"] = working, output["steps"]
        task["critical"] = task.get("critical", False) or any(is_critical(p, policy) for p in working)
    elif phase == "test_design":
        ids = {row["id"] for row in test_criteria(criteria(engine.item()))}
        if {row["criterion_id"] for row in output["scenarios"]} != ids:
            raise Closed("Test design must cover every executable criterion")
        task["test_design"] = output["scenarios"]
    elif phase in {"developer", "tester"}:
        if phase == "tester":
            correcting = "corrections" in output
            try:
                if correcting:
                    output = project_test_correction.apply(policy, task, output)
                raw = output
                if guarded:
                    output = project_checks.assemble(policy, task, criteria(engine.item()), output)
                _check_tests(engine, output)
                if guarded:
                    project_test_correction.remember(policy, task, raw)
            except (Closed, CoreError) as exc:
                if not is_project(engine.state):
                    raise
                if guarded and not correcting:
                    project_test_correction.remember(policy, task, raw, preflight=True)
                repair(engine, "tester", {"phase": "tester", "kind": "test_binding", "detail": str(exc)})
                return
        task["proposal"] = output
        task["phase"] = "apply_" + phase
        return
    engine.advance()


def apply_step(engine):
    task, policy = engine.task, engine.policy
    if not work_gate(engine):
        return
    role = task["phase"].removeprefix("apply_")
    output = task["proposal"]
    tester = role == "tester"
    if tester:
        edits = output["edits"]
    else:
        edits, regions, selection = prepare_changes(engine.repo, task, output, policy["limits"])
    scope = edit_scope(policy, tester=tester)
    working_set = None if tester else task["working_set"]
    # Reject a deterministic authority/shape violation before dispatch: once
    # store.effect() marks this pending, only reconcile can clear it, and
    # reconcile just replays this same call -- a proposal that will always
    # fail the same way would wedge recovery with no replan/cancel escape.
    if not (not edits and tester):
        engine.repo.validate_edits(task["head"], edits, **scope,
            working_set=working_set, additions_only=tester, maximum=policy["limits"]["edit_bytes"])
    request = {"parent": task["head"], "edits": edits, "role": role}
    result = engine.store.effect("commit", request, lambda identity: {"head": task["head"] if not edits and tester else engine.repo.commit(
        task["head"], edits, identity, **scope,
        working_set=working_set, additions_only=tester, maximum=policy["limits"]["edit_bytes"])})
    if tester:
        task["production_head"] = task["head"]
    else:
        if regions is not None:
            task["current_regions"] = {"head": result["head"], "spans": regions}
        if selection:
            task["revision_hunks"] = selection
    task["head"] = result["head"]
    task["candidate_critical_paths"] = [path for path in engine.repo.changed(task["base"], task["head"])
                                        if is_critical(path, policy)]
    # Retain candidate objects across interruption and rejected attempts.
    engine.repo.text("update-ref", "refs/heads/agent/" + engine.state["run_id"] + "/" + task["id"] +
                     "/" + str(task["attempt"]), task["head"])
    if tester and output.get("restore_primary"):
        task.pop("proposal")
        task["phase"] = "tester"
        return
    if tester:
        combined = [*task["frozen_tests"]["edits"], *edits] if task.get("supplement") else edits
        task["proposed_tests"] = {"edits": combined, "bindings": output["bindings"], "hash": fingerprint(combined)}
        if "checks" in output:
            task["proposed_tests"]["checks"] = output["checks"]
        if output.get("case_bindings"):
            task["proposed_tests"]["case_bindings"] = output["case_bindings"]
    task.pop("proposal")
    engine.advance(role)
