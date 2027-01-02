"""One charged correction can acquire specific read-only Git evidence."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from agent_runtime.controller import Controller
from agent_runtime.io import Closed, atomic_json
from agent_runtime.project_consult import can_consult
from agent_runtime import project_repair_reads as reads
from agent_runtime.supervisor import supervise
import test_project_severe_repair as fixtures


class RepairReads(TestCase):
    def setUp(self):
        peer = self.peer = fixtures.SevereRepair()
        self.addCleanup(peer.doCleanups)
        peer.setUp()
        peer.severity = "medium"
        self.trial = peer.trial
        self.requested = []
        settings = self.trial.project.configuration()
        settings["policy"]["limits"]["tokens"]["limits"]["developer"] = 26000
        atomic_json(self.trial.project.settings, settings)
        self.enterContext(patch("agent_runtime.reasoning.Reasoning.execute", side_effect=self.answer))

    def answer(self, payload):
        phase = payload["phase"]
        check = payload["retrieval"].get("independent_checks") or {}
        blind = phase == "architect_accept" and "reproduced" not in check
        with patch.object(self.trial, "review_bug", not blind):
            response = self.peer.answer(payload)
        result = response["result"]
        if phase == "reviewer" and result["verdict"] == "fix":
            result["findings"][-1]["kind"] = "correctness"
        if phase == "developer" and result["verdict"] == "blocked":
            result.update(summary="Need record_contract.py#L1-L1 to check the declared count type.",
                          requested_files=self.requested if payload["retrieval"].get("can_request_evidence") else [],
                          findings=[dict(kind="correctness", severity="medium", description="Boolean accepted.")])
        if phase == "tester" and check.get("cases"):
            cases = sorted(check["cases"], key=lambda c: not c.get("required_test"))
            links = result["coverage_links"] = [dict(id=c["id"], test="AC-1/"+v)
                                               for c, v in zip(cases, ("revision", "neighbor"))]
            edit, = result["edits"]
            edit["content"] += "import unittest\nclass Extra(unittest.TestCase):\n"
            for index, case in enumerate(cases[2:]):
                edit["content"] += (f"    def test_reserved_{index}(self):\n"
                                    f"        self.assertEqual(value({{'n': {index}}}), {index})\n"
                                    f"        with self.assertRaises(ValueError): value({{'n': {33+index}}})\n")
                name = edit["path"].split("/")[-1][:-3] + f".Extra:test_reserved_{index}"
                result["bindings"].append(dict(criterion_id="AC-1", test_id=name, mode="new_behavior"))
                links.append(dict(id=case["id"], test=name))
        return response

    def begin(self, *, request=True):
        if request:
            self.requested = ["record_contract.py#L1-L1"]
        with patch("agent_runtime.project_cli.start_background", return_value=123) as launch:
            self.peer.peer.invoke("run", "Return two. Accept only integer counts and reject reserved 33 and 34.",
                                  "--coordinate", "--background", answer="run")
        root, = launch.call_args.args
        self.root = root
        for _ in range(40):
            engine = Controller(root)
            state = engine.tick()
            self.assertEqual(state["status"], "RUNNING", state.get("diagnostic"))
            if engine.task and engine.task.get("repair_read"):
                return Controller(root)
            if self.trial.observed.count("developer") >= 2:
                if not request:
                    self.assertEqual(state["phase"], "chief_plan")
                    self.assertFalse(engine.task.get("repair_read"))
                    return engine
                self.fail((state["phase"], self.peer.requests[-1]["retrieval"].get("context_followups_remaining")))
        self.fail("Correction did not start")

    def test_summary_without_an_explicit_request_does_not_consume_a_return(self):
        engine = self.begin(request=False)
        self.assertEqual(engine.task["requested_files"], [])
        self.assertEqual(self.trial.observed.count("developer"), 2)

    def test_final_tool_correction_cannot_request_repair_evidence(self):
        from agent_runtime.contracts import response_schema
        from test_codex_events import rejected_search

        # Price the discarded call in addition to the normal return route.
        settings = self.trial.project.configuration()
        settings["policy"]["limits"]["model_calls"] += 1
        atomic_json(self.trial.project.settings, settings)

        def reject_once(payload):
            retrieval = payload["retrieval"]
            if retrieval.get("can_request_evidence") and not retrieval.get("final_correction"):
                self.requested = ["record_contract.py#L1-L1"]
                return rejected_search()
            return self.answer(payload)

        with patch("agent_runtime.reasoning.Reasoning.execute", side_effect=reject_once):
            engine = self.begin(request=False)
        corrected = self.peer.requests[-1]
        self.assertTrue(corrected["retrieval"]["final_correction"])
        self.assertEqual(corrected["retrieval"]["context_followups_remaining"], 0)
        self.assertNotIn("can_request_evidence", corrected["retrieval"])
        self.assertEqual(response_schema(corrected)["properties"]["requested_files"]["maxItems"], 0)
        self.assertNotIn("repair_read", engine.task)

    def test_final_ready_proposal_with_evidence_request_cannot_advance(self):
        self.peer.block_on.clear()

        def contradictory(payload):
            response = self.answer(payload)
            if payload["phase"] == "developer" and payload["retrieval"].get("can_request_evidence"):
                self.assertEqual(payload["retrieval"]["context_followups_remaining"], 0)
                self.assertEqual(response["result"]["verdict"], "ready")
                response["result"]["requested_files"] = ["record_contract.py#L1-L1"]
            return response

        with patch("agent_runtime.reasoning.Reasoning.execute", side_effect=contradictory):
            self.peer.peer.invoke("run", "Return two. Accept only integer counts and reject reserved 33 and 34.",
                                  "--coordinate", answer="run", expected=2)
        state = self.trial.state()
        self.assertEqual(state["diagnostic"]["code"], "PROVIDER_PROTOCOL_ERROR")
        self.assertEqual(state["task"]["resume_phase"], "developer")
        self.assertNotIn("repair_read", state["task"])
        self.assertEqual(self.trial.observed.count("developer"), 2)

    def test_rejected_repair_read_cannot_buy_another_return(self):
        from test_codex_events import rejected_search

        engine = self.begin()
        with patch("agent_runtime.reasoning.Reasoning.execute", side_effect=[rejected_search()]) as execute:
            stopped = engine.tick()
            self.assertEqual(execute.call_args.args[0]["retrieval"]["lookup_limit"], "repair_read")
            self.assertEqual(stopped["diagnostic"]["code"], "PROVIDER_PROTOCOL_ERROR")
            resumed = Controller.resume(self.root)
            self.assertTrue(resumed.task["repair_read"]["consumed"])
            self.assertEqual(resumed.tick()["status"], "BLOCKED_POLICY")
            execute.assert_called_once()

    def test_return_preserves_frozen_proof_and_owner_gate(self):
        engine = self.begin()
        self.assertFalse(can_consult(engine.policy, engine.task, "developer"))
        before = engine.state["model_calls"]
        engine.store.after_receipt = self._crash
        with self.assertRaises(KeyboardInterrupt):
            engine.tick()
        pending = Controller(self.root)
        self.assertEqual(pending.state["model_calls"], before + 1)
        self.assertEqual(pending.state["pending"]["kind"], "model")
        with patch("agent_runtime.reasoning.Reasoning.execute", side_effect=AssertionError("paid twice")):
            self.assertEqual(pending.tick()["phase"], "apply_developer")
        self.assertTrue(pending.task["repair_read"]["consumed"])
        self.assertEqual(pending.state["model_calls"], before + 1)
        supervise(self.root, max_ticks=50, wait=lambda _: None)
        state = self.trial.state()
        self.assertEqual(state["status"], "NEEDS_DECISION", self.trial.invoke("status"))
        self.assertEqual(state["model_calls"], len(self.peer.requests))
        self.assertNotIn("chief_plan", [p["phase"] for p in self.peer.requests])
        _, refusal, final = [p for p in self.peer.requests if p["phase"] == "developer"]
        self.assertEqual(final["retrieval"]["context_followups_remaining"], 0)
        self.assertEqual(final["retrieval"]["lookup_limit"], "repair_read")
        self.assertNotIn("can_consult", final["retrieval"])
        self.assertEqual(final["sources"]["record_contract.py#L1-L1"]["content"], "COUNT_TYPE = int\n")
        self.assertNotIn("private second line", str(final))
        self.assertEqual(final["retrieval"]["editable_regions"], refusal["retrieval"]["editable_regions"])
        self.assertEqual(final["authority"]["allowed_paths"], ["app.py"])
        task = state["task"]
        self.assertEqual(task["repairs"], 1)
        self.assertEqual(task["frozen_tests"]["edits"][0]["content"], self.trial.primary)
        self.assertEqual(task["repair_proof"]["unfixed_head"], self.trial.review_head)
        self.assertEqual(len(task["repair_proof"]["failed"]), 2)
        for role in ("reviewer", "architect_accept"):
            self.assertEqual(task["role_results"][role]["head"], task["head"])
        self.assertIn("verified Git excerpts", self.peer.peer.invoke("context", "--summary"))
        self.peer.peer.invoke("approve", answer="approve")
        done = supervise(self.root, max_ticks=8, wait=lambda _: None)
        self.assertEqual(done["status"], "COMPLETED")

    @staticmethod
    def _crash(_):
        raise KeyboardInterrupt

    def test_bad_selectors_stale_evidence_and_second_refusal_cannot_extend_route(self):
        engine = self.begin()
        task = engine.task
        key = "record_contract.py#L1-L1"
        self.assertEqual(reads._selectors(engine, [key]), [key])
        for invalid in (key, [key, key], ["Please supply " + key + "."], [None]):
            self.assertEqual(reads._selectors(engine, invalid), [])
        for bad in ("../" + key, "app.py#L1-L1", "record_contract.py#L2-L1",
                    "tests/test_base.py#L1-L3", "record_contract.py#L1-L60000", key + " " + key,
                    key + "; cat other", "missing.py#L1-L5", key + " app.py#L0-L1"):
            with self.subTest(selector=bad):
                self.assertEqual(reads._selectors(engine, [bad]), [])
        with patch.dict(engine.policy, critical_paths=["record_contract.py"]):
            self.assertEqual(reads._selectors(engine, [key]), [])
        active = task["repair_read"]
        for change in (dict(turn=task["turn"] + 1), dict(feedback=[]), dict(requested_files=[key[:-1] + "2"]),
                       dict(repair_read=dict(active, evidence="0"*64)), dict(risk="high"), dict(receipts={})):
            target = engine.state if "receipts" in change else task
            with self.subTest(field=next(iter(change))), patch.dict(target, change):
                with self.assertRaises(Closed):
                    engine.model_payload("developer", task, {})
        # No model call is possible when a later delivery role would be displaced.
        before = len(self.peer.requests)
        with patch.dict(engine.state, model_calls=engine.policy["limits"]["model_calls"] - 3):
            with self.assertRaises(Closed) as error:
                engine.model_payload("developer", task, {})
            self.assertEqual(error.exception.code, "MODEL_BUDGET_EXHAUSTED")
        ledger = engine.store.token_budget
        report = ledger.report()
        with patch.object(ledger, "report", return_value=dict(report, remaining=1)):
            with self.assertRaises(Closed) as error:
                engine.model_payload("developer", task, {})
            self.assertEqual(error.exception.code, "TOKEN_BUDGET_EXHAUSTED")
        self.assertEqual(len(self.peer.requests), before)
        original = engine.store.read_receipt(active["effect_id"])["output"]["result"]
        # Re-evaluate the offer before it was scheduled, with too little
        # usable space or an excerpt that is already completely known.
        with patch.dict(task, deepcopy(task)), patch.object(engine.store, "last_effect_id", active["effect_id"]):
            task.pop("repair_read")
            task["requested_files"] = []
            with patch("agent_runtime.project_edits.edit_context_for", return_value=({}, [], 1)):
                self.assertFalse(reads.offer(engine, original))
            with patch.object(reads, "observed_lines", return_value=True):
                self.assertFalse(reads.offer(engine, original))
            with patch.dict(task, frozen_tests=None, supplement=None, production_checks=[dict(
                    head=task["head"], failed=["test_count"])], feedback=[dict(
                    kind="production_checks", phase="verify", repair_counter="repairs",
                    repair_target="developer", head=task["head"])]):
                self.assertTrue(reads._eligible_repair(engine))
                task["production_checks"][0]["failed"] = []
                self.assertFalse(reads._eligible_repair(engine))
            self.assertTrue(reads.offer(engine, original))
        self.peer.block_on.add(3)
        outcome = engine.tick()
        self.assertEqual(outcome["status"], "FAILED")
        self.assertEqual(outcome["phase"], "await_human")
        self.assertFalse(engine.task.get("consultation"))
        self.assertNotIn("chief_plan", [p["phase"] for p in self.peer.requests])
        self.assertEqual(engine.task["repairs"], 1)
        self.assertTrue(engine.task["repair_read"]["consumed"])
