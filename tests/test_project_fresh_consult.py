"""One evidence-only return on untouched project sources. No trial runner involved."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from agent_runtime import project_consult as chief
from agent_runtime.controller import Controller
from agent_runtime.io import Closed
from agent_runtime.supervisor import supervise
from control_plane_core import fingerprint
import test_project_coordination as fixtures


class FreshDeveloper(unittest.TestCase):
    def setUp(self):
        peer = self.peer = fixtures.Coordinated()
        self.addCleanup(peer.doCleanups)
        peer.setUp()
        peer.gaps.clear()
        trial = self.trial = peer.trial
        trial.review_gap = False
        case = trial.case
        for n in range(1, 7):
            (case.product / f"storage_{n}.py").write_text(f"COUNTER_{n} = {n}\n")
        case.git("add", "storage_*.py")
        case.git("commit", "-qm", "Read-only input contracts")
        self.requests = []
        self.reads = ["storage_6.py"]
        self.findings = [dict(kind="evidence", severity="high", description=text) for text in
                         ("Missing field declarations.", "Missing storage_6 compatibility examples.")]
        self.block_again = False
        self.bad_anchor = False
        self.enterContext(patch("agent_runtime.reasoning.Reasoning.execute", side_effect=self.answer))
        with patch("agent_runtime.project_cli.start_background", return_value=123) as launch:
            trial.invoke(*peer.args, "--background", answer="run")
        self.root, = launch.call_args.args

    def answer(self, payload):
        self.requests.append(deepcopy(payload))
        phase = payload["phase"]
        index = sum(r["phase"] == phase for r in self.requests)
        if self.bad_anchor and phase == "architect" and index >= 4:
            original = "missing line" if index == 4 else "    return 1"
            result = dict(verdict="ready", working_set=["app.py"], steps=["Replace the default."],
                          anchors=[dict(path="app.py", original=original)], requested_files=[],
                          requested_searches=[], requested_facts=[], summary="Ready", risk="low",
                          findings=[], acceptance_evidence=[], data_boundary="stored")
            return dict(result=result, usage=dict(input_tokens=500, output_tokens=100))
        if (phase == "architect" and index <= 4) or (phase == "test_design" and index == 1):
            request = index if phase == "architect" else 5
            extra = dict(working_set=[], steps=[], anchors=[]) if phase == "architect" else dict(scenarios=[])
            result = dict(verdict="need_context", requested_files=[f"storage_{request}.py"],
                          requested_searches=["value"] if index == 4 else [], requested_facts=[],
                          summary="Read contract", risk="low", findings=[], acceptance_evidence=[],
                          data_boundary="stored", **extra)
            return dict(result=result, usage=dict(input_tokens=500, output_tokens=100))
        if phase == "chief_plan":
            return dict(result=dict(verdict="ready", summary="Read the remaining declaration.",
                                    requested_files=self.reads, risk="low"),
                        usage=dict(input_tokens=200, output_tokens=30))
        if phase == "developer":
            response = self.trial.reply(payload)
            if index == 1 or self.block_again:
                response["result"].update(verdict="blocked", replacements=[], summary="Missing declarations.",
                                          findings=deepcopy(self.findings))
            return response
        return self.peer.answer(payload)

    def consultation(self):
        for _ in range(24):
            engine = Controller(self.root)
            state = engine.tick()
            self.assertEqual(state["status"], "RUNNING", state.get("reason"))
            if engine.task and engine.task.get("consultation"):
                self.assertEqual([r["phase"] for r in self.requests],
                                 ["discovery"] + ["architect"]*5 + ["test_design"]*2 + ["developer"])
                self.assertEqual(engine.task["phase"], "chief_plan")
                self.assertTrue(engine.task["consultation"]["fresh_evidence"])
                self.assertEqual(chief.route_options(engine.state), {"ready": "developer"})
                return engine
        self.fail("Developer could not consult the chief")

    def test_rejected_chief_guided_return_cannot_repeat_on_resume(self):
        from test_codex_events import rejected_search

        engine = self.consultation()
        self.assertEqual(engine.tick()["phase"], "developer")
        with patch("agent_runtime.reasoning.Reasoning.execute", side_effect=[rejected_search()]) as execute:
            stopped = engine.tick()
            self.assertEqual(execute.call_args.args[0]["retrieval"]["lookup_limit"], "chief")
            self.assertEqual(stopped["diagnostic"]["code"], "PROVIDER_PROTOCOL_ERROR")
            resumed = Controller.resume(self.root)
            self.assertEqual(resumed.task["repairs"], 1)
            self.assertEqual(resumed.tick()["status"], "BLOCKED_POLICY")
            execute.assert_called_once()

    def test_ninth_call_evidence_stop_reaches_verified_candidate_without_restart(self):
        engine = self.consultation()
        initial = deepcopy(engine.state["approval_findings"])
        self.assertEqual(initial[engine.task["id"]][0]["findings_hash"], fingerprint(self.findings))
        supervise(self.root, max_ticks=40, wait=lambda _: None)
        state = self.trial.state()
        self.assertEqual(state["status"], "NEEDS_DECISION", state.get("reason"))
        task = state["task"]
        self.assertEqual(task["resume_phase"], "merge")
        self.assertEqual(task["repairs"], 1)
        self.assertEqual(task.get("test_repairs", 0), 0)
        self.assertEqual(state["approval_findings"], initial)
        self.assertTrue(task["candidate_evidence"]["passed"])
        self.assertTrue(task["independent_baseline"]["junit"]["failed_identities"])
        self.assertEqual(state["model_calls"], 14)
        self.assertEqual([r["phase"] for r in self.requests[9:]],
                         ["chief_plan", "developer", "tester", "reviewer", "architect_accept"])
        blocked, consult, retry = self.requests[8:11]
        self.assertEqual(consult["retrieval"]["architect_consultation"]["routes"], {"ready": "developer"})
        self.assertIn("storage_6.py", consult["retrieval"]["inventory"]["paths"])
        self.assertEqual(retry["retrieval"]["editable_regions"], blocked["retrieval"]["editable_regions"])
        self.assertEqual(retry["retrieval"]["context_followups_remaining"], 0)
        self.assertEqual(retry["retrieval"]["lookup_limit"], "chief")
        self.assertEqual(retry["sources"]["storage_6.py"]["content"], "COUNTER_6 = 6\n")
        self.assertFalse(task.get("approval"))
        self.trial.invoke("approve", answer="approve")
        self.trial.invoke("resume")
        self.assertEqual(self.trial.state()["status"], "COMPLETED")
        self.assertEqual(len(self.requests), 14)

    def test_stale_evidence_wrong_head_or_different_blocker_cannot_trigger_a_return(self):
        engine = self.consultation()
        state, task = engine.state, engine.task
        for changes in (dict(working_set=["storage_6.py"]), dict(current_regions=dict(spans=[])),
                        dict(head="a"*40), dict(attempt=2), dict(critical=True), dict(risk="high"),
                        dict(supplement={"criteria": ["AC-1"]}), dict(frozen_tests={"edits": [{}]}),
                        dict(repairs=1), dict(consultations=[dict(role="developer")]),
                        dict(revision_hunks=["pinned"]), dict(proposal={"edits": [{}]})):
            with self.subTest(field=next(iter(changes))), patch.dict(task, changes):
                self.assertEqual(chief.route_options(state), {})
                with self.assertRaises(Closed):
                    chief.decide(engine)
        for changes in (dict(project_draft={"head": task["head"]}), dict(approval_findings={}),
                        dict(receipts={}), dict(base="a"*40)):
            with self.subTest(field=next(iter(changes))), patch.dict(state, changes):
                with self.assertRaises(Closed):
                    chief.decide(engine)
        result = task["role_results"]["developer"]
        with patch.dict(result, summary="Changed after the fact."), self.assertRaisesRegex(Closed, "receipt"):
            chief.decide(engine)
        with patch.dict(task, phase="developer"):
            task.pop("consultation")
            for kind, severity in (("architecture", "medium"), ("scope", "low"), ("correctness", "high"),
                                   ("security", "high"), ("testing", "medium"), ("evidence", "critical")):
                extra = dict(kind=kind, severity=severity, description="Not missing evidence.")
                blocker = dict(result, findings=[*result["findings"], extra])
                with self.subTest(kind=kind):
                    self.assertFalse(chief.request(engine, "developer", "Unrelated blocker", review=blocker))
            with patch.dict(state, pending={"kind": "model"}):
                self.assertFalse(chief.request(engine, "developer", "Pending", review=result))
            with patch.dict(engine.policy["limits"], repairs=0):
                self.assertFalse(chief.request(engine, "developer", "Out of repairs", review=result))
            self.assertFalse(chief.request(engine, "developer", "Source proposal", review=dict(result, replacements=[{}])))
        self.assertEqual(len(self.requests), 9)

    def test_mixed_severe_refusal_stays_with_owner(self):
        self.findings[1]["kind"] = "security"
        supervise(self.root, max_ticks=40, wait=lambda _: None)
        state = self.trial.state()
        self.assertEqual(state["status"], "FAILED")
        self.assertEqual(state["task"]["resume_phase"], "developer")
        self.assertEqual(state["model_calls"], 9)
        self.assertEqual(len(self.requests), 9)
        self.assertFalse(state["task"].get("consultation"))

    def test_planning_anchor_stays_charged_and_never_grants_a_third_repair(self):
        self.bad_anchor = True
        engine = self.consultation()
        self.assertEqual(engine.task["repairs"], 1)
        state = engine.tick()
        self.assertEqual(state["phase"], "developer", state.get("reason"))
        self.assertEqual(engine.task["repairs"], 2)
        self.assertEqual([row["kind"] for row in engine.task["feedback"]], ["anchor", "chief_guidance"])
        self.assertFalse(chief.can_consult(engine.policy, engine.task, "developer"))
        self.assertEqual(engine.tick()["phase"], "apply_developer")
        self.assertEqual(self.requests[-1]["retrieval"]["context_followups_remaining"], 0)

    def test_identical_git_lines_are_not_new_evidence(self):
        engine = self.consultation()
        issue = engine.task["consultation"]
        self.assertFalse(chief.project_fresh.new_evidence(engine, issue, []))
        self.assertFalse(chief.project_fresh.new_evidence(engine, issue, ["app.py"]))
        self.assertTrue(chief.project_fresh.new_evidence(engine, issue, ["app.py", "storage_6.py#L1-L1"]))
        self.reads = ["app.py#L1-L1"]
        state = engine.tick()
        self.assertEqual(state["status"], "FAILED")
        self.assertIn("no new evidence", state["reason"])
        self.assertEqual(state["model_calls"], 10)
        self.assertEqual(engine.task["repairs"], 0)
        self.assertIsNone(engine.task["consultations"][0]["target"])

    def test_second_blocker_keeps_both_severe_records_and_stops_once(self):
        self.block_again = True
        supervise(self.root, max_ticks=40, wait=lambda _: None)
        state = self.trial.state()
        self.assertEqual(state["status"], "FAILED")
        self.assertEqual(state["model_calls"], 11)
        self.assertEqual(state["task"]["repairs"], 1)
        self.assertEqual(len(state["task"]["consultations"]), 1)
        self.assertEqual(len(state["approval_findings"]["TASK-1"]), 2)
        self.assertEqual(state["task"]["head"], state["base"])

    def test_full_route_and_measured_role_cost_protected_before_consultation(self):
        from agent_runtime.project_forecast import _scenarios

        engine = self.consultation()
        state, ledger = engine.state, engine.store.token_budget
        with patch.dict(state, model_calls=16), self.assertRaises(Closed) as stopped:
            chief.decide(engine)
        self.assertEqual(stopped.exception.code, "MODEL_BUDGET_EXHAUSTED")
        _, _, returning, roles = next(chief.recovery_routes(state))
        self.assertEqual(roles, ["developer", "tester", "reviewer", "architect_accept"])
        costs = chief._costs(ledger, returning, roles, 0)
        report = ledger.report()
        developer = report["by_role"]["developer"]
        measured = costs["developer"] + 20_000
        with patch.object(ledger, "report", return_value=report), patch.dict(developer, charged=measured):
            measured_costs = chief._costs(ledger, returning, roles, 0)
            self.assertEqual(measured_costs["developer"], measured)
            total = sum(measured_costs.values())
            self.assertEqual(chief.replacement_reserve(ledger, state, 10_000, strict=True), total)
            settings = engine.policy["limits"]["tokens"]
            _, rows = _scenarios(state, [], report["calibrated_overhead"], settings["output_reserve"], None, report)[0]
            self.assertEqual(rows[1].base, measured)
            self.assertEqual(rows[1].followup, 0)
            self.assertEqual(sum(r.base for r in rows[1:]), total)
            with patch.dict(report, remaining=total), self.assertRaises(Closed) as stopped:
                chief.decide(engine)
            self.assertEqual(stopped.exception.code, "TOKEN_BUDGET_EXHAUSTED")
            self.assertEqual(stopped.exception.details["scope"], "run")
            self.assertEqual(stopped.exception.details["delivery_reserve"], total)
            with patch.dict(settings["limits"], developer=measured-1), patch.dict(developer, remaining=measured-1), \
                    self.assertRaises(Closed) as stopped:
                chief.decide(engine)
            self.assertEqual(stopped.exception.details["role"], "developer")
        self.assertEqual(engine.task["repairs"], 0)
        self.assertEqual(len(self.requests), 9)

    def test_receipt_replay_charges_only_one_return(self):
        engine = self.consultation()
        def interrupt(_):
            raise KeyboardInterrupt

        engine.store.after_receipt = interrupt
        with self.assertRaises(KeyboardInterrupt):
            engine.tick()
        self.assertEqual(len(self.requests), 10)
        resumed = Controller(self.root)
        state = resumed.tick()
        self.assertEqual(state["phase"], "developer", state.get("reason"))
        self.assertEqual(len(self.requests), 10)
        self.assertEqual(state["model_calls"], 10)
        self.assertEqual(resumed.task["repairs"], 1)
        self.assertEqual(resumed.task["requested_files"], self.reads)
        self.assertFalse(chief.can_consult(resumed.policy, resumed.task, "developer"))
