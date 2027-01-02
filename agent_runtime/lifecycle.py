"""Observed verification, staged acceptance, exact publication and completion."""
from __future__ import annotations

from control_plane_core import (acceptance_evidence, completion_transition, evaluate_obligations,
    fingerprint, merge_authority, require_merge_identity, require_revision_identity,
    test_criteria, test_failure_kind, verification_transition)
from .context import summarize_mismatch
from .contracts import criteria
from .paths import edit_scope, is_critical, may_write
from .io import Closed, ExternalPending
from .verification import ObservationRejected
from . import candidate_receipts, project_checks, project_evidence, project_repairs
from .roles import repair
from .workflow import require_evidence, transition
from .authorization import approval_findings, work_gate
from .retained import needs_integration, require_integration, require_retained


def observe(engine, phase, head, *, external=False):
    task = engine.task
    request = {"phase": phase, "head": head, "base": task["base"], "spec_hash": task["spec_hash"], "external": external}
    if task.get("reverifications"):
        request["reverification"] = task["reverifications"]
    profile = engine.policy.get("project_workflow", {}).get("production_checks") if phase == "verify" else None
    if profile:
        previous = task.get("production_checks", [])
        request["production_checks"] = profile
        request["priority"] = previous[-1]["failed"] if previous else []

    def perform(_):
        try:
            result = engine.verification.observe(engine.repo, head, task["base"], task["spec_hash"], cases=external)
            if profile and result["passed"] and preserved(task, result):
                # Same durable verify effect. Replaying a receipt after interruption
                # does not repeat either the original suite or the production checks.
                result["production_failures"] = engine.production_checks.observe(
                    engine.repo, head, engine.policy["execution"], request["priority"])
                result["passed"] = result["production_failures"] == []
            return result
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
    if project_checks.enabled(engine.policy):
        project_checks.check_observations(task, criteria(engine.item()), receipt, policy=engine.policy)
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


def _reproduce(engine, tests, unfixed):
    """Run the supplement against the reviewed defect, not just the feature-less base."""
    task = engine.task
    prior = task["frozen_tests"]
    edits = tests["edits"][len(prior["edits"]):]
    if not frozen_intact(engine, unfixed) or len(edits) != 1:
        raise Closed("Unfixed revision lacks the original frozen suite.")
    inputs = {"parent": unfixed, "edits": edits, "role": "tester"}
    if (engine.state.get("pending") or {}).get("kind") == "verify":
        result = engine.store.recorded_output("revision-control-commit", inputs)
    else:
        result = engine.store.effect("revision-control-commit", inputs, lambda identity: {
            "head": engine.repo.commit(unfixed, edits, identity, **edit_scope(engine.policy, tester=True),
                                       additions_only=True, maximum=engine.policy["limits"]["edit_bytes"])})
    receipt = observe(engine, "revision_control", result["head"])
    junit = receipt["junit"]
    failed = set(junit["failed_identities"])
    executed = set(junit["executed_identities"])
    bound = {row["test_id"] for row in tests["bindings"]}
    checks = tests["checks"][len(prior["checks"]):]
    required = task["supplement"].get("reproduce_criteria")
    revision = {r["test_id"] for r in checks if r["variant"] == "revision"
                and (required is None or r["criterion_id"] in required)}
    strict = engine.policy["project_workflow"].get("quality_control") == "v2"
    reproduced = (bool(revision) and revision <= failed) if strict else bool(failed & revision)
    if engine.policy["project_workflow"].get("evidence_review"):
        # A failing control on the original feature-less base is legitimate.
        # The same failure on the reviewed defect proves nothing about it.
        paired = {r["test_id"] for r in checks if r["kind"] == "revision"}
        reproduced = reproduced and (failed & paired) <= set(junit.get("paired_failures", []))
    if (not junit["error_identities"] and reproduced
            and failed <= {r["test_id"] for r in checks}
            and bound <= executed and not bound.intersection(junit.get("skipped_identities", []))
            and preserved(task, receipt) and any(c["exit_code"] != 0 for c in receipt["commands"])):
        # Keep this observation provisional while checking the enlarged suite
        # on the original project. Neither observation authorizes approval.
        task["supplement"]["proof"] = dict(unfixed_head=unfixed, test_hash=tests["hash"],
                                           failed=sorted(failed), receipt=fingerprint(receipt),
                                           attempt=task["attempt"], effect_id=engine.store.last_effect_id)
        return
    task["head"] = task["production_head"]
    task.pop("proposed_tests")
    repair(engine, "tester", dict(phase="tester", kind="revision_not_reproduced", observation=receipt,
        detail="The revision assertion must reproduce the reported defect on the unfixed candidate. "
               "Do not rely on a missing feature in the original product. Preserve all prior tests."))


def verification_step(engine):
    task, phase = engine.task, engine.task["phase"]
    if phase == "independent_baseline":
        extending = bool(task.get("supplement"))
        tests = task["proposed_tests"] if extending else task["frozen_tests"] or task["proposed_tests"]
        if extending:
            old = task["frozen_tests"]
            if (not frozen_intact(engine, task["head"])
                    or fingerprint(old) != task["supplement"]["frozen_hash"]
                    or len(tests["edits"]) != len(old["edits"]) + 1
                    or tests["edits"][-1]["path"] != project_checks.test_path(engine.policy, task)
                    or tests["hash"] != fingerprint(tests["edits"])
                    or any(tests[key][:len(old[key])] != old[key] for key in ("edits", "bindings", "checks"))
                    or tests.get("case_bindings", [])[:len(old.get("case_bindings", []))]
                    != old.get("case_bindings", [])):
                raise Closed("Supplement changed frozen independent tests or their bindings.")
            unfixed = task["supplement"].get("unfixed_head")
            proof = task["supplement"].get("proof", task.get("repair_proof", {}))
            if unfixed and (proof.get("unfixed_head"), proof.get("test_hash")) != (unfixed, tests["hash"]):
                # Commit and verify on a separate tick. A recovered verification
                # always belongs to exactly one of the two negative controls.
                _reproduce(engine, tests, unfixed)
                return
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
        baseline = set(task["baseline"]["junit"]["executed_identities"])
        bound = {row["test_id"] for row in tests["bindings"]}
        # A previously passing regression cannot become a negative control.
        skipped = bound.intersection(receipt["junit"].get("skipped_identities", []))
        valid = (not receipt["junit"]["error_identities"] and failures == expected and baseline <= executed
                 and failures.isdisjoint(baseline) and bound <= executed
                 and not (project_repairs.autonomous(engine.policy) and skipped)
                 and (not expected or any(row["exit_code"] != 0 for row in receipt["commands"])))
        if not valid:
            if task["frozen_tests"] and not extending:
                engine.hold("Previously accepted negative control no longer holds; frozen tests require diagnosis", verification_receipt=receipt)
            else:
                task["head"] = task["production_head"]
                task.pop("proposed_tests", None)
                if extending:
                    task["supplement"].pop("proof", None)
                mismatch = summarize_mismatch({
                    "bindings_not_executed": bound - executed,
                    "expected_assertions_missing": expected - failures,
                    "unexpected_failures": failures - expected,
                    "baseline_failures": baseline & failures,
                    "baseline_not_executed": baseline - executed,
                })
                feedback = {"phase": phase, "observation": receipt, "test_mismatch": mismatch}
                if project_repairs.autonomous(engine.policy):
                    feedback["kind"] = "baseline_mismatch"
                    mismatch.update(summarize_mismatch({
                        "bound_skipped": skipped, "execution_errors": receipt["junit"]["error_identities"]}))
                repair(engine, verification_transition(phase, False), feedback)
            return
        task.pop("test_correction", None)
        if extending:
            proofs = list(old.get("repair_proofs", []))
            if unfixed:
                task["repair_proof"] = proof
                proofs.append(proof)
            if proofs and engine.policy["project_workflow"].get("quality_control") == "v2":
                tests["repair_proofs"] = proofs
            if project_repairs.autonomous(engine.policy):
                project_evidence.retain(task, tests)
            task.pop("supplement")
        task["frozen_tests"] = tests
        candidate_receipts.remember(engine, phase)
        task["independent_baseline"] = receipt
        engine.advance()
        return
    if phase == "independent_verify" and "guard_checks" in task:
        project_evidence.step(engine)
        return
    receipt = observe(engine, phase, task["head"], external=phase == "independent_verify")
    if phase == "baseline":
        if not receipt["passed"]:
            engine.hold("Original product baseline failed; no model implementation can repair undeclared work", verification_receipt=receipt)
            return
        require_retained(engine, task["base"], receipt)
        candidate_receipts.remember(engine, phase)
        task["baseline"] = receipt
        transition(engine, {"kind": "verification", "passed": True})
        if task.get("saved_candidate"):
            task["head"] = task.pop("saved_candidate")
            task["phase"] = "verify"
        return
    if (phase == "verify" and engine.policy.get("project_workflow", {}).get("production_checks")
            and preserved(task, receipt) and (receipt["passed"] or "production_failures" in receipt)):
        from .production_checks import assess
        require_retained(engine, task["head"], receipt)
        if assess(engine, receipt):
            candidate_receipts.remember(engine, phase)
            engine.advance()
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
        candidate_receipts.remember(engine, phase)
        task["candidate_evidence"] = receipt
        task["obligations"] = evaluate_obligations(criteria(engine.item()), results, stage="candidate")
        if not task["obligations"]["passed"]:
            repair(engine, "developer", {"phase": phase, "obligations": task["obligations"]})
            return
        if project_evidence.start(engine):
            return
    engine.advance()


def require_candidate(engine):
    """Read-only gate shared by publication, owner approval and new merges."""
    task = engine.task
    receipt = task.get("candidate_evidence", {})
    require_revision_identity({"head": task["head"], "base": task["base"]}, receipt)
    if receipt.get("spec_hash") != task["spec_hash"] or not receipt.get("passed") or not task.get("obligations", {}).get("passed"):
        raise Closed("Candidate lacks current acceptance evidence")
    require_retained(engine, task["head"], receipt)
    if not frozen_intact(engine, task["head"]):
        raise Closed("Frozen tests differ from reviewed candidate")
    frozen_paths = {row["path"] for row in task["frozen_tests"]["edits"]}
    if engine.policy.get("project_workflow", {}).get("production_checks"):
        from .production_checks import require_checked_sources
        require_checked_sources(engine, frozen_paths)
    changed = set(engine.repo.changed(task["base"], task["head"]))
    if changed - set(task["working_set"]) - frozen_paths:
        raise Closed("Final diff exceeds the current architect working set")
    if any(not may_write(path, **edit_scope(engine.policy, tester=path in frozen_paths)) for path in changed):
        raise Closed("Final diff exceeds path authority")
    if project_checks.enabled(engine.policy):
        project_checks.check_observations(task, criteria(engine.item()), receipt, policy=engine.policy)
        if task.get("supplement") or any(not project_checks.reviewed(task, row)
                for role, row in task["role_results"].items() if role in project_checks.REVIEW_ROLES):
            raise Closed("Independent coverage review is incomplete.")
        if engine.policy["project_workflow"].get("evidence_review"):
            _, evidence = observations(engine, receipt, "candidate")
            if evidence != task.get("acceptance"):
                raise Closed("Reviewed test bindings differ from the observed candidate.")
            project_evidence.require(engine)
    require_evidence(engine)
    candidate_receipts.require(engine)


def require_merge_evidence(engine):
    """Use the same current evidence for owner consent and a new merge write."""
    require_candidate(engine)
    if needs_integration(engine):
        require_integration(engine)
    require_evidence(engine, "integration")


def candidate_gate(engine):
    require_candidate(engine)
    task = engine.task
    current = engine.repo.remote_base() if engine.github else engine.repo.resolve(engine.policy["base_branch"])
    if current != task["base"] or task.get("base_refresh"):
        refresh_base(engine, current)
        return False
    return True


def refresh_base(engine, observed):
    task = engine.task
    if not task.get("base_refresh"):
        if task.get("base_refreshes", 0) >= engine.policy["limits"]["repairs"]:
            raise Closed("Base refresh budget exhausted")
        if engine.repo.command("merge-base", "--is-ancestor", task["head"], observed, check=False).returncode == 0:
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


def lifecycle_step(engine):
    task, phase = engine.task, engine.task["phase"]
    if (phase not in {"baseline", "postmerge", "done"}
            and (engine.state.get("pending") or {}).get("kind") != "merge"
            and not task.get("merge_sha") and not work_gate(engine)):
        return
    if phase in {"baseline", "verify", "independent_baseline", "independent_verify"}:
        verification_step(engine)
    elif phase == "publish":
        if not candidate_gate(engine):
            return
        if engine.github:
            branch = "agent/" + engine.state["run_id"] + "/" + task["id"] + "/" + str(task["attempt"])
            task["pr"] = engine.store.effect("publish", {"head": task["head"], "base": task["base"], "branch": branch},
                lambda _: engine.github.publish(engine.repo, branch, task["base"], task["head"], engine.item()["description"]))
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
                pull = engine.github.pull(task["pr"]["number"])
                engine.github.identity(pull, task["base"], task["head"])
                if pull.get("mergeable") is not True or not pull.get("merge_commit_sha"):
                    raise ExternalPending("Waiting for an exact integration merge")
                integration = engine.repo.fetch_merge(pull["merge_commit_sha"])
                require_merge_identity(task["base"], task["head"], engine.repo.parents(integration))
                task["integration_evidence"] = observe(engine, "integration", integration, external=True)
                candidate_receipts.remember(engine, "integration")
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
        # An uncertain remote merge must be reconciled before comparing a now-moved base.
        pending_merge = (engine.state.get("pending") or {}).get("kind") == "merge"
        if not pending_merge and not task.get("merge_sha"):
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
        def before_write():
            # A pending merge may have finished, or stopped before its first
            # write. Reopen proof only for writes, never to read back a result.
            require_merge_evidence(engine)

        if engine.github:
            intent["pr"] = task["pr"]["number"]
            prepared = None

            def prepare():
                nonlocal prepared
                prepared = engine.github.prepare_merge(intent["pr"], intent["base"], intent["head"],
                                                       fresh=True, before_write=before_write)

            def perform(_):
                # Only a new intent was prepared. An unresolved intent must
                # observe the PR again before any write. Replays use neither.
                return {"sha": prepared() if prepared else engine.github.merge(
                    intent["pr"], intent["base"], intent["head"], before_write=before_write)}

            result = engine.store.effect("merge", intent, perform, prepare=prepare)
        else:
            result = engine.store.effect("merge", intent, lambda identity: {
                "sha": engine.repo.merge_local(task["base"], task["head"], identity, before_write=before_write)})
        task["merge_sha"] = result["sha"]
        merged = engine.repo.fetch_merge(result["sha"]) if engine.github else result["sha"]
        require_merge_identity(task["base"], task["head"], engine.repo.parents(merged))
        task["merge_sha"] = merged
        task["merge_parents"] = engine.repo.parents(merged)
        engine.advance()
    elif phase == "postmerge":
        merged = task["merge_sha"]
        require_merge_identity(task["base"], task["head"], engine.repo.parents(merged))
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
        if receipt["passed"]:
            require_retained(engine, merged, receipt)
        if not receipt["passed"] or not preserved(task, receipt) or not frozen_intact(engine, merged):
            engine.hold("Merged commit failed independent verification; next item is blocked", verification_receipt=receipt)
            return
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
