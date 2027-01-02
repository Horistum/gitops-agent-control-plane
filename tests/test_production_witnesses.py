"""A controller-owned counterexample can demand proof but can never supply approval."""
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from agent_runtime import project_evidence as evidence
from agent_runtime.controller import Controller
from agent_runtime.io import Closed
from agent_runtime.production_checks import ProductionChecks
from agent_runtime.verification import ObservationRejected
import test_project_evidence as fixtures


class WitnessContracts(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.failure = {"mutation"}
        self.config = dict(kind="podman")
        self.driver = ProductionChecks("script", {"test_x": "Check X.", "test_y": "Check Y."},
                                       self.check, "a"*64, ("test_x",))

    def check(self, repo, head, execution, *, script, problems, only):
        self.calls.append((repo, head, only))
        if repo in self.failure:
            problems.append("test_x")
        return not problems

    def prove(self):
        return self.driver.counterexamples("clean", "mutation", "head", self.config)

    def test_exact_pinned_subset_on_separate_snapshots(self):
        self.assertEqual(self.prove(), ["Check X."])
        self.assertEqual(self.calls, [("mutation", "head", ["test_x"]), ("clean", "head", ["test_x"])])
        self.failure.clear()
        self.assertEqual(self.prove(), [])
        self.assertEqual(len(self.calls), 3)
        self.assertNotEqual(self.driver.identity, replace(self.driver, witnesses=("test_y",)).identity)
        for names in (["test_x"], ("unknown",), ("test_x", "test_x"), (None,)):
            with self.assertRaises(Closed):
                replace(self.driver, witnesses=names)

    def test_inconclusive_results_never_become_counterexamples(self):
        self.failure.add("clean")
        with self.assertRaises(ObservationRejected):
            self.prove()
        def invalid(*args, problems, **kwargs):
            problems.append("test_y")
            return False
        self.driver = replace(self.driver, execute=invalid)
        with self.assertRaises(ObservationRejected):
            self.prove()
        self.config["kind"] = "local"
        with self.assertRaises(Closed):
            self.prove()

    def test_supplement_verifier_error_cannot_erase_a_measured_gap(self):
        guard = dict(path="app.py", line=4, target="g", original_sha256="a", mutated_sha256="b")
        prior = dict(target="g", module="extra")
        task = dict(head="h", base="b", spec_hash="s", guard_checks=[], candidate_evidence=dict(head="h"),
                    frozen_tests=dict(guard_repairs=[prior], bindings=[dict(test_id="extra.C:check")], checks=[]))
        policy = dict(project_workflow=dict(coordinated_review="v1", evidence_review="v1",
                                           autonomous_repair="v1", production_checks=self.driver.identity))
        store = SimpleNamespace(last_effect_id="r", effect=lambda kind, request, run: run(request))
        verifier = SimpleNamespace(config=self.config, observe=Mock(side_effect=ObservationRejected("malformed")))
        engine = SimpleNamespace(task=task, policy=policy, verification=verifier, repo="clean", store=store,
                                 production_checks=self.driver, advance=Mock())
        with patch.object(evidence, "_guards", return_value=[guard]), \
                patch.object(evidence, "_Trial", return_value="mutation"), \
                patch.object(evidence, "_retry_survivors", return_value=False):
            evidence.step(engine)
        row, = evidence.report(task)
        self.assertEqual(row["status"], "inconclusive")
        self.assertEqual(row["counterexamples"], ["Check X."])
        claim = dict(id="G1", status="equivalent", reason="Same result.", test_id="extra.C:check")
        with self.assertRaises(Closed):
            evidence.validate_assessments(task, [claim])


class WitnessDelivery(unittest.TestCase):
    def setUp(self):
        peer = self.peer = fixtures.IsolatedChecks()
        self.addCleanup(peer.doCleanups)
        peer.setUp()
        self.enterContext(patch("agent_runtime.reasoning.Reasoning.execute", side_effect=self.answer))
        self.observed = []
        self.driver = ProductionChecks("script", {"test_reserved": "Reject reserved numbers."},
                                       self.check, "b"*64, ("test_reserved",))
        project = peer.trial.project
        _, head, policy, goal, _ = project.inputs("Return two by default. Reject reserved 33 and 34.")
        policy["project_workflow"].update(coordinated_review="v1", production_checks=self.driver.identity)
        self.root = project.start(policy, goal, head).root

    def check(self, repo, head, execution, *, script, problems, only):
        with repo.snapshot(head) as source:
            clean = "raise ValueError" in (source / "app.py").read_text()
        self.observed.append((head, clean))
        if not clean:
            problems.append("test_reserved")
        return clean

    def answer(self, payload):
        response = self.peer.answer(payload)
        phase, result = payload["phase"], response["result"]
        if phase == "developer":
            edit, = result["replacements"]
            edit["content"] = edit["content"].replace("n == 33 or n == 34", "n in (33, 34)")
        if phase == "tester":
            check = payload["retrieval"]["independent_checks"]
            if "supplement" in check:
                case, = check["cases"]
                self.assertIn("Reject reserved numbers.", str(case))
                result["coverage_links"] = [dict(id=case["id"], test="AC-1/revision")]
        if phase in ("reviewer", "architect_accept") and result.get("guard_assessments"):
            guard, = payload["retrieval"]["independent_checks"]["guard_checks"]
            self.assertEqual(guard["counterexamples"], ["Reject reserved numbers."])
            result["guard_assessments"][0].update(status="covered", test_id="P1", reason="Already covered.")
        return response

    def until(self, phase):
        for _ in range(32):
            engine = Controller(self.root, production_checks=self.driver)
            if engine.state["phase"] == phase and (phase != "done" or engine.state["status"] != "RUNNING"):
                return engine
            self.assertEqual(engine.state["status"], "RUNNING", engine.state.get("diagnostic"))
            engine.tick()
        self.fail(phase)

    def test_optimistic_reviews_cannot_waive_the_measurement_and_replay_is_free(self):
        engine = self.until("independent_verify")
        if "guard_checks" not in engine.task:
            engine.tick()
        self.assertEqual(engine.task["guard_checks"], [])
        engine.store.after_receipt = lambda _: self._crash()
        with self.assertRaises(KeyboardInterrupt):
            engine.tick()
        self.assertEqual([clean for _, clean in self.observed], [True, False, True])
        self.assertEqual(self.observed[1][0], self.observed[2][0])
        engine = self.until("reviewer")
        self.assertEqual(len(self.observed), 3)
        self.assertEqual(engine.task["guard_checks"][0]["status"], "survived")
        current = self.until("await_human")
        self.assertEqual(current.state["status"], "NEEDS_DECISION", current.state.get("diagnostic"))
        self.assertEqual((current.task["repairs"], current.task["test_repairs"]), (0, 1))
        self.assertEqual(self.peer.observed, [("reviewer", "survived"), ("architect_accept", "survived"),
                                              ("reviewer", "detected"), ("architect_accept", "detected")])
        self.assertEqual(len(current.task["frozen_tests"]["edits"]), 2)
        self.assertEqual(self.peer.trial.observed.count("developer"), 1)
        self.assertLessEqual(current.state["model_calls"], 14)
        self.peer.invoke("approve", answer="approve")
        done = self.until("done")
        self.assertEqual(done.state["status"], "COMPLETED")
        self.assertEqual(self.observed.count(self.observed[1]), 1)

    @staticmethod
    def _crash():
        raise KeyboardInterrupt
