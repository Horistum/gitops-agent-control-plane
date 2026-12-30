"""Offline route estimates and current-run charges, including held reviews."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.project import TOKEN_ALLOWANCES
from agent_runtime.project_context import reserve_request, reserve_tokens
from agent_runtime.project_forecast import print_remaining_forecast, remaining_roles
from agent_runtime.token_budget import TokenBudget

import test_project_cli
from runtime_support import goal, policy


class ForecastTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        config = policy(Path(temp.name))
        config.update(project_workflow={}, adaptive_agent_graph=True, challenge=False, context_mode="indexed",
                      path_syntax="segments-v2", auto_merge_ceiling="none")
        config["execution"]["kind"] = "podman"
        config["reasoning"]["kind"] = "codex"
        settings = dict(total=410000, limits={"architect_accept": 30000}, **TOKEN_ALLOWANCES)
        config["limits"]["tokens"] = settings
        self.state = {"policy": config, "goal": goal(), "model_calls": 1,
                      "task": {"phase": "await_human", "resume_phase": "reviewer", "risk": "medium"}}
        self.ledger = TokenBudget(Path(temp.name) / "ledger", **settings)
        self.ledger.reserve("prior", "tester", b"private input")
        self.ledger.record("prior", {"input_tokens": 20000, "cached_input_tokens": 15000, "output_tokens": 360000})

    def test_supplement_reserves_exactly_one_more_tester_without_charging_the_ledger(self):
        policy, task = self.state["policy"], self.state["task"]
        policy["project_workflow"]["independent_checks"] = "unittest/v1"
        policy["test_paths"] = ["tests/test_primary.py", "tests/test_extra.py"]
        primary = policy["test_paths"][0]
        task.update(phase="developer", frozen_tests={"edits": [{"path": primary}], "checks": []})
        before = self.ledger.report()
        without = reserve_tokens(self.ledger, self.state, "developer")
        self.assertNotIn("tester", remaining_roles(self.state))
        task["supplement"] = {"criteria": ["AC-1"], "reason": "Missing case"}
        request = reserve_request(self.state, "tester")
        self.assertEqual(remaining_roles(self.state).count("tester"), 1)
        self.assertEqual(request["input"]["retrieval"]["independent_checks"]["frozen"], primary)
        self.assertEqual(reserve_tokens(self.ledger, self.state, "developer"), without + self.ledger.estimate(request))
        task["phase"] = "tester"
        self.assertEqual(remaining_roles(self.state).count("tester"), 1)
        self.assertEqual(self.ledger.report(), before)

    def preview(self, estimate=None):
        with redirect_stdout(StringIO()) as out:
            total = print_remaining_forecast(self.state, self.ledger.report(), estimate)
        return total, out.getvalue()

    def test_reviewer_hold_prices_acceptance_after_the_next_admission(self):
        details = dict(scope="run", role="reviewer", estimated=38409)
        self.state["diagnostic"] = dict(code="TOKEN_BUDGET_EXHAUSTED", details=details)
        self.state["policy"]["limits"]["model_calls"] = 2
        floor = 418409 + reserve_tokens(self.ledger, self.state, "reviewer")
        total, text = self.preview(38409)
        self.assertIn(f"Estimated total including later role minimums {floor}", text)
        self.assertGreater(total, floor)
        self.assertIn(f"exceeds the run limit by {total - 410000}", text)
        self.assertIn("exceeds role balance 30000", text)
        self.assertIn("Missing model calls 1", text)
        self.assertNotIn("private input", text)
        self.assertNotIn(self.state["goal"]["objective"], text)

    def test_followup_reserve_is_counted_once_including_legacy_diagnostics(self):
        reserve = reserve_tokens(self.ledger, self.state, "reviewer")
        details = dict(scope="run", role="reviewer", estimated=38409 + reserve)
        self.state["diagnostic"] = dict(code="TOKEN_BUDGET_EXHAUSTED", details=details)
        self.state["task"]["context_rounds"] = 1
        for fields in ({}, {"delivery_reserve": reserve}):
            details.update(fields)
            _, text = self.preview(details["estimated"])
            self.assertRegex(text, r"reviewer\s+38409\s+38409")
            self.assertIn(f"Estimated total including later role minimums {418409 + reserve}", text)

    def test_active_run_uses_calibration_and_unknown_replacement_keeps_the_prior_charge(self):
        role = reserve_request(self.state, "reviewer")
        self.assertIn("codex_profile", role["input"]["retrieval"])
        estimate = self.ledger.estimate(role)
        self.assertIn(f"overhead {self.ledger.report()['calibrated_overhead']}", self.preview()[1])
        self.ledger.reserve("uncertain", "reviewer", role)
        self.state["pending"] = {"kind": "model"}
        self.state["model_calls"] += 1
        before = self.ledger.path.read_bytes()
        total, text = self.preview(estimate)
        floor = 380000 + 2 * estimate + reserve_tokens(self.ledger, self.state, "reviewer")
        self.assertIn(f"Estimated total including later role minimums {floor}", text)
        self.assertGreater(total, floor)
        self.assertEqual(self.ledger.path.read_bytes(), before)

    def test_apply_frozen_risk_and_postmerge_phases_use_the_remaining_graph(self):
        task = self.state["task"]
        self.state["policy"]["challenge"] = True
        reviews = ["reviewer", "challenge_review", "architect_accept", "chief_accept"]
        task.update(phase="apply_developer", risk="high")
        self.assertEqual(remaining_roles(self.state), ["tester", *reviews])
        task.update(phase="tester", frozen_tests={"edits": []})
        self.assertEqual(remaining_roles(self.state), reviews)
        task.update(phase="test_design", risk_gate_return="verify")
        self.assertEqual(remaining_roles(self.state), ["test_design", "chief_plan", *reviews])
        task.update(phase="await_human", resume_phase="merge")
        self.assertEqual(remaining_roles(self.state), [])
        self.assertEqual(self.preview()[0], 380000)
        self.state.update(task=None, completed=["TASK-1"])
        self.assertEqual(remaining_roles(self.state), [])


@unittest.skipUnless(shutil.which("git"), "Project setup requires Git")
class ForecastCliTests(unittest.TestCase):
    def test_preview_and_declined_run_quote_before_consent_without_creating_a_ledger(self):
        fixture = test_project_cli.ProjectTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.invoke(*fixture.setup)
        with patch("agent_runtime.reasoning.Reasoning.preflight", side_effect=AssertionError), \
                patch("agent_runtime.reasoning.Reasoning.execute", side_effect=AssertionError):
            text = fixture.invoke("run", "Return two", "--dry-run")
            self.assertIn("No token cap configured", text)
            self.assertIn("Planning total with context", text)
            fixture.invoke(*fixture.setup, "--replace", "--tokens", "12001")
            for args in (["--dry-run"], []):
                text = fixture.invoke("run", "Return two", *args)
                self.assertIn("Token forecast | one pass | 7 calls", text)
                self.assertIn("exceeds the run limit", text)
                self.assertIn("One extra full context turn", text)
        self.assertFalse((fixture.project.home / "runs").exists())
