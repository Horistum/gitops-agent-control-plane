"""Severe findings require a proven correction and retain their owner gate."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from agent_runtime import project_consult as chief
from agent_runtime.contracts import response_schema
from agent_runtime.controller import Controller
from agent_runtime.io import Closed, atomic_json
from agent_runtime.project_forecast import _forecast
from agent_runtime.reasoning import provider_request
from agent_runtime.supervisor import supervise
import test_project_evidence as fixtures


class SevereRepair(TestCase):
    def setUp(self):
        peer = self.peer = fixtures.IsolatedChecks()
        self.addCleanup(peer.doCleanups)
        peer.setUp()
        self.trial = peer.trial
        self.trial.review_bug = True
        case = self.trial.case
        (case.product / "record_contract.py").write_text("COUNT_TYPE = int\n# private second line\n")
        case.git("add", "record_contract.py")
        case.git("commit", "-qm", "Read-only input contract")
        # No spare production repair after the first rejection.
        project = self.trial.project
        settings = project.configuration()
        settings["policy"]["limits"].update(repairs=1, model_calls=13)
        atomic_json(project.settings, settings)
        self.requests = []
        self.severity = "high"
        self.block_on = {2}
        self.block_review = False
        self.block_test = False
        self.enterContext(patch("agent_runtime.reasoning.Reasoning.execute", side_effect=self.answer))

    def answer(self, payload):
        self.requests.append(deepcopy(payload))
        phase = payload["phase"]
        if phase == "chief_plan":
            role = payload["retrieval"]["architect_consultation"]["issue"]["role"]
            return dict(result=dict(verdict="fix" if role == "reviewer" else "ready",
                                    summary="Use the declared count type without accepting subclasses.",
                                    requested_files=["record_contract.py#L1-L1"], risk="low"),
                        usage=dict(input_tokens=200, output_tokens=30))
        response = self.peer.answer(payload)
        result = response["result"]
        index = self.trial.observed.count(phase)
        if phase == "reviewer" and index == 1:
            result["findings"][-1].update(kind="security", severity=self.severity)
            if self.block_review:
                result["verdict"] = "blocked"
        if phase == "developer" and index in self.block_on:
            result.update(verdict="blocked", replacements=[], summary="Missing the authoritative record contract.",
                          findings=[dict(kind="security", severity=self.severity, description="Boolean accepted as count."),
                                    dict(kind="testing", severity="medium", description="The tests are frozen.")])
        if self.block_test and phase == "tester" and index == 1:
            result.update(verdict="blocked", edits=[], bindings=[], probes=[],
                          summary="Need a supported passing count type.",
                          findings=[dict(kind="evidence", severity="high", description="Control input unclear.")])
        if phase == "tester" and "supplement" in payload["retrieval"]["independent_checks"]:
            edit, = result["edits"]
            # Keep the independent guard check and reproduce the new defect
            # after a passing control on the exact rejected candidate.
            edit["content"] = edit["content"].replace("    with case.assertRaises", (
                "    case.assertIsNone(value({'n': variant == 'revision'}))\n"
                "    with case.assertRaises"))
        return response

    def begin(self):
        with patch("agent_runtime.project_cli.start_background", return_value=123) as launch:
            self.peer.invoke("run", "Return two. Accept only integer counts and reject reserved 33 and 34.",
                             "--background", answer="run")
        root, = launch.call_args.args
        return root

    def run_to_hold(self):
        root = self.begin()
        supervise(root, max_ticks=60, wait=lambda _: None)
        state = self.trial.state()
        self.assertEqual(state["model_calls"], len(self.requests))
        self.assertNotIn("merge_sha", state["task"])
        return state

    def test_supervisor_recovers_once_on_same_candidate_with_proof_and_owner_gate(self):
        state = self.run_to_hold()
        self.assertEqual(state["status"], "NEEDS_DECISION", state.get("reason"))
        task = state["task"]
        self.assertEqual(task["resume_phase"], "merge")
        self.assertEqual(state["model_calls"], 13)
        self.assertEqual([p["phase"] for p in self.requests[-7:]],
                         ["reviewer", "developer", "chief_plan", "developer", "tester", "reviewer", "architect_accept"])
        blocked, consult, retry, tester = self.requests[-6:-2]
        self.assertTrue(blocked["retrieval"]["can_consult"])
        self.assertFalse(retry["retrieval"].get("can_consult"))
        referral = consult["retrieval"]["architect_consultation"]
        self.assertTrue(referral["issue"]["resume_repair"])
        self.assertEqual(referral["issue"]["kinds"], ["security", "testing"])
        self.assertEqual(referral["routes"], {"ready": "developer"})
        self.assertEqual(response_schema(consult)["properties"]["verdict"]["enum"], ["blocked", "ready"])
        self.assertEqual(consult["retrieval"]["inventory"]["paths"], ["record_contract.py"])
        self.assertNotIn("role_results", consult["task"])
        self.assertNotIn("guard_repairs", referral["issue"])
        self.assertNotIn("retry_bytes", referral["issue"])
        self.assertIn("isinstance accepts True", consult["retrieval"]["review_gap"])
        self.assertNotIn("chief_plan", task["completed_phases"])
        self.assertEqual(retry["retrieval"]["context_followups_remaining"], 0)
        self.assertEqual(retry["retrieval"]["lookup_limit"], "chief")
        self.assertEqual(retry["sources"]["record_contract.py#L1-L1"]["content"], "COUNT_TYPE = int\n")
        self.assertNotIn("private second line", str(retry))
        self.assertEqual(retry["retrieval"]["editable_regions"], blocked["retrieval"]["editable_regions"])
        self.assertEqual(retry["authority"]["allowed_paths"], ["app.py"])
        for request in (blocked, retry):
            self.assertEqual(request["task"]["head"], self.trial.review_head)
            self.assertIn("independent tester", provider_request(request)["instructions"])
        self.assertEqual(task["repairs"], 1)
        self.assertEqual(task.get("test_repairs", 0), 0)
        self.assertEqual([r["repair_counter"] for r in task["feedback"] if "repair_counter" in r], ["repairs"])
        self.assertTrue(task["feedback"][-1]["resume_repair"])
        self.assertEqual([f["phase"] for f in state["approval_findings"]["TASK-1"]], ["reviewer", "developer"])
        self.assertEqual(tester["authority"]["test_paths"], state["policy"]["test_paths"][1:2])
        self.assertEqual(task["frozen_tests"]["edits"][0]["content"], self.trial.primary)
        self.assertEqual(task["repair_proof"]["unfixed_head"], self.trial.review_head)
        self.assertEqual(len(task["repair_proof"]["failed"]), 2)
        self.assertTrue(task["candidate_evidence"]["passed"])
        self.assertEqual(task["guard_checks"][0]["status"], "detected")
        self.assertEqual(task["role_results"]["reviewer"]["head"], task["head"])
        self.assertIn("chief_plan", self.peer.invoke("context", "--summary"))
        self.peer.invoke("approve", answer="approve")
        done = supervise(self.trial.project.root(), max_ticks=8, wait=lambda _: None)
        self.assertEqual(done["status"], "COMPLETED")
        self.assertEqual(len(self.requests), 13)

    def test_direct_critical_fix_needs_no_advice(self):
        self.severity = "critical"
        self.block_on.clear()
        state = self.run_to_hold()
        self.assertEqual(state["status"], "NEEDS_DECISION", state.get("reason"))
        self.assertFalse(state["task"].get("consultations"))
        self.assertEqual(state["approval_findings"]["TASK-1"][0]["severities"], ["critical"])
        self.assertEqual(state["task"]["repair_proof"]["unfixed_head"], self.trial.review_head)
        self.assertEqual(state["model_calls"], 11)

    def test_blocked_critical_review_can_only_request_a_proven_fix(self):
        self.block_review = True
        self.severity = "critical"
        self.block_on.clear()
        state = self.run_to_hold()
        self.assertEqual(state["status"], "NEEDS_DECISION", state.get("reason"))
        consult, = [r for r in self.requests if r["phase"] == "chief_plan"]
        self.assertEqual(consult["retrieval"]["architect_consultation"]["routes"], {"fix": "developer"})
        self.assertNotIn("guard_repairs", consult["retrieval"]["architect_consultation"]["issue"])
        self.assertTrue(state["task"]["frozen_tests"]["guard_repairs"])
        self.assertEqual(state["task"]["repair_proof"]["unfixed_head"], self.trial.review_head)
        self.assertEqual(state["task"]["repairs"], 1)

    def test_same_blocker_cannot_loop_or_count_as_completed(self):
        self.block_on.add(3)
        state = self.run_to_hold()
        self.assertEqual(state["status"], "FAILED", state.get("reason"))
        self.assertEqual(len(state["task"]["consultations"]), 1)
        self.assertEqual(state["task"]["repairs"], 1)
        self.assertEqual(self.trial.observed.count("tester"), 1)
        self.assertNotIn("approval_required", state["task"])

    def test_tester_can_only_rework_its_evidence_and_must_still_submit_the_suite(self):
        self.block_test = True
        self.block_on.clear()
        state = self.run_to_hold()
        self.assertEqual(state["status"], "NEEDS_DECISION", state.get("reason"))
        task = state["task"]
        consult, = [r for r in self.requests if r["phase"] == "chief_plan"]
        self.assertEqual(consult["retrieval"]["architect_consultation"]["routes"], {"ready": "tester"})
        self.assertEqual([r["phase"] for r in state["approval_findings"]["TASK-1"]], ["tester", "reviewer"])
        self.assertEqual((task["test_repairs"], task["repairs"]), (1, 1))
        self.assertEqual(self.trial.observed.count("tester"), 3)
        self.assertEqual(task["repair_proof"]["unfixed_head"], self.trial.review_head)
        self.assertEqual(len(task["frozen_tests"]["edits"]), 2)

    def test_only_a_live_authorized_repair_can_resume_and_replay_its_receipt(self):
        root = self.begin()
        for _ in range(25):
            engine = Controller(root)
            state = engine.tick()
            self.assertEqual(state["status"], "RUNNING", state.get("reason"))
            if engine.task and engine.task.get("consultation"):
                break
        else:
            self.fail("Did not reach developer consultation")
        task = engine.task
        self.assertEqual(chief.route_options(engine.state), {"ready": "developer"})
        for fields in (dict(head="a"*40), dict(repairs=0), dict(frozen_tests=None), dict(supplement={}),
                       dict(feedback=[]), dict(revision_hunks=["pinned"]), dict(merge_sha="a"*40),
                       dict(supplement=dict(task["supplement"], frozen_hash="changed"))):
            with self.subTest(fields=fields), patch.dict(task, fields):
                self.assertEqual(chief.route_options(engine.state), {})
        for fields in (dict(working_set=["record_contract.py"]), dict(current_regions={"spans": []}),
                       dict(supplement=dict(task["supplement"], criteria=["AC-2"]))):
            with self.subTest(fields=fields), patch.dict(task, fields), self.assertRaisesRegex(Closed, "no longer"):
                chief.decide(engine)
        with patch.dict(task, phase="developer"):
            task.pop("consultation")
            output = task["role_results"]["developer"]
            for kind in ("scope", "architecture"):
                issue = dict(kind=kind, severity="medium", description="Cannot change the planned regions.")
                blocker = dict(output, findings=[*output["findings"], issue])
                self.assertFalse(chief.request(engine, "developer", "Missing authority", review=blocker))
            with patch.dict(engine.policy["project_workflow"], autonomous_repair=None):
                self.assertFalse(chief.request(engine, "developer", "Legacy blocker", review=output))
            with patch.dict(task, risk="high"):
                self.assertFalse(chief.request(engine, "developer", "Above ceiling", review=output))
            with patch.dict(engine.state, pending={"kind": "model"}):
                self.assertFalse(chief.request(engine, "developer", "Pending", review=output))
            with patch.dict(task, phase="architect", repairs=0):
                self.assertFalse(chief.request(engine, "architect", "Planner blocked", review=output))
            with patch.dict(task, phase="tester"):
                self.assertFalse(chief.request(engine, "tester", "Source defect", review=output))
            with patch.dict(task, repairs=0, feedback=[], supplement=None):
                self.assertFalse(chief.request(engine, "developer", "Initial blocker", review=output))
        with patch.dict(engine.state, model_calls=9), self.assertRaises(Closed) as stopped:
            chief.decide(engine)
        self.assertEqual(stopped.exception.code, "MODEL_BUDGET_EXHAUSTED")
        ledger = engine.store.token_budget
        report = ledger.report()
        # A cap can fit the generic developer schema but not the mandatory
        # patch, current edit regions and task. Do not spend a chief call.
        bare = ledger.estimate(chief.reserve_request(engine.state, "developer"))
        _, _, returning, steps = next(chief.recovery_routes(engine.state))
        quote = chief._costs(ledger, returning, steps, 15000)
        settings = engine.policy["limits"]["tokens"]
        rows = _forecast(returning, ["chief_plan", *steps], report["calibrated_overhead"],
                         settings["output_reserve"], None)
        self.assertGreater(quote["developer"], bare)
        self.assertEqual(rows[1].base, quote["developer"])
        self.assertEqual(rows[1].followup, 0)
        self.assertEqual(sum(r.base for r in rows[1:]),
                         chief.replacement_reserve(ledger, engine.state, 15000, strict=True))
        with patch.dict(settings["limits"], developer=bare), \
                patch.dict(engine.state["policy"]["limits"]["tokens"]["limits"], developer=bare), \
                patch.dict(report["by_role"]["developer"], remaining=bare), \
                patch.object(ledger, "report", return_value=report):
            with self.assertRaises(Closed) as low:
                chief.decide(engine)
            self.assertEqual(low.exception.details["role"], "developer")
            self.assertEqual(low.exception.details["estimated"], quote["developer"])
            with self.assertRaisesRegex(Closed, "No chief return route"):
                chief.replacement_reserve(ledger, engine.state, 15000, strict=True)
        self.assertEqual(ledger.report(), report)
        with patch.object(ledger, "report", return_value=dict(report, remaining=1)), self.assertRaises(Closed) as low:
            chief.decide(engine)
        self.assertEqual(low.exception.code, "TOKEN_BUDGET_EXHAUSTED")
        self.assertEqual(low.exception.details["scope"], "run")
        with patch.dict(engine.policy["limits"]["tokens"]["limits"], tester=1), \
                patch.dict(report["by_role"]["tester"], remaining=1), \
                patch.object(ledger, "report", return_value=report), self.assertRaises(Closed) as low:
            chief.decide(engine)
        self.assertEqual(low.exception.details["role"], "tester")
        proxy = {"reviewer": dict(reserved=1, charged=75000)}
        quote = chief._costs(ledger, engine.state, ["reviewer", "architect_accept"], 15000, balances=proxy)
        self.assertEqual((quote["reviewer"], quote["architect_accept"]), (75000, 75000))
        self.assertEqual(len(self.requests), 8)

        def interrupted(_):
            raise KeyboardInterrupt

        engine.store.after_receipt = interrupted
        with self.assertRaises(KeyboardInterrupt):
            engine.tick()
        calls = len(self.requests)
        replay = Controller(root)
        self.assertEqual(replay.tick()["phase"], "developer")
        self.assertEqual(len(self.requests), calls)
        self.assertEqual(replay.task["repairs"], 1)
        self.assertEqual(replay.task["supplement"], task["supplement"])
