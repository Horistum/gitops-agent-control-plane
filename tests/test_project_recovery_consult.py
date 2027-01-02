"""Recovered source work gets one bounded return through the chief on missing evidence."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from agent_runtime import project_consult as chief
from agent_runtime.controller import Controller
from agent_runtime.io import Closed
from agent_runtime.project_recovery import is_recovered_developer
from agent_runtime.supervisor import supervise
import test_project_coordination as fixtures


class RecoveredDeveloper(unittest.TestCase):
    def setUp(self):
        peer = self.peer = fixtures.Coordinated()
        self.addCleanup(peer.doCleanups)
        peer.setUp()
        trial = self.trial = peer.trial
        case = trial.case
        (case.product / "record_contract.py").write_text("COUNT_TYPE = int\nMAX_COUNT = 255\n")
        case.git("add", "record_contract.py")
        case.git("commit", "-qm", "Read-only input contract")
        peer.gaps = {("reviewer", 2): "Check lists.", ("architect_accept", 1): "Check None."}
        trial.invoke("run", "Return two by default. Accept only integer counts from 0 to 255.",
                     answer="run", expected=2)
        old = trial.state()
        self.assertIn("exhausted", old["reason"])
        self.original = old["task"]["frozen_tests"]["edits"]
        self.assertEqual(len(self.original), 3)
        trial.invoke("cancel", answer="cancel")
        peer.gaps.clear()
        self.requests = []
        self.enterContext(patch("agent_runtime.reasoning.Reasoning.execute", side_effect=self.answer))
        with patch("agent_runtime.project_cli.start_background", return_value=123) as launch:
            trial.invoke("recover", old["run_id"], "--correct", "Reject counts above 255",
                         "--background", answer="run")
        self.root, = launch.call_args.args

    def answer(self, payload):
        self.requests.append(deepcopy(payload))
        phase = payload["phase"]
        if phase == "chief_plan":
            self.assertEqual(payload["retrieval"]["architect_consultation"]["routes"], {"ready": "developer"})
            self.assertNotIn("private lookup summary", str(payload))
            return dict(result=dict(verdict="ready", summary="Read the declared upper bound.",
                                    requested_files=["record_contract.py#L2-L2"], risk="low"),
                        usage=dict(input_tokens=200, output_tokens=30))
        if phase != "developer":
            return self.peer.answer(payload)
        response = self.trial.reply(payload)
        result = response["result"]
        index = sum(r["phase"] == phase for r in self.requests)
        if index == 1:
            result.update(verdict="need_context", replacements=[], summary="private lookup summary",
                          requested_files=["record_contract.py#L1-L1"])
        elif index == 2:
            result.update(verdict="blocked", replacements=[], summary="Missing upper bound.",
                          findings=[dict(kind="evidence", severity="high", description="Missing count contract.")])
        else:
            edit, = result["replacements"]
            edit["content"] = edit["content"].replace("n >= 0", "0 <= n <= 255")
        return response

    def consultation(self):
        for _ in range(20):
            engine = Controller(self.root)
            state = engine.tick()
            self.assertEqual(state["status"], "RUNNING", state.get("reason"))
            if engine.task and engine.task.get("consultation"):
                self.assertEqual(engine.task["phase"], "chief_plan")
                self.assertTrue(engine.task["consultation"]["recovered_draft"])
                self.assertEqual(chief.route_options(engine.state), {"ready": "developer"})
                return engine
        self.fail("Developer could not consult the chief")

    def test_return_preserves_frozen_suite_scope_and_red_control_before_owner_gate(self):
        engine = self.consultation()
        task = engine.task
        self.assertEqual(task["repairs"], 0)
        self.assertTrue(is_recovered_developer(engine.state))
        before = deepcopy(task["memory"]["developer"])
        self.assertEqual(before["entries"][-1]["requested_sources"], ["record_contract.py#L1-L1"])
        self.assertNotIn("requested_sources", str(self.requests[-1]["memory"]))
        proof = task["supplement"]["unfixed_head"]
        self.assertNotEqual(proof, task["head"])
        state = engine.tick()
        task = engine.task
        self.assertEqual(state["status"], "RUNNING", state.get("reason"))
        self.assertEqual(task["phase"], "developer")
        self.assertTrue(is_recovered_developer(engine.state))
        self.assertEqual(task["memory"]["developer"], before)
        self.assertEqual(task["repairs"], 1)
        self.assertEqual(task["feedback"][-1]["repair_counter"], "repairs")
        self.assertFalse(chief.can_consult(engine.policy, task, "developer"))
        supervise(self.root, max_ticks=40, wait=lambda _: None)
        state = self.trial.state()
        self.assertEqual(state["status"], "NEEDS_DECISION", state.get("reason"))
        task = state["task"]
        self.assertEqual(task["resume_phase"], "merge")
        self.assertNotIn("approval", task)
        self.assertEqual(state["approval_findings"][task["id"]][0]["phase"], "developer")
        self.assertEqual(state["model_calls"], len(self.requests))
        self.assertEqual([r["phase"] for r in self.requests][-7:], [
            "developer", "developer", "chief_plan", "developer", "tester", "reviewer", "architect_accept"])
        first, retry = self.requests[-7]["retrieval"], self.requests[-4]["retrieval"]
        self.assertEqual(first["editable_regions"], retry["editable_regions"])
        self.assertEqual(first["change_review"], retry["change_review"])
        self.assertIn("above 255", retry["change_review"]["untrusted_draft"]["correction"])
        self.assertEqual(retry["context_followups_remaining"], 0)
        self.assertEqual(retry["lookup_limit"], "chief")
        self.assertIn("record_contract.py#L2-L2", self.requests[-4]["sources"])
        self.assertEqual(task["frozen_tests"]["edits"][:-1], self.original)
        self.assertEqual(task["repair_proof"]["unfixed_head"], proof)
        self.assertTrue(task["frozen_tests"]["repair_proofs"][0]["failed"])

    def test_stale_recovery_and_unaffordable_retry_stop_before_dispatch(self):
        engine = self.consultation()
        state, task = engine.state, engine.task
        count = len(self.requests)
        for fields in (dict(recovery_binding=None), dict(carried_tests={}),
                       dict(project_draft=dict(state["project_draft"], correction="changed"))):
            with self.subTest(field=next(iter(fields))), patch.dict(state, fields):
                self.assertEqual(chief.route_options(state), {})
                with self.assertRaises(Closed):
                    chief.decide(engine)
        for fields in (dict(head="a"*40), dict(repairs=1), dict(frozen_tests=None), dict(revision_hunks=["pinned"]),
                       dict(working_set=["record_contract.py"]), dict(current_regions={"spans": []}),
                       dict(supplement=dict(task["supplement"], unfixed_head=task["head"]))):
            with self.subTest(field=next(iter(fields))), patch.dict(task, fields):
                self.assertEqual(chief.route_options(state), {})
                with self.assertRaises(Closed):
                    chief.decide(engine)
        with patch.dict(task, phase="developer"):
            task.pop("consultation")
            output = task["role_results"]["developer"]
            for kind, severity in (("architecture", "medium"), ("scope", "medium"), ("correctness", "high"),
                                   ("security", "high"), ("evidence", "critical")):
                extra = dict(kind=kind, severity=severity, description="Not missing evidence.")
                blocker = dict(output, findings=[*output["findings"], extra])
                self.assertFalse(chief.request(engine, "developer", "Outside the mandate", review=blocker))
            with patch.dict(state, pending={"kind": "model"}):
                self.assertFalse(chief.request(engine, "developer", "Pending", review=output))
            with patch.dict(task, risk="high"):
                self.assertFalse(chief.request(engine, "developer", "Above ceiling", review=output))
            with patch.dict(engine.policy["limits"], repairs=0):
                self.assertFalse(chief.request(engine, "developer", "Out of repairs", review=output))
        with patch.dict(state, model_calls=16), self.assertRaises(Closed) as stopped:
            chief.decide(engine)
        self.assertEqual(stopped.exception.code, "MODEL_BUDGET_EXHAUSTED")
        ledger = engine.store.token_budget
        _, _, returning, roles = next(chief.recovery_routes(state))
        self.assertEqual(roles, ["developer", "tester", "reviewer", "architect_accept"])
        costs = chief._costs(ledger, returning, roles, 0)
        self.assertGreater(costs["developer"], ledger.estimate(chief.reserve_request(state, "developer")))
        with patch.object(ledger, "report", return_value=dict(ledger.report(), remaining=sum(costs.values()))), \
                self.assertRaises(Closed) as stopped:
            chief.decide(engine)
        self.assertEqual(stopped.exception.code, "TOKEN_BUDGET_EXHAUSTED")
        report = ledger.report()
        cap = costs["developer"] - 1
        with patch.dict(engine.policy["limits"]["tokens"]["limits"], developer=cap), \
                patch.dict(report["by_role"]["developer"], remaining=cap), \
                patch.object(ledger, "report", return_value=report), self.assertRaises(Closed) as stopped:
            chief.decide(engine)
        self.assertEqual(stopped.exception.details["role"], "developer")
        self.assertEqual(len(self.requests), count)
        self.assertEqual(task["repairs"], 0)

        # If interrupted after a durable answer, replay the identical request.
        # Consume a single production repair without dispatching the chief twice.
        def interrupt(_):
            raise KeyboardInterrupt

        engine.store.after_receipt = interrupt
        with self.assertRaises(KeyboardInterrupt):
            engine.tick()
        resumed = Controller(self.root)
        self.assertEqual(resumed.tick()["phase"], "developer")
        self.assertEqual(len(self.requests), count + 1)
        self.assertEqual(resumed.task["repairs"], 1)
        self.assertEqual(resumed.task["supplement"], task["supplement"])
