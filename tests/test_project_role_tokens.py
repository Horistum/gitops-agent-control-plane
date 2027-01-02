"""Role caps through the project CLI, using disposable Git and a local test peer."""
import shutil
import unittest
from unittest.mock import patch

from agent_runtime.controller import Controller
from agent_runtime.io import read_json
from agent_runtime.service import RunService
from agent_runtime.store import Store

import test_project_cli
from runtime_support import proposal


@unittest.skipUnless(shutil.which("git"), "Project setup requires Git")
class ProjectRoleTokens(unittest.TestCase):
    def setUp(self):
        self.fixture = test_project_cli.ProjectTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.fixture.isolated_test_peer()
        self.invoke = self.fixture.invoke
        self.project = self.fixture.project

    def start(self):
        _, head, policy, goal, _ = self.project.inputs("Return two")
        return self.project.start(policy, goal, head)

    def test_invalid_caps_do_not_replace_settings(self):
        self.invoke(*self.fixture.setup)
        previous = self.project.settings.read_bytes()
        args = [*self.fixture.setup, "--replace", "--role-tokens"]
        self.assertIn("requires --tokens", self.invoke(*args, "tester=60000", expected=2))
        for value in ("unknown=50000", "tester", "tester=0", "tester=12000", "tester=-1",
                      "tester=100001", "tester=99999999999999", "tester=1.5", "tester=1_000", "tester=1=2"):
            with self.subTest(value=value):
                self.invoke(*args, value, "--tokens", "100000", expected=2)
        self.assertIn("only once", self.invoke(*args, "tester=50000", "--tokens", "100000",
                                              "--role-tokens", "tester=60000", expected=2))
        self.assertEqual(self.project.settings.read_bytes(), previous)

    def test_caps_are_independent_ceilings_and_survive_a_run_increase(self):
        init = self.invoke(*self.fixture.setup, "--tokens", "100000", "--role-tokens", "tester=80000",
                           "--role-tokens", "test_design=60000")
        expected = "test_design=60000, tester=80000"
        self.assertIn(expected, init)
        self.assertIn(expected, self.invoke("run", "Return two", "--dry-run"))
        caps = {"tester": 80000, "test_design": 60000}
        self.assertEqual(read_json(self.project.settings)["policy"]["limits"]["tokens"]["limits"], caps)
        engine = self.start()
        self.invoke("budget", "--tokens", "320000", answer="increase 320000")
        self.invoke(*self.fixture.setup, "--replace", "--tokens", "320000")
        budget = Controller.resume(engine.root).store.token_budget.report()
        self.assertEqual(budget["limit"], 320000)
        self.assertEqual({role: row["limit"] for role, row in budget["by_role"].items()}, caps)
        self.assertIn("Role tester | charged 0 / 80000 | remaining 80000", self.invoke("budget"))

    def test_role_blocks_before_reservation_even_when_global_balance_is_too_small(self):
        self.invoke(*self.fixture.setup, "--tokens", "12001", "--role-tokens", "discovery=12001")
        engine = self.start()
        with patch.object(engine.reasoning, "prepare") as prepare, patch.object(engine.reasoning, "execute") as send:
            status = engine.tick()
            prepare.assert_not_called()
            send.assert_not_called()
        self.assertEqual(status["diagnostic"]["details"]["scope"], "role")
        self.assertEqual(status["model_calls"], 0)
        self.assertIsNone(Store(engine.root).state["pending"])
        text = self.invoke("budget")
        self.assertIn("Role discovery | charged 0 / 12001", text)
        self.assertIn("--role-tokens discovery=N", text)
        self.assertIn("role limit", self.invoke("budget", "--tokens", "320000",
                                               answer="increase 320000", expected=2))
        self.assertEqual(Store(engine.root).state["revision"], status["revision"])

    def test_only_the_capped_tester_has_to_finish_in_one_turn(self):
        # With 12000 fixed overhead and output reserve per request there is
        # room for the first tiny fixture request, but never a second one.
        self.invoke(*self.fixture.setup, "--risk", "low", "--tokens", "320000", "--role-tokens", "tester=24000")
        self.assertIn("NEEDS_DECISION", self.invoke("run", "Return two", answer="run", expected=2))
        store = Store(self.project.root())
        followups = {}
        for key, row in store.state["receipts"].items():
            if row["kind"] == "model":
                payload = store.read_receipt(key)["request"]["payload"]
                followups[payload["phase"]] = payload["retrieval"]["context_followups_remaining"]
                if payload["phase"] == "tester":
                    self.assertTrue(payload["retrieval"]["final_test_turn"])
        self.assertGreater(followups["developer"], 0)
        self.assertEqual(followups["tester"], 0)
        self.assertGreater(followups["reviewer"], 0)
        usage = RunService(store.root).usage()["token_budget"]["by_role"]["tester"]
        self.assertGreater(usage["charged"], 12000)
        self.assertEqual(usage["remaining"], 24000 - usage["charged"])

    def test_increasing_total_between_lookups_keeps_the_tester_cap(self):
        self.invoke(*self.fixture.setup, "--risk", "low", "--tokens", "320000", "--role-tokens", "tester=60000")
        self.assertIn("Original tests passed", self.invoke("run", "Return two", "--review-code",
                                                          answer="run", expected=2))
        engine = Controller.resume(self.project.root())

        def lookup(payload):
            self.assertEqual(payload["phase"], "tester")
            self.assertGreater(payload["retrieval"]["context_followups_remaining"], 0)
            result = proposal({**payload, "task": {**payload["task"], "context": ["app.py"]}})
            result.update(verdict="need_context", requested_files=["README.md"], edits=[], bindings=[])
            return {"result": result, "usage": {"input_tokens": 15000, "output_tokens": 35000}}

        with patch.object(engine.reasoning, "execute", side_effect=lookup):
            status = engine.tick()
        self.assertEqual(status["phase"], "tester")
        self.assertIn("charged 50000 / 60000 | remaining 10000", self.invoke("budget"))
        self.invoke("budget", "--tokens", "450000", answer="increase 450000")
        resumed = Controller.resume(engine.root)
        with patch.object(resumed.reasoning, "execute") as send:
            stop = resumed.tick()
            send.assert_not_called()
        self.assertEqual(stop["model_calls"], status["model_calls"])
        self.assertEqual(stop["diagnostic"]["details"]["scope"], "role")
        self.assertEqual(stop["diagnostic"]["details"]["role"], "tester")
        self.assertEqual(stop["diagnostic"]["details"]["remaining"], 10000)
        self.assertIn("role limit", self.invoke("budget", "--tokens", "500000", expected=2))

    def test_unknown_counts_against_the_role_before_and_after_retry_consent(self):
        self.invoke(*self.fixture.setup, "--tokens", "320000", "--role-tokens", "discovery=24000")
        engine = self.start()
        with patch.object(engine.reasoning, "execute", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                engine.tick()
        self.assertEqual(engine.tick()["diagnostic"]["code"], "MODEL_OUTCOME_UNKNOWN")
        service = RunService(engine.root)
        before = service.usage()["token_budget"]["by_role"]["discovery"]
        self.assertGreater(before["estimated_tokens"], 12000)
        text = self.invoke("budget")
        self.assertIn(f"charged {before['charged']} / 24000 | remaining {before['remaining']}", text)
        self.assertIn("role limit", text)
        self.assertIn("role limit", self.invoke("budget", "--tokens", "420000", expected=2))
        self.assertIn("Recorded retry-effect", self.invoke("retry", answer="retry-effect"))
        resumed = Controller.resume(engine.root)
        with patch.object(resumed.reasoning, "execute") as send:
            status = resumed.tick()
            send.assert_not_called()
        self.assertEqual(status["diagnostic"]["details"]["scope"], "role")
        self.assertEqual(status["model_calls"], 1)
        self.assertEqual(service.usage()["token_budget"]["by_role"]["discovery"], before)
