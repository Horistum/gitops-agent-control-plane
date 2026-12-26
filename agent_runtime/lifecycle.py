"""Observed verification, staged acceptance, exact publication and completion."""
from __future__ import annotations

from control_plane_core import (CoreError, acceptance_evidence, completion_transition, evaluate_obligations,
    fingerprint, merge_authority, require_merge_identity, require_revision_identity,
    test_criteria, test_failure_kind, verification_transition)
from .contracts import criteria
from .github import refusals_wait
from .paths import edit_scope, is_critical, may_write
from .io import Closed, ExternalPending
from .verification import ObservationRejected
from .roles import repair
from .workflow import require_evidence, transition
from .authorization import approval_findings, work_gate
from .retained import needs_integration, require_integration, require_retained


def observe(engine, phase, head, *, external=False, task=None):
    task = task or engine.task
    request = {"phase": phase, "head": head, "base": task["base"], "spec_hash": task["spec_hash"], "external": external}
    if task.get("reverifications"):
        request["reverification"] = task["reverifications"]

    def perform(_):
        try:
            return engine.verification.observe(engine.repo, head, task["base"], task["spec_hash"], cases=external)
        except ObservationRejected as exc:
            # Only a positively terminated verification can close this intent.
            # Unknown I/O failures and interrupted writes retain their pending ID.
            return {"verification_error": {"code": exc.code, "message": str(exc)}}

    result = engine.store.effect("verify", request, perform)
    if "verification_error" in result:
        failure = result["verification_error"]
        raise ObservationRejected(failure["message"], code=failure["code"],
                                  details={"request": request, "passed": False, **result})
    return result


def preserved(task, receipt):
    required = set(task["baseline"]["junit"]["executed_identities"])
    return required <= set(receipt["junit"]["executed_identities"])


def frozen_intact(engine, head):
    frozen = engine.task["frozen_tests"]
    return frozen is not None and all(engine.repo.read(head, edit["path"]) == edit["content"].encode() for edit in frozen["edits"])


def observations(engine, receipt, stage):
    task = engine.task
    bindings = task["frozen_tests"]["bindings"]
    executable = test_criteria(criteria(engine.item()))
    test_results = (acceptance_evidence([row["id"] for row in executable],
                                       bindings, task["independent_baseline"], receipt) if executable else
                    {"passed": receipt["passed"] is True, "rows": [], "contract": "verification-evidence/v1"})
    if not test_results["passed"] or not preserved(task, receipt):
        raise Closed("Independent evidence or retained baseline identities failed")
    result = {}
    changed = engine.repo.changed(task["base"], receipt["head"])
    for row in criteria(engine.item()):
        kind = row["kind"]
        if kind in {"behavior", "compatibility"}:
            result[row["id"]] = all(x["passed"] for x in test_results["rows"] if x["criterion_id"] == row["id"])
        elif kind == "documentation":
            result[row["id"]] = all(path in changed and bool((engine.repo.read(receipt["head"], path) or b"").strip()) for path in row["paths"])
        elif kind == "ci":
            result[row["id"]] = bool(engine.github and task.get("ci_evidence", {}).get("passed") and
                ("integration" not in row["targets"] or task.get("integration_evidence", {}).get("passed")))
        else:
            result[row["id"]] = bool(stage == "postmerge" and task.get("merge_sha") == receipt["head"])
    return result, test_results


def verification_step(engine):
    task, phase = engine.task, engine.task["phase"]
    if phase == "independent_baseline":
        tests = task["frozen_tests"] or task["proposed_tests"]
        inputs = {"base": task["base"], "tests": tests}
        if (engine.state.get("pending") or {}).get("kind") == "verify":
            # The commit completed before this verification was dispatched.
            # Only read that exact result. The current intent remains exclusive.
            result = engine.store.recorded_output("negative-control-commit", inputs)
        else:
            result = engine.store.effect("negative-control-commit", inputs,
                lambda identity: {"head": task["base"] if not tests["edits"] else engine.repo.commit(
                    task["base"], tests["edits"], identity, **edit_scope(engine.policy, tester=True),
                    additions_only=True, maximum=engine.policy["limits"]["edit_bytes"])})
        receipt = observe(engine, phase, result["head"])
        failures = set(receipt["junit"]["failed_identities"])
        expected = {row["test_id"] for row in tests["bindings"] if row["mode"] == "new_behavior"}
        executed = set(receipt["junit"]["executed_identities"])
        # A previously passing regression cannot become a negative control.
        valid = (not receipt["junit"]["error_identities"] and failures == expected and preserved(task, receipt)
                 and failures.isdisjoint(task["baseline"]["junit"]["executed_identities"])
                 and all(row["test_id"] in executed for row in tests["bindings"])
                 and (not expected or any(row["exit_code"] != 0 for row in receipt["commands"])))
        if not valid:
            if task["frozen_tests"]:
                engine.hold("Previously accepted negative control no longer holds; frozen tests require diagnosis", verification_receipt=receipt)
            else:
                task["head"] = task["production_head"]
                task.pop("proposed_tests", None)
                repair(engine, verification_transition(phase, False), {"phase": phase, "observation": receipt})
            return
        task["frozen_tests"] = tests
        task["independent_baseline"] = receipt
        engine.advance()
        return
    receipt = observe(engine, phase, task["head"], external=phase == "independent_verify")
    if phase == "baseline":
        if not receipt["passed"]:
            engine.hold("Original product baseline failed; no model implementation can repair undeclared work", verification_receipt=receipt)
            return
        require_retained(engine, task["base"], receipt)
        task["baseline"] = receipt
        transition(engine, {"kind": "verification", "passed": True})
        if task.get("saved_candidate"):
            task["head"] = task.pop("saved_candidate")
            task["phase"] = "verify"
        return
    if not receipt["passed"] or not preserved(task, receipt):
        target = verification_transition(phase, False, failure_kind=test_failure_kind(receipt))
        if target == "developer" and preserved(task, receipt):
            repair(engine, target, {"phase": phase, "observation": receipt})
        else:
            engine.hold("Ambiguous verification or missing retained identities; diagnosis required", verification_receipt=receipt)
        return
    require_retained(engine, task["head"], receipt)
    if phase == "independent_verify":
        if not frozen_intact(engine, task["head"]):
            raise Closed("Frozen independent tests changed")
        results, evidence = observations(engine, receipt, "candidate")
        task["acceptance"] = evidence
        task["candidate_evidence"] = receipt
        task["obligations"] = evaluate_obligations(criteria(engine.item()), results, stage="candidate")
        if not task["obligations"]["passed"]:
            repair(engine, "developer", {"phase": phase, "obligations": task["obligations"]})
            return
    engine.advance()


def candidate_gate(engine):
    task = engine.task
    receipt = task.get("candidate_evidence", {})
    require_revision_identity({"head": task["head"], "base": task["base"]}, receipt)
    if receipt.get("spec_hash") != task["spec_hash"] or not receipt.get("passed") or not task.get("obligations", {}).get("passed"):
        raise Closed("Candidate lacks current acceptance evidence")
    require_retained(engine, task["head"], receipt)
    if not frozen_intact(engine, task["head"]):
        raise Closed("Frozen tests differ from reviewed candidate")
    frozen_paths = {row["path"] for row in task["frozen_tests"]["edits"]}
    changed = set(engine.repo.changed(task["base"], task["head"]))
    if changed - set(task["working_set"]) - frozen_paths:
        raise Closed("Final diff exceeds the current architect working set")
    if any(not may_write(path, **edit_scope(engine.policy, tester=path in frozen_paths)) for path in changed):
        raise Closed("Final diff exceeds path authority")
    require_evidence(engine)
    current = engine.repo.remote_base() if engine.github else engine.repo.resolve(engine.policy["base_branch"])
    if current != task["base"] or task.get("base_refresh"):
        if task.get("pr"):
            # The base may have moved because this very pull request was merged.
            merged = engine.github.merged(task["pr"]["number"], task["pr"]["head"])
            if merged and task["phase"] == "merge":
                raise ExternalPending("The pull request has just been merged; the next step records it")
            if merged:
                raise Closed(f"Pull request {task['pr']['number']} was merged outside this run as {merged}; "
                             "cancel settles that merge and ends the run")
        refresh_base(engine, current)
        return False
    return True


def refresh_base(engine, observed):
    task = engine.task
    if not task.get("base_refresh"):
        if task.get("base_refreshes", 0) >= engine.policy["limits"]["repairs"]:
            raise Closed("Base refresh budget exhausted")
        if engine.repo.command("merge-base", "--is-ancestor", task["head"], observed, check=False).returncode == 0:
            if task.get("pr"):
                raise ExternalPending("The base branch already contains this candidate; waiting until GitHub shows the merge")
            raise Closed("Base moved into candidate history without a verified owned merge")
        task["base_refresh"] = {"head": task["head"], "base": task["base"], "target": observed}
        engine.store.save()
    intent = task["base_refresh"]
    result = engine.store.effect("refresh-base", intent, lambda identity:
        {"head": engine.repo.refresh_base(intent["head"], intent["target"], identity)})
    task.update(head=intent["target"], base=intent["target"], saved_candidate=result["head"],
                base_refreshes=task.get("base_refreshes", 0) + 1)
    transition(engine, {"kind": "base_changed"})
    task.pop("base_refresh")


def require_own_merge(engine, merged):
    """Evidence exists only for the merge of the verified base and candidate."""
    task = engine.task
    try:
        require_merge_identity(task["base"], task["head"], engine.repo.parents(merged))
    except CoreError as exc:
        raise Closed(f"Merge {merged} does not join the verified base and candidate, so this run cannot prove it") from exc


def merge_outcome(engine):
    """Learn from the pull request whether this candidate is merged, never from an error message.

    None means: decide again from the current base, checks, rules and approval. An unanswered
    request for a pull request that is still open had no effect. If it takes effect later after
    all, GitHub merges this exact head once and refuses the next request.
    """
    merged = engine.github.merged(engine.task["pr"]["number"], engine.task["head"])
    if not merged and (engine.state.get("pending") or {}).get("kind") == "merge":
        engine.store.release("the pull request is not merged")
    return merged


def _checks(engine, head):
    """Count observed wait between polls of the same CI gate, including restarts."""
    result = engine.github.checks(head)
    # Conflicting or malformed observations cannot advance any counters.
    if result.get("action") == "stop":
        return result
    state, phase = engine.state, engine.task["phase"]
    now = int(engine.clock())
    previous = state.pop("ci_wait", None)
    if previous and (previous["head"], previous["phase"]) == (head, phase):
        state["ci_wait_seconds"] = state.get("ci_wait_seconds", 0) + max(0, now - previous["at"])
    if not result["passed"] and result.get("action") != "repair":
        state["ci_wait"] = {"head": head, "phase": phase, "at": now}
    return result


@refusals_wait()
def lifecycle_step(engine):
    task, phase = engine.task, engine.task["phase"]
    if (phase not in {"baseline", "postmerge", "done"}
            and (engine.state.get("pending") or {}).get("kind") != "merge"
            and not task.get("merge_sha") and not work_gate(engine)):
        return
    if phase in {"baseline", "verify", "independent_baseline", "independent_verify"}:
        verification_step(engine)
    elif phase == "publish":
        # An unanswered publication is finished first. A moved base then refreshes the same pull request.
        if (engine.state.get("pending") or {}).get("kind") != "publish" and not candidate_gate(engine):
            return
        if engine.github:
            # Saved together with the intent: from now on, leaving this attempt means asking GitHub.
            task["branch"] = branch = "agent/" + engine.state["run_id"] + "/" + task["id"] + "/" + str(task["attempt"])
            task["pr"] = engine.store.effect("publish", {"head": task["head"], "base": task["base"], "branch": branch},
                lambda _: engine.github.publish(engine.repo, branch, task["base"], task["head"], engine.item()["description"],
                                                (task.get("pr") or {}).get("number")))
        engine.advance()
    elif phase == "ci":
        if not candidate_gate(engine):
            return
        if engine.github:
            task["ci_evidence"] = _checks(engine, task["head"])
            if task["ci_evidence"].get("action") == "stop":
                raise Closed("Trusted CI evidence is malformed or conflicting; product repair is not authorized")
            if task["ci_evidence"].get("action") == "repair":
                repair(engine, "developer", {"phase": "ci", "checks": task["ci_evidence"]})
                return
            if not task["ci_evidence"]["passed"]:
                raise ExternalPending(f"Waiting for exact candidate trusted checks ({task['ci_evidence'].get('status', 'pending')})")
            if needs_integration(engine):
                pull = engine.github.exact_pull(task["pr"]["number"], task["head"])
                if pull.get("mergeable") is not True or not pull.get("merge_commit_sha"):
                    raise ExternalPending("Waiting for an exact integration merge")
                integration = engine.repo.fetch_merge(pull["merge_commit_sha"])
                if engine.repo.parents(integration) != [task["base"], task["head"]]:
                    raise ExternalPending("GitHub prepared the integration merge for another base; waiting for a current one")
                task["integration_evidence"] = observe(engine, "integration", integration, external=True)
                if task["integration_evidence"]["passed"]:
                    require_retained(engine, integration, task["integration_evidence"])
                if not task["integration_evidence"]["passed"] or not preserved(task, task["integration_evidence"]):
                    raise Closed("Integration snapshot verification failed")
        results, _ = observations(engine, task["candidate_evidence"], "integration")
        task["obligations"] = evaluate_obligations(criteria(engine.item()), results, stage="integration")
        if not task["obligations"]["passed"]:
            raise Closed("Integration-stage acceptance is incomplete")
        task["integration_obligations"] = task["obligations"]
        require_evidence(engine, "integration")
        engine.advance()
    elif phase == "merge":
        pending = engine.state.get("pending") or {}
        # A local merge and a recorded answer are replayed from the run directory without a question.
        replay = task.get("merge_sha") or (pending.get("kind") == "merge" and (
            not engine.github or engine.store.recorded(pending["id"])))
        observed = merge_outcome(engine) if engine.github and not replay else None
        if not replay and not observed:
            if not candidate_gate(engine):
                return
            if needs_integration(engine):
                require_integration(engine)
        require_evidence(engine, "integration")
        task["candidate_critical_paths"] = [path for path in engine.repo.changed(task["base"], task["head"])
                                            if is_critical(path, engine.policy)]
        critical = bool(task["candidate_critical_paths"])
        severe = approval_findings(engine.state)
        authority = merge_authority(task["risk"], risk_ceiling=engine.goal["risk_ceiling"],
                                    auto_merge_ceiling=engine.goal["auto_merge_ceiling"], critical=critical,
                                    auto_merge_enabled=not severe)
        if authority["blocked"]:
            raise Closed("Hard risk ceiling cannot be approved")
        from .decisions import approval_binding
        binding = approval_binding(engine.state)
        if authority["requires_approval"] and task.get("approval") != binding:
            task.update(approval_required=binding, approval_purpose="candidate-merge")
            reason = "Owner approval required for this exact candidate"
            if severe:
                reason += " after a high or critical finding on this item"
            engine.hold(reason, kind="NEEDS_DECISION", approvable=True)
            return
        intent = {"base": task["base"], "head": task["head"], "approval": task.get("approval")}
        if engine.github:
            intent["pr"] = task["pr"]["number"]
            prepared = None

            def prepare():
                nonlocal prepared
                if observed:
                    return
                prepared = engine.github.prepare_merge(intent["pr"], intent["head"])
                if engine.repo.remote_base() != intent["base"]:
                    raise ExternalPending("Base moved during merge preparation; recheck candidate")

            def perform(_):
                # Only a new intent was prepared and may be sent. An older one reaches
                # this point when the pull request is merged. Replays use neither.
                return {"sha": prepared() if prepared else observed}

            result = engine.store.effect("merge", intent, perform, prepare=prepare)
        else:
            result = engine.store.effect("merge", intent, lambda identity: {
                "sha": engine.repo.merge_local(task["base"], task["head"], identity)})
        task["merge_sha"] = result["sha"]
        merged = engine.repo.fetch_merge(result["sha"]) if engine.github else result["sha"]
        require_own_merge(engine, merged)
        task["merge_sha"] = merged
        task["merge_parents"] = engine.repo.parents(merged)
        engine.advance()
    elif phase == "postmerge":
        merged = task["merge_sha"]
        require_own_merge(engine, merged)
        task["merge_parents"] = engine.repo.parents(merged)
        if engine.github:
            task["postmerge_checks"] = _checks(engine, merged)
            if task["postmerge_checks"].get("action") == "stop":
                raise Closed("Trusted merged-commit CI evidence is malformed or conflicting")
            if task["postmerge_checks"].get("action") == "repair":
                engine.hold("Trusted merged-commit CI failed; completion remains blocked", verification_receipt={
                    "head": merged, "base": task["base"], "spec_hash": task["spec_hash"],
                    "checks": task["postmerge_checks"], "passed": False})
                return
            if not task["postmerge_checks"]["passed"]:
                raise ExternalPending(f"Waiting for exact merged-commit trusted checks ({task['postmerge_checks'].get('status', 'pending')})")
        receipt = observe(engine, phase, merged, external=True)
        # This hold comes first, because it lets the owner repeat the observation.
        if not receipt["passed"] or not preserved(task, receipt) or not frozen_intact(engine, merged):
            engine.hold("Merged commit failed independent verification; next item is blocked", verification_receipt=receipt)
            return
        require_retained(engine, merged, receipt)
        results, evidence = observations(engine, receipt, "postmerge")
        obligations = evaluate_obligations(criteria(engine.item()), results, stage="postmerge")
        if not obligations["complete"]:
            engine.hold("Post-merge acceptance is incomplete", verification_receipt={"receipt": receipt, "obligations": obligations})
            return
        # frozen_intact just checked the edited bytes at this immutable SHA.
        tree = engine.repo.tree(merged)
        task["frozen_entries"] = {edit["path"]: list(tree[edit["path"]]) for edit in task["frozen_tests"]["edits"]}
        task.update(postmerge_evidence=receipt, acceptance=evidence, obligations=obligations)
        engine.state["criteria"][task["id"]] = results
        engine.state["criteria_head"] = merged
        engine.state["cli_cases"] = {key: row["passed"] for key, row in receipt["cli"].items()}
        require_evidence(engine, "postmerge")
        engine.advance()
    elif phase == "done":
        require_evidence(engine, "postmerge")
        result = completion_transition([row["id"] for row in engine.goal["items"]], engine.state["completed"], task["id"],
            merge_sha=task["merge_sha"], verification_passed=task["postmerge_evidence"]["passed"] and task["obligations"]["complete"])
        engine.state["completed"] = result["completed"]
        engine.state["archive"].append(task)
        engine.state.update(task=None, phase="reconcile", base=task["merge_sha"])
        if engine.state.pop("stop_after_merge", False):
            engine.state.update(status="CANCELLED", reason="Owner stopped the run after merged-effect verification")
    else:
        raise Closed("Unknown execution phase: " + phase)
