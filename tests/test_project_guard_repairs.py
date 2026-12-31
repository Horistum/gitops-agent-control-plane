"""Measure the specific supplemental regression, including its calling context."""
from copy import deepcopy
from pathlib import PurePosixPath
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from agent_runtime import project_evidence as evidence
from agent_runtime.controller import Controller
from agent_runtime.io import Closed
from agent_runtime.reasoning import provider_request
from agent_runtime.store import Store
from agent_runtime.verification import Verification
import test_project_evidence as fixtures
from test_project_guard_sites import SOURCE, sample


class GuardObligations(TestCase):
    def test_optional_return_preserves_calls_and_observed_review_allowances(self):
        charges = dict(remaining=40000, by_role=dict(
            tester=dict(reserved=1, charged=10000), reviewer=dict(reserved=1, charged=15000),
            architect_accept=dict(remaining=15000)))
        ledger = SimpleNamespace(estimate=lambda payload: 5000, report=lambda: charges)
        limits = dict(tokens=dict(limits={"architect_accept": 15000}), model_calls=10)
        engine = SimpleNamespace(state=dict(model_calls=7), policy=dict(limits=limits), task={},
                                 store=SimpleNamespace(token_budget=ledger), model_payload=lambda *_: {})
        with patch("agent_runtime.project_context.downstream_roles", return_value=["reviewer", "architect_accept"]), \
                patch("agent_runtime.reasoning.provider_request", return_value={}), \
                patch("agent_runtime.project_context.reserve_request", return_value={}):
            self.assertTrue(evidence._affordable(engine))
            for holder, fields in ((engine.state, dict(model_calls=8)), (charges, dict(remaining=39999)),
                                   (charges["by_role"]["architect_accept"], dict(remaining=14999))):
                with patch.dict(holder, fields):
                    self.assertFalse(evidence._affordable(engine))

    def test_relocated_caller_and_predicate_survive_reranking_with_the_same_trial_cap(self):
        before = b"""def check(data):
    def verify(n):
        if n < 0:
            raise ValueError()
    verify(data["first"])
    verify(data["second"])
"""
        initial = sample(before, tracked=[])
        self.assertEqual(len(initial), 3)
        pinned = [initial[0]["target"], initial[2]["target"]]
        branches = b"".join(f"    def field{i}():\n        if data['b{i}'] < 0: raise ValueError()\n".encode()
                            for i in range(10))
        calls = b"".join(f"    verify(data['n{i}'])\n".encode() for i in range(10))
        changed = before.replace(b"    def verify", branches + b"    def verify").replace(
            b"    verify(data", calls + b"    verify(data", 1)
        self.assertTrue(set(pinned).isdisjoint(r["target"] for r in sample(changed, tracked=[])))
        retained = sample(changed, tracked=pinned)
        self.assertEqual(len(retained), 8)
        locations = {row["target"]: (row["line"], row.get("call_line")) for row in retained}
        self.assertEqual([locations[key] for key in pinned], [(23, None), (23, 36)])
        self.assertEqual(retained, sample(changed, tracked=pinned))
        replaced = changed.replace(b'"second"', b'"other"')
        self.assertNotIn(pinned[1], {r["target"] for r in sample(replaced, tracked=pinned)})

    def test_identical_calls_cannot_silently_substitute_for_one_another(self):
        old = sample(SOURCE, tracked=[])
        self.assertEqual(len({r["target"] for r in old}), 3)
        # Both loop bodies contain the same call. Neither can prove a match
        # on a different blob, even though their original lines still exist.
        new = sample(SOURCE + b"# unrelated edit\n", tracked=[r["target"] for r in old])
        self.assertEqual({r["target"] for r in old} & {r["target"] for r in new}, {old[-1]["target"]})

    def test_old_failure_and_failed_supplement_control_cannot_prove_detection(self):
        old, fresh = "primary.C:test_old", "second.C:test_new"
        junit = dict(executed_identities=[old, fresh], error_identities=[], failed_identities=[])
        passed = dict(head="a", base="b", spec_hash="c", junit=junit, commands=[dict(exit_code=0)], passed=True)
        task = dict(candidate_evidence=passed, frozen_tests=dict(
            bindings=[dict(test_id=old), dict(test_id=fresh)], checks=[dict(variant="revision", test_id=fresh)]))
        result = dict(passed, passed=False, commands=[dict(exit_code=1)], junit=dict(junit, failed_identities=[old]))
        self.assertEqual(evidence.classify(task, result, module="second"), ("inconclusive", []))
        result["junit"]["failed_identities"].append(fresh)
        self.assertEqual(evidence.classify(task, result, module="second"), ("inconclusive", []))
        result["junit"]["paired_failures"] = [fresh]
        self.assertEqual(evidence.classify(task, result, module="second"), ("detected", [fresh]))

    def test_disputed_site_needs_new_evidence_or_explicit_equivalence_even_if_replaced(self):
        row = dict(target="key", path="m.py", line=3, call_line=11, receipt="earlier")
        tests = dict(bindings=[dict(test_id="old.C:t"), dict(test_id="extra.C:t")], checks=[],
                     guard_repairs=[dict(row, module="extra")])
        for checks in ([dict(row, status="survived", failed=[])], []):
            task = dict(guard_checks=checks, frozen_tests=tests)
            guard, = evidence.report(task)
            self.assertEqual(bool(guard.get("prior_location")), not checks)
            self.assertEqual(guard["repair_module"], "extra")
            self.assertNotIn("receipt", guard)
            resolved = dict(id="G1", status="equivalent", test_id="extra.C:t", reason="A later check rejects it.")
            evidence.validate_assessments(task, [resolved])
            for bad in (dict(resolved, test_id="old.C:t"), dict(resolved, status="covered"),
                        dict(resolved, reason=" "), dict(resolved, status="gap")):
                with self.assertRaises(Closed):
                    evidence.validate_assessments(task, [bad])
                raw = dict(verdict="ready", guard_assessments=[bad], findings=[], checked_probes=[])
                routed = evidence.review(task, raw, batch=True)
                self.assertEqual(routed["guard_repairs"], [row])
                self.assertEqual(routed["findings"][0]["kind"], "testing")
                self.assertNotIn("guard_repairs", raw)


class SupplementalRepair(TestCase):
    def setUp(self):
        self.peer = fixtures.IsolatedChecks()
        self.addCleanup(self.peer.doCleanups)
        self.peer.setUp()
        self.trial = self.peer.trial
        self.repeated = False
        self.enterContext(patch("agent_runtime.reasoning.Reasoning.execute", side_effect=self.answer))

    def answer(self, payload):
        response = self.peer.answer(payload)
        phase, result = payload["phase"], response["result"]
        index = self.trial.observed.count(phase)
        if self.repeated:
            if phase == "tester" and index > 1:
                edit, = result["edits"]
                edit["content"] = ("from app import value\n"
                                   "def check_revision(case, variant):\n"
                                   "    case.control(value({'n': 32}), 32)\n"
                                   "    case.assertIsNone(value({'n': -1 if variant == 'revision' else -2}))\n")
            elif phase == "reviewer" and index == 2:
                # A generic old test citation cannot waive the repeated gap.
                self.assertIn("equivalent", provider_request(payload)["instructions"])
                result["guard_assessments"][0].update(status="covered", test_id="P1", reason="Already covered.")
            return response
        if phase == "reviewer" and index == 1:
            result.update(verdict="fix", findings=[
                dict(kind="correctness", severity="medium", description="Reject counts above 54.")])
        if phase == "developer" and index == 2:
            edit, = result["replacements"]
            edit["content"] = "# moved check\n" + edit["content"].replace("n >= 0", "0 <= n <= 54")
        if phase == "tester" and index > 1:
            check = payload["retrieval"]["independent_checks"]
            self.assertEqual(check["isolate_guards"], [dict(path="app.py", line=7 if index == 2 else 8)])
            self.assertIn("isolate_guards", provider_request(payload)["instructions"])
            if index == 2:
                # The supplement reproduces and proves the production fix, but
                # is completely insensitive to removing the disputed guard.
                self.assertIn("unfixed_head", check)
                edit, = result["edits"]
                edit["content"] = ("from app import value\n"
                                   "def check_revision(case, variant):\n"
                                   "    case.control(value({'n': 54}), 54)\n"
                                   "    case.assertIsNone(value({'n': 55 if variant == 'revision' else 56}))\n")
            else:
                self.assertNotIn("unfixed_head", check)
                self.assertIn("still passed", check["supplement"])
        return response

    def test_repeated_survivor_exhausts_only_test_allowance_and_cannot_be_waived(self):
        self.repeated = True
        self.peer.start()
        out = self.peer.invoke("resume", expected=2)
        self.assertIn("independent test repair budget is exhausted", out)
        state = self.trial.state()
        task = state["task"]
        self.assertEqual((task["repairs"], task["test_repairs"]), (0, 2))
        self.assertEqual(task["guard_checks"][0]["status"], "survived")
        self.assertEqual(self.trial.observed.count("developer"), 1)
        self.assertEqual(self.trial.observed.count("tester"), 3)
        self.assertEqual(self.trial.observed.count("reviewer"), 2)
        self.assertFalse(task.get("consultations"))
        self.assertNotIn("approval", task)
        self.assertNotIn("merge_sha", task)

    def supplemental_trial(self):
        engine = self.peer.start()
        for _ in range(15):
            engine.tick()
            if "guard_checks" in engine.task and engine.task["frozen_tests"].get("guard_repairs"):
                break
        else:
            self.fail(engine.state.get("reason", "No supplemental guard trial"))
        return engine

    def test_retry_that_fits_only_the_request_floor_preserves_evidence_and_reviews(self):
        from agent_runtime.project_context import downstream_roles, reserve_request
        engine = self.supplemental_trial()
        before = deepcopy(engine.task)
        affordable = evidence._affordable
        ledger = engine.store.token_budget
        report = ledger.report()

        def exact_floor(projected):
            state = projected.state
            roles = ["tester", *downstream_roles(state, "tester")]
            floor = sum(ledger.estimate(reserve_request(state, role)) for role in roles)
            # The next packet also carries changed code and a complete diff.
            with patch.object(ledger, "report", return_value=dict(report, remaining=floor)):
                return affordable(projected)

        with patch.object(evidence, "_affordable", side_effect=exact_floor) as price, \
                patch.object(Controller, "dispatch_model", side_effect=AssertionError("unexpected dispatch")):
            self.assertEqual(engine.tick()["phase"], "reviewer")
        price.assert_called_once()
        self.assertEqual(ledger.report(), report)
        self.assertEqual(engine.task["guard_checks"][0]["status"], "survived")
        for key in ("test_repairs", "candidate_evidence", "frozen_tests", "feedback", "supplement"):
            self.assertEqual(engine.task.get(key), before.get(key))

    def test_mixed_repair_replays_missed_trial_and_returns_directly_to_tester_once(self):
        engine = self.supplemental_trial()
        frozen = deepcopy(engine.task["frozen_tests"])
        self.assertEqual(len(frozen["repair_proofs"]), 1)
        self.assertEqual(len(frozen["edits"]), 2)
        calls = engine.state["model_calls"]

        def crash(_):
            raise KeyboardInterrupt

        engine.store.after_receipt = crash
        with self.assertRaises(KeyboardInterrupt):
            engine.tick()
        pending = Store(self.peer.root).state["pending"]
        self.assertEqual(pending["kind"], "guard-check")
        replay = Controller(self.peer.root)
        with patch.object(Verification, "observe", side_effect=AssertionError("trial executed twice")):
            self.assertEqual(replay.tick()["phase"], "tester")
        self.assertEqual(replay.state["model_calls"], calls)
        self.assertEqual(replay.task["supplement"]["guard_repairs"][0]["receipt"], pending["id"])
        self.assertEqual(replay.task["frozen_tests"], frozen)
        self.assertNotIn("candidate_evidence", replay.task)
        self.assertIn("NEEDS_DECISION", self.peer.invoke("resume", expected=2))
        end = Controller(self.peer.root)
        task = end.task
        self.assertEqual([task["repairs"], task["test_repairs"]], [1, 1])
        self.assertEqual(self.trial.observed.count("developer"), 2)
        self.assertEqual(self.trial.observed.count("tester"), 3)
        self.assertEqual(self.peer.observed, [("reviewer", "survived"), ("reviewer", "detected"),
                                              ("architect_accept", "detected")])
        self.assertEqual(task["frozen_tests"]["repair_proofs"], frozen["repair_proofs"])
        self.assertEqual(task["frozen_tests"]["edits"][:2], frozen["edits"])
        module = PurePosixPath(end.policy["test_paths"][2]).stem
        row, = task["guard_checks"]
        self.assertEqual([t.partition(".")[0] for t in row["failed"]], [module] * 2)
        self.assertEqual(row["target"], frozen["guard_repairs"][0]["target"])
        self.assertNotIn("merge_sha", task)
        evidence.require(end)
        with patch.dict(task["frozen_tests"], guard_repairs=frozen["guard_repairs"]), self.assertRaises(Closed):
            evidence.require(end)
