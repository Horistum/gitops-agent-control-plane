"""One real controller and Git repository. The model and container transports are deterministic peers."""
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
import unittest
from unittest.mock import patch

from agent_runtime.context import role_view
from agent_runtime.controller import Controller
from agent_runtime.io import Closed, read_json
from agent_runtime.production_checks import require_checked_sources
from agent_runtime.reverification import recovery_binding
from agent_runtime.service import RunService
from agent_runtime.verification import ObservationRejected
from agent_runtime.store import Store
from scripts.history_trials import run as lab
import test_project_coordination as fixtures


class EarlyChecks(unittest.TestCase):
    def setUp(self):
        peer = self.peer = fixtures.Coordinated()
        self.addCleanup(peer.doCleanups)
        peer.setUp()
        peer.gaps.clear()
        trial = self.trial = peer.trial
        trial.review_gap = False
        self.calls = []
        self.dev = []
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(patch.object(lab, "external_checks", side_effect=self.check))
        self.driver = lab.production_driver()
        self.enterContext(patch("agent_runtime.reasoning.Reasoning.execute", side_effect=self.answer))
        _, head, policy, goal, _ = trial.project.inputs(peer.args[1], None)
        policy["project_workflow"].update(coordinated_review="v1", production_checks=self.driver.identity)
        self.engine = trial.project.start(policy, goal, head)
        self.service = RunService(self.engine.root)
        self.grant = lab.Grant(self.engine.root, trial.project.product, head, self.engine.state["policy_hash"],
                               self.engine.state["runtime_hash"], frozenset(policy["allowed_paths"]),
                               frozenset(policy["test_paths"]), 1, True)
        self.stop = trial.case.root / "STOP"
        self.failures = []

    def drive(self, grant=None):
        return lab.drive(self.service, grant or self.grant, self.engine.policy["execution"], self.stop,
                         failures=self.failures)

    def test_completed_design_rejection_keeps_every_gate_and_is_charged_once(self):
        from test_codex_events import rejected_search
        design = []

        def respond(payload):
            if payload["phase"] == "test_design":
                design.append(payload)
                if len(design) == 1:
                    return rejected_search()
            return self.answer(payload)

        with patch("agent_runtime.reasoning.Reasoning.execute", side_effect=respond):
            self.assertEqual(self.drive(), "verified", self.output.getvalue())
        self.assertEqual(self.service.status()["status"], "COMPLETED")
        original, correction = design
        self.assertNotEqual(original["effect_id"], correction["effect_id"])
        self.assertNotIn("PRIVATE_TOOL", str(correction))
        usage = self.service.usage()
        self.assertEqual(usage["protocol_errors"], 1)
        self.assertEqual(usage["unknown_outcomes"], 0)
        self.assertEqual(usage["recorded_calls"], len(self.trial.observed) + 1)
        candidate, merged = self.calls[-2:]
        self.assertEqual(self.peer.reviews, [("reviewer", candidate[0]), ("architect_accept", candidate[0])])
        self.assertEqual(merged[0], self.service.status()["merge_sha"])
        rows = []
        lab.record(self.trial.case.root, rows, "verified", self.service, self.failures)
        self.assertEqual(rows[0]["efficiency"]["reported_tokens"], usage["token_budget"]["charged"])
        self.assertEqual(sum(r["status"] == "protocol_error" for r in rows[0]["turns"]), 1)

    def answer(self, payload):
        if payload["phase"] == "developer":
            self.dev.append(payload["task"]["feedback"])
            return self.trial.reply(payload)
        if payload["phase"] == "tester":
            self.assertNotIn(lab.DIAGNOSTICS["test_requestless"], str(payload))
        return self.peer.answer(payload)

    def check(self, repo, head, execution, *, problems=None, only=None, script=None):
        # The first developer output really accepts booleans. Inspect that exact
        # blob and request two related repairs in a single failed observation.
        self.calls.append((head, only, self.service.status()["phase"], list(self.trial.observed)))
        if b"isinstance(n, int)" in repo.read(head, "app.py"):
            problems.extend(name for name in ("test_verify_payload", "test_requestless")
                            if only is None or name in only)
            return not problems
        return True

    def before_verify(self):
        for _ in range(20):
            if self.service.status()["phase"] == "verify":
                return self.service.status()
            self.service.tick(production_checks=self.driver)
        self.fail(self.service.status())

    def test_repairs_before_first_tester_then_reviews_and_private_merge(self):
        self.assertEqual(self.drive(), "verified", self.output.getvalue())
        first, focused, rest, candidate, merged = self.calls
        self.assertNotIn("tester", first[3])
        self.assertNotIn("reviewer", rest[3])
        self.assertEqual(first[2], "verify")
        self.assertNotEqual(first[0], focused[0])
        self.assertEqual(focused[0], rest[0])
        self.assertEqual(focused[1], ["test_requestless", "test_verify_payload"])
        self.assertEqual(set(rest[1]), lab.DIAGNOSTICS.keys() - set(focused[1]))
        self.assertIsNone(candidate[1])
        self.assertIsNone(merged[1])
        self.assertNotEqual(candidate[0], merged[0])
        self.assertEqual(merged[0], self.service.status()["merge_sha"])
        self.assertEqual(self.failures, [focused[1]])
        self.assertEqual(len(self.dev), 2)
        for name in focused[1]:
            self.assertIn(lab.DIAGNOSTICS[name], self.dev[-1][-1]["detail"])
        self.assertEqual(self.trial.observed.count("tester"), 1)
        self.assertEqual(self.peer.reviews, [("reviewer", candidate[0]), ("architect_accept", candidate[0])])
        self.assertEqual(self.service.usage()["owner_actions"], {"approve": 1})
        self.assertEqual(self.service.status()["model_calls"], len(self.trial.observed))
        task = self.trial.state()["archive"][-1]
        self.assertEqual(task["repairs"], 1)
        self.assertEqual([r["failed"] for r in task["production_checks"]], [focused[1], []])
        lab.record(self.trial.case.root, [], "verified", self.service, self.failures)
        report, = read_json(self.trial.case.root / "results.json")
        self.assertEqual(report["early_checks"], task["production_checks"])

    def test_missing_or_changed_driver_cannot_dispatch_or_advance(self):
        old = self.trial.state()
        for driver in (None, replace(self.driver, script="changed"),
                       replace(self.driver, adapter_digest="f"*64),
                       replace(self.driver, witnesses=()),
                       replace(self.driver, diagnostics={**self.driver.diagnostics, "new": "Other contract"})):
            with self.assertRaisesRegex(Closed, "original production check"):
                self.service.tick(production_checks=driver)
            self.assertEqual(self.trial.state(), old)
        self.assertEqual(self.trial.observed, [])

    def test_crash_after_observation_reuses_receipt_without_dispatch_or_double_charge(self):
        before = self.before_verify()
        engine = Controller(self.engine.root, production_checks=self.driver)
        def interrupt(_):
            raise KeyboardInterrupt
        engine.store.after_receipt = interrupt
        with self.assertRaises(KeyboardInterrupt):
            engine.tick()
        pending = self.trial.state()["pending"]
        self.assertEqual(pending["kind"], "verify")
        self.assertEqual(pending["request"]["payload"]["production_checks"], self.driver.identity)
        self.service.tick(production_checks=self.driver)
        after = self.trial.state()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(after["model_calls"], before["model_calls"])
        self.assertIsNone(after["pending"])
        self.assertEqual(after["task"]["phase"], "developer")
        self.assertEqual(after["task"]["repairs"], 1)
        self.assertEqual(after["task"]["feedback"][-1]["repair_counter"], "repairs")
        self.assertIn(pending["id"], after["receipts"])

    def test_foreground_recovery_uses_the_bound_driver_and_consumes_one_receipt(self):
        before = self.before_verify()
        engine = Controller(self.engine.root, production_checks=self.driver)
        def interrupt(_):
            raise KeyboardInterrupt
        engine.store.after_receipt = interrupt
        with self.assertRaises(KeyboardInterrupt):
            engine.tick()
        stopped = self.trial.state()
        pending = stopped["pending"]
        self.assertEqual(pending["kind"], "verify")
        for replacement in (replace(self.driver, script="wrong"), replace(self.driver, adapter_digest="a"*64)):
            with patch.object(lab, "production_driver", return_value=replacement):
                self.assertIn("original controller", self.trial.invoke("retry", answer="reconcile", expected=2))
                self.assertIn("original controller", self.trial.invoke("resume", "--one", expected=2))
                self.assertEqual(self.trial.state(), stopped)
        self.assertIn("agentctl resume --one", self.trial.invoke("retry", answer="reconcile"))
        self.trial.invoke("resume", "--one", expected=2)
        after = self.trial.state()
        self.assertIsNone(after["pending"])
        self.assertIn(pending["id"], after["receipts"])
        self.assertEqual(after["phase"], "developer")
        self.assertEqual(after["model_calls"], before["model_calls"])
        self.assertEqual(len(self.calls), 1)

    def test_infrastructure_failure_spends_no_repair_or_followup_and_exposes_no_output(self):
        before = self.before_verify()
        lab.external_checks.side_effect = Closed("PRIVATE_LEAK")
        self.assertEqual(self.drive(), "hold")
        state = self.trial.state()
        self.assertEqual(state["diagnostic"]["code"], "CHECKS_UNAVAILABLE")
        self.assertEqual(state["model_calls"], before["model_calls"])
        self.assertEqual(state["task"]["repairs"], 0)
        self.assertIsNone(state["pending"])
        self.assertNotIn("PRIVATE_LEAK", str(state) + self.output.getvalue())
        self.assertNotIn("tester", self.trial.observed)

    def test_no_delegation_still_repairs_but_stops_before_merge(self):
        self.assertEqual(self.drive(replace(self.grant, allow_private_merge=False)), "hold")
        self.assertEqual(self.service.status()["status"], "NEEDS_DECISION")
        self.assertEqual(self.service.usage()["owner_actions"], {})
        self.assertIsNone(self.service.status()["merge_sha"])
        self.assertEqual(len(self.dev), 2)

    def test_stop_during_check_cannot_trigger_a_paid_repair(self):
        before = self.before_verify()
        def stop(*args, **kwargs):
            self.stop.touch()
            return self.check(*args, **kwargs)
        lab.external_checks.side_effect = stop
        self.assertEqual(self.drive(), "hold")
        self.assertEqual(self.service.status()["model_calls"], before["model_calls"])
        self.assertNotIn("tester", self.trial.observed)
        self.assertEqual(len(self.calls), 1)

    def test_unknown_duplicate_or_contradictory_outcomes_are_not_advice(self):
        for outcome, reported in [(False, []), (False, ["untrusted"]), (False, ["test_partial"]*2),
                                  (True, ["test_partial"]), (1, [])]:
            def bad(*args, problems, **kwargs):
                problems.extend(reported)
                return outcome
            driver = replace(self.driver, execute=bad)
            self.assertIsNone(driver.observe(None, "head", {"kind": "podman"}, []))
        self.assertIsNone(self.driver.observe(None, "head", {"kind": "podman"}, ["unknown"]))
        self.assertIsNone(self.driver.observe(None, "head", {"kind": "trusted-local"}, []))

    def test_diagnostics_survive_lookups_without_showing_hidden_cases_to_tester(self):
        issue = dict(phase="verify", kind="production_checks", detail="Repair the rejected case.")
        task = dict(feedback=[issue] + [dict(phase="developer", kind="context_protocol")] * 4)
        self.assertIn(issue, role_view(task, "developer")["feedback"])
        for phase in ("tester", "architect_accept", "reviewer", "challenge_review"):
            self.assertNotIn(issue, role_view(task, phase)["feedback"])
        task["head"] = "b"*40
        review = dict(phase="reviewer", kind="coverage", detail="Repair the new finding.")
        task["feedback"] = [dict(issue, head="a"*40), review, *task["feedback"][-2:]]
        self.assertEqual(role_view(task, "developer")["feedback"][0], review)

    def test_owner_can_finish_a_held_candidate_with_the_ordinary_cli(self):
        self.assertEqual(self.drive(replace(self.grant, allow_private_merge=False)), "hold")
        before = self.service.status()["model_calls"]
        self.trial.invoke("approve", answer="approve")
        self.trial.invoke("resume")
        self.assertEqual(self.service.status()["status"], "COMPLETED")
        self.assertEqual(self.service.status()["model_calls"], before)

    def test_approval_requires_passing_checks_on_the_same_production_sources(self):
        self.assertEqual(self.drive(replace(self.grant, allow_private_merge=False)), "hold")
        engine = Controller(self.engine.root)
        frozen = {edit["path"] for edit in engine.task["frozen_tests"]["edits"]}
        require_checked_sources(engine, frozen)
        for history in ([], [dict(head=engine.task["base"], failed=[])],
                        [dict(head=engine.task["head"], failed=["test_requestless"])]):
            engine.task["production_checks"] = history
            with self.assertRaisesRegex(Closed, "passing production checks"):
                require_checked_sources(engine, frozen)

    def test_dropped_baseline_never_becomes_a_production_check_or_repair(self):
        before = self.before_verify()
        engine = Controller(self.engine.root, production_checks=self.driver)
        observe = engine.verification.observe
        def omit(*args, **kwargs):
            result = observe(*args, **kwargs)
            result["junit"]["executed_identities"] = []
            return result
        with patch.object(engine.verification, "observe", side_effect=omit):
            engine.tick()
        state = self.trial.state()
        self.assertEqual(state["status"], "FAILED")
        self.assertIn("missing retained identities", state["reason"])
        self.assertEqual(state["model_calls"], before["model_calls"])
        self.assertEqual(state["task"]["repairs"], 0)
        self.assertFalse(self.calls)

    def test_terminated_verifier_is_reobservable_without_a_model_or_repair(self):
        before = self.before_verify()
        lab.external_checks.side_effect = ObservationRejected("PRIVATE", code="PROCESS_TIMEOUT")
        self.assertEqual(self.drive(), "hold")
        state = self.trial.state()
        self.assertEqual(state["diagnostic"]["code"], "CHECKS_UNAVAILABLE")
        self.assertNotIn("PRIVATE", str(state))
        binding = recovery_binding(state)
        self.assertTrue(binding)
        self.service.act("reverify", self.service.decision()["decision_hash"], binding=binding)
        lab.external_checks.side_effect = None
        lab.external_checks.return_value = True
        self.service.tick(production_checks=self.driver)
        current = self.trial.state()
        self.assertEqual(current["phase"], "tester")
        self.assertEqual(current["task"]["head"], before["head"])
        self.assertEqual(current["task"]["repairs"], 0)
        self.assertEqual(current["model_calls"], before["model_calls"])

    def test_uncertain_verification_does_not_create_a_failure_or_charge(self):
        before = self.before_verify()
        lab.external_checks.side_effect = OSError("private output")
        self.assertEqual(self.drive(), "hold")
        state = self.trial.state()
        self.assertEqual(state["pending"]["kind"], "verify")
        self.assertIsNone(recovery_binding(state))
        self.assertEqual(state["task"]["repairs"], 0)
        self.assertEqual(state["model_calls"], before["model_calls"])
        self.assertNotIn("private output", str(state))
        self.assertIn("agentctl retry", self.trial.invoke("status"))
        self.assertEqual(self.trial.state(), state)
        lab.external_checks.side_effect = self.check
        self.assertIn("agentctl resume --one", self.trial.invoke("retry", answer="reconcile"))
        self.assertEqual(self.trial.state()["pending"], state["pending"])
        self.trial.invoke("resume", "--one", expected=2)
        after = self.trial.state()
        self.assertIn(state["pending"]["id"], after["receipts"])
        self.assertIsNone(after["pending"])
        self.assertEqual(after["model_calls"], before["model_calls"])
        self.assertEqual(after["phase"], "developer")
        self.assertEqual(len(self.calls), 1)

    def test_same_production_tree_cannot_spend_a_second_repair(self):
        before = self.before_verify()
        engine = Controller(self.engine.root, production_checks=self.driver)
        tree = engine.repo.text("rev-parse", before["head"] + "^{tree}")
        engine.task["production_checks"] = [dict(head="b"*40, tree=tree,
                                                 failed=["test_requestless", "test_verify_payload"])]
        engine.store.save()
        engine.tick()
        self.assertEqual(engine.state["diagnostic"]["code"], "CHECKS_STALLED")
        self.assertEqual(engine.task["repairs"], 0)
        self.assertEqual(engine.state["model_calls"], before["model_calls"])
