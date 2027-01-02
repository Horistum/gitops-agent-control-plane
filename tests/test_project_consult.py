"""CLI and durable recovery tests for chief architect intervention."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from agent_runtime import project_consult
from agent_runtime.contracts import response_schema
from agent_runtime.controller import Controller
from agent_runtime.io import Closed, Unavailable
from agent_runtime.project_context import project_seeds
from agent_runtime.recovery import pending_model_frame
from agent_runtime.reasoning import provider_request
from agent_runtime.store import Store
from agent_runtime.supervisor import supervise
import test_project_checks as fixtures


class Consultations(TestCase):
    def setUp(self):
        case = self.trial = fixtures.ProjectChecks()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.requests = []
        self.call = case.invoke
        self.result = "ready"
        self.role = "tester"
        self.repeat = False
        self.risk = "low"
        self.paths = ["app.py"]
        self.crash = False
        self.stall = False

    def reply(self, payload):
        self.requests.append(deepcopy(payload))
        phase = payload["phase"]
        if "architect_consultation" in payload["retrieval"]:
            self.assertEqual(phase, "chief_plan")
            if self.crash:
                raise Unavailable("Uncertain transport")
            return dict(result=dict(verdict=self.result, summary="Resolve using the stored input contract.",
                                    requested_files=self.paths, risk=self.risk),
                        usage=dict(input_tokens=200, output_tokens=30))
        if phase == "architect" and self.consults() and not payload["task"].get("search_results"):
            # Ask the offline peer to repeat its first search on the replanned scope.
            payload = dict(payload, task=dict(payload["task"], turn=0))
        answer = self.trial.reply(payload)
        if phase == self.role and (self.repeat or not self.consults()):
            if self.stall:
                answer["result"].update(verdict="need_context", requested_files=["app.py"])
            else:
                answer["result"].update(verdict="blocked", summary="How should boolean inputs be classified?")
        return answer

    def consults(self):
        return [r for r in self.requests if "architect_consultation" in r["retrieval"]]

    def start(self):
        self.trial.records(review_bug=self.role == "reviewer" and self.result != "test",
                           review_gap=self.role == "reviewer" and self.result == "test")
        self.enterContext(patch("agent_runtime.reasoning.Reasoning.execute", side_effect=self.reply))
        return self.call(*self.trial.args, answer="run", expected=2)

    def test_tester_seeks_advice_without_a_manual_step_or_a_gate_waiver(self):
        self.assertIn("NEEDS_DECISION", self.start())
        chief, = self.consults()
        self.assertIn("chief architect", provider_request(chief)["instructions"])
        self.assertNotIn("edits", response_schema(chief)["properties"])
        self.assertNotIn("role_results", chief["task"])
        self.assertLessEqual(sum(len(s.get("content", "").encode()) for s in chief["sources"].values()),
                             project_consult.CONSULT_BYTES)
        tester, retry = [r for r in self.requests if r["phase"] == "tester"]
        self.assertTrue(tester["retrieval"]["can_consult"])
        self.assertFalse(retry["retrieval"].get("can_consult"))
        self.assertEqual(retry["task"]["feedback"][-1]["kind"], "chief_guidance")
        self.assertIn("app.py", retry["sources"])
        task = self.trial.state()["task"]
        self.assertNotIn("chief_plan", task["completed_phases"])
        self.assertIn("reviewer", task["completed_phases"])
        self.assertTrue(task["candidate_evidence"]["passed"])
        self.assertNotIn("merge_sha", task)
        self.assertIn("Chief decision", self.call("diff"))
        self.assertIn("Chief decisions", self.call("status"))
        self.assertIn("chief_plan", self.call("context", "--summary"))
        self.call("approve", answer="approve")
        self.call("resume")
        self.assertEqual(self.trial.state()["status"], "COMPLETED")
        self.assertEqual(self.trial.state()["model_calls"], len(self.requests))

    def test_review_blocker_reopens_work_and_requires_real_red_and_green_evidence(self):
        self.role, self.result = "reviewer", "fix"
        self.assertIn("NEEDS_DECISION", self.start())
        task = self.trial.state()["task"]
        self.assertEqual(task["repair_proof"]["unfixed_head"], self.trial.review_head)
        self.assertEqual(task["consultations"][0]["target"], "developer")
        self.assertEqual(self.trial.observed.count("reviewer"), 2)
        self.assertEqual(self.trial.observed.count("tester"), 2)
        self.assertEqual(task["role_results"]["reviewer"]["head"], task["head"])
        self.assertTrue(task["candidate_evidence"]["passed"])

    def test_cannot_dismiss_a_blocking_finding_by_repeating_review(self):
        self.role = "reviewer"
        out = self.start()
        self.assertNotIn("NEEDS_DECISION", out)
        consult = self.consults()[0]["retrieval"]["architect_consultation"]
        self.assertNotIn("ready", consult["routes"])
        self.assertNotIn("test", consult["routes"])
        self.assertIn("isinstance accepts True", str(consult["issue"]["findings"]))
        self.assertEqual(self.trial.observed.count("reviewer"), 1)
        self.assertFalse(self.trial.state()["task"].get("approval_required"))

    def test_blocked_coverage_gets_a_new_independent_check_before_a_source_repair(self):
        self.role, self.result = "reviewer", "test"
        self.assertIn("NEEDS_DECISION", self.start())
        self.assertEqual(self.consults()[0]["retrieval"]["architect_consultation"]["routes"], {"test": "tester"})
        observed = self.trial.observed
        review = observed.index("reviewer")
        self.assertLess(observed.index("tester", review), observed.index("developer", review))
        self.assertTrue(self.trial.state()["task"]["candidate_evidence"]["passed"])

        self.assertIn("chief_plan", self.call("context", "--summary"))
        self.assertIn("recorded test", self.call("context", "--role", "chief_plan"))

    def test_background_supervisor_recovers_a_tester_and_waits_only_for_owner_approval(self):
        self.trial.records()
        self.enterContext(patch("agent_runtime.reasoning.Reasoning.execute", side_effect=self.reply))
        # Keep the peer and verification runner in this process. Use the actual
        # supervisor lock, project binding, controller, health and idle logic.
        with patch("agent_runtime.project_cli.start_background", return_value=123) as launch:
            self.call(*self.trial.args, "--background", answer="run")
        root, = launch.call_args.args
        waits = []
        held = supervise(root, max_ticks=40, wait=waits.append)
        self.assertEqual(held["status"], "NEEDS_DECISION")
        self.assertGreater(len(waits), 1)
        self.assertEqual(len(self.consults()), 1)
        before = len(self.requests)
        self.assertEqual(self.trial.state()["task"]["resume_phase"], "merge")
        self.call("approve", answer="approve")
        done = supervise(root, max_ticks=10, wait=waits.append)
        self.assertEqual(done["status"], "COMPLETED")
        self.assertEqual(len(self.requests), before)
        self.assertNotIn("boolean inputs", (root / "health.json").read_text())

    def test_replanning_repeats_planning_and_test_design_before_development(self):
        self.role, self.result = "developer", "replan"
        self.assertIn("NEEDS_DECISION", self.start())
        delivered = self.trial.observed
        first = delivered.index("developer")
        self.assertEqual(delivered[first + 1:first + 5], ["architect", "architect", "test_design", "developer"])
        self.assertEqual(self.trial.state()["task"]["consultations"][0]["target"], "architect")

    def test_returning_planner_sees_both_owner_anchors_and_chief_reads(self):
        self.role, self.paths = "architect", ["tests/test_base.py"]
        self.assertIn("NEEDS_DECISION", self.start())
        chief, = self.consults()
        retry = self.requests[self.requests.index(chief) + 1]
        self.assertEqual(retry["phase"], "architect")
        self.assertFalse(retry["memory"])
        self.assertFalse(retry["retrieval"].get("can_consult"))
        for path in ["app.py", *self.paths]:
            self.assertIn(path, retry["sources"])
            self.assertEqual(retry["sources"][path]["content"],
                             (self.trial.case.product / path).read_text())
        self.assertEqual(retry["authority"]["allowed_paths"], ["app.py"])
        task = self.trial.state()["task"]
        self.assertEqual(task["working_set"], ["app.py"])
        self.assertEqual(task["repairs"], 1)

    def test_referral_seeds_preserve_explicit_ranges_and_require_a_current_decision(self):
        policy = dict(allowed_paths=["app.py", "lib/**", "data.py", "private.py"],
                      protected_paths=["private.py"], test_paths=["tests/test_case.py"],
                      limits={"context_bytes": 60_000}, project_workflow={"delivery_economy": "v1"})
        referral = dict(turn=4, head="a" * 40, target="architect")
        task = dict(turn=4, head="a" * 40, consultations=[referral], requested_files=["data.py#L1-L5"])

        def seeds():
            return project_seeds(policy, task, "architect", {}, [])[0]

        self.assertEqual(seeds(), ["app.py"])
        for key, changed in (("turn", 3), ("head", "b" * 40), ("target", "developer")):
            with patch.dict(referral, {key: changed}):
                self.assertEqual(seeds(), [])
        policy["project_workflow"].clear()
        self.assertEqual(seeds(), [])

    def test_severe_planner_finding_stops_before_consultation_and_verification(self):
        self.role = "architect"
        original = self.trial.reply

        def severe(payload):
            answer = original(payload)
            if payload["phase"] == "architect":
                answer["result"].update(requested_files=[], requested_searches=[], findings=[
                    dict(severity="high", kind="scope", description="Plan would need forbidden paths.")])
            return answer

        with patch.object(self.trial, "reply", side_effect=severe):
            out = self.start()
        self.assertIn("PLANNING_BLOCKED", out)
        self.assertIn("requires owner review", out)
        self.assertNotIn("VERIFICATION_FAILED", out)
        self.assertEqual(self.consults(), [])
        state = self.trial.state()
        self.assertEqual(state["status"], "FAILED")
        self.assertEqual(state["task"]["resume_phase"], "architect")
        self.assertEqual(state["task"]["repairs"], 0)
        self.assertEqual(state["approval_findings"]["TASK-1"][0]["severities"], ["high"])
        self.assertIn("agentctl context --role architect", state["diagnostic"]["next_steps"][0])
        self.assertEqual(self.trial.observed, ["discovery", "architect"])

    def test_chief_declining_a_plan_reports_the_actual_hold(self):
        self.role, self.result = "architect", "blocked"
        self.assertIn("PLANNING_BLOCKED", self.start())
        self.assertEqual(len(self.consults()), 1)
        self.assertEqual(self.trial.state()["task"]["resume_phase"], "architect")
        self.assertNotIn("test_design", self.trial.observed)

    def test_same_role_cannot_loop(self):
        self.repeat = True
        self.assertIn("FAILED", self.start())
        self.assertEqual(len(self.consults()), 1)
        self.assertEqual(self.trial.state()["task"]["repairs"], 1)
        self.assertNotIn("reviewer", self.trial.observed)

    def test_authority_and_risk_are_not_delegated(self):
        self.risk = "high"
        self.assertIn("RISK_CEILING", self.start())
        self.assertEqual(len(self.consults()), 1)
        self.assertNotIn("reviewer", self.trial.observed)

    def test_chief_refusal_is_terminal_until_owner_intervenes(self):
        self.role, self.result = "developer", "blocked"
        self.assertIn("FAILED", self.start())
        self.assertNotIn("tester", self.trial.observed)
        self.assertEqual(self.trial.state()["task"]["consultations"][0]["target"], None)

    def test_bad_path_does_not_expand_authority(self):
        self.paths = ["../outside.py"]
        self.assertIn("BLOCKED_POLICY", self.start())
        self.assertNotIn("reviewer", self.trial.observed)

    def test_stalled_reads_can_be_resolved_without_extending_lookup_loop(self):
        self.role, self.stall = "developer", True
        self.assertIn("NEEDS_DECISION", self.start())
        issue = self.consults()[0]["retrieval"]["architect_consultation"]["issue"]
        self.assertEqual(issue["kind"], "stalled")
        self.assertIn("Validate saved counts", issue["last_question"])
        self.assertEqual(self.trial.state()["task"]["repairs"], 1)

    def test_uncertain_chief_result_requires_named_recovery_and_never_redispatches_itself(self):
        self.crash = True
        self.assertIn("MODEL_OUTCOME_UNKNOWN", self.start())
        state = self.trial.state()
        self.assertEqual(state["task"]["resume_phase"], "chief_plan")
        pending_model_frame(state, state["pending"]["id"])
        engine = Controller(self.trial.project.root())
        engine.tick()
        self.assertEqual(state["model_calls"], engine.state["model_calls"])
        self.assertEqual(len(self.consults()), 1)
        # Reconstruct a crash after a durable receipt but before the task save.
        self.crash = False
        from agent_runtime.io import atomic_json
        from control_plane_core import fingerprint
        pending = state["pending"]
        output = self.reply(pending["request"]["payload"])
        output["result"].update(requested_searches=[], requested_facts=[])
        atomic_json(engine.root / "receipts" / (pending["id"] + ".json"),
                    dict(request=pending["request"], output=output, output_hash=fingerprint(output)))
        engine.reconcile_model(pending["id"])
        engine.store.save()
        dispatches = len(self.requests)
        engine.tick()
        self.assertEqual(engine.task["phase"], "tester", engine.state.get("reason"))
        self.assertEqual(len(self.requests), dispatches)
        self.assertEqual(state["model_calls"], engine.state["model_calls"])
        self.assertIsNone(Store(engine.root).state["pending"])
        self.assertIn("NEEDS_DECISION", self.call("resume", expected=2))

    def test_no_spare_allowance_does_not_start_a_chief_dispatch(self):
        self.crash = True
        self.start()
        engine = Controller(self.trial.project.root())
        engine.state["pending"] = None
        engine.task["phase"] = "chief_plan"
        engine.state["model_calls"] = engine.policy["limits"]["model_calls"] - 1
        with self.assertRaises(Closed) as error:
            project_consult.decide(engine)
        self.assertEqual(error.exception.code, "MODEL_BUDGET_EXHAUSTED")
        self.assertEqual(len(self.consults()), 1)
