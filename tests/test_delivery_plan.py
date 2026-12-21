"""Offline and operational projections must share the same workflow."""
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from agent_runtime.cli import main
from agent_runtime.controller import Controller
from agent_runtime.doctor import diagnose
from agent_runtime.planning import delivery_plan
from agent_runtime.lifecycle import _checks
from agent_runtime.usage import usage_report
from runtime_support import build_product, goal, policy, InProcessProvider


class DeliveryPlanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = policy(self.root / "product")
        self.config.update(adaptive_agent_graph=True, challenge=False)

    def cli(self, command, objective, *args):
        path = self.root / "policy.json"
        path.write_text(json.dumps(self.config))
        target = self.root / "goal.json"
        target.write_text(json.dumps(objective))
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            code = main([command, "--policy", str(path), "--goal", str(target), *args])
        return code, out.getvalue(), err.getvalue()

    def test_routes_include_discovery_and_respect_challenge_and_fixed_graph(self):
        for risk, plain, challenge in [("low", 5, 7), ("medium", 7, 8), ("high", 9, 10)]:
            objective = goal()
            objective["items"][0]["risk"] = risk
            for enabled, count in [(False, plain), (True, challenge)]:
                self.config["challenge"] = enabled
                plan = delivery_plan(self.config, objective)
                self.assertEqual(plan["minimum_calls"], count)
                self.assertEqual(plan["items"][0]["merge_approval"], risk != "low")
                self.assertEqual(plan["items"][0]["work_approval"], risk == "high")
        self.config["adaptive_agent_graph"] = False
        self.assertEqual(delivery_plan(self.config, goal())["minimum_calls"], 10)

    def test_plan_needs_no_repository_or_credentials(self):
        self.config["reasoning"]["argv"] = ["/no/adapter"]
        objective = goal(two=True, approval=True)
        objective["items"][1]["risk"] = "medium"
        with patch("subprocess.Popen", side_effect=AssertionError):
            code, out, err = self.cli("plan", objective, "--format", "json")
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["minimum_calls"], 12)
            self.assertIn("owner approval", self.cli("plan", objective)[1])

    def test_unreachable_budget_fails_before_initialization_or_dispatch(self):
        objective = goal()
        item = objective["items"][0]
        objective["items"] = [dict(item, id=f"TASK-{i+1}") for i in range(52)]
        self.config["limits"]["model_calls"] = 256
        with patch("agent_runtime.controller.Controller.start") as start:
            code, out, _ = self.cli("plan", objective, "--format", "json")
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(out)["remaining"], -4)
            code, _, err = self.cli("start", objective, "--state", str(self.root / "run"))
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(err)["diagnostic"]["code"], "MODEL_BUDGET_INSUFFICIENT")
            start.assert_not_called()
        result = diagnose(self.config, objective)
        self.assertFalse(result["ready"])
        self.assertEqual(result["checks"]["budget"], "failed")
        self.assertEqual(result["budget"]["minimum_calls"], 260)

    def test_exact_budget_matches_actual_model_calls_across_dependent_items(self):
        build_product(self.root / "product", two=True)
        objective = goal(two=True)
        self.config["limits"]["model_calls"] = 10
        plan = delivery_plan(self.config, objective)
        self.assertTrue(plan["fits_budget"])
        engine = Controller.start(self.root / "run", self.config, objective, trusted_local=True)
        engine.reasoning = InProcessProvider()
        for _ in range(60):
            result = engine.tick()
            if result["status"] != "RUNNING":
                break
        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertEqual([call["phase"] for call in engine.reasoning.calls],
                         [role for row in plan["items"] for role in row["roles"]])

        report = usage_report(engine.store)
        self.assertEqual(report["completed_items"], 2)
        self.assertGreater(report["recorded_input_bytes"], report["largest_input_bytes"])
        self.assertGreater(report["largest_input_bytes"], 0)
        self.assertEqual(report["owner_actions"], {})

    def test_wait_accounting_is_bound_to_revision_and_phase(self):
        engine = Mock(state={}, task={"phase": "ci"})
        engine.clock.side_effect = [100, 110, 125, 135, 160]
        engine.github.checks.side_effect = [{"passed": False}] * 4 + [{"passed": True}]
        _checks(engine, "a")
        _checks(engine, "b")
        _checks(engine, "b")
        engine.task["phase"] = "postmerge"
        _checks(engine, "b")
        _checks(engine, "b")
        self.assertEqual(engine.state["ci_wait_seconds"], 40)
        self.assertNotIn("ci_wait", engine.state)
