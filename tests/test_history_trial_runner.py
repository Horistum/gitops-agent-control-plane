"""Fresh checkout, bounded attempts and trusted supervisor decisions, without live generation."""
from contextlib import redirect_stdout, redirect_stderr
from dataclasses import replace
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.git import GitRepository
from agent_runtime.service import RunService
from scripts.history_trials import run as lab
import test_project_cli
import test_project_consult as fixtures


def options(args):
    return lab.options(["--source", ".", "--base", "a" * 40, *args])


class Trials(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(redirect_stdout(StringIO()))

    def test_preview_checkout_has_no_remotes_and_does_not_consume_a_run(self):
        case = test_project_cli.ProjectTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        base = case.git("rev-parse", "HEAD")
        (case.product / "untracked").write_text("private")
        args = lab.options(["--source", str(case.product), "--base", base])
        with patch.object(lab, "configure", return_value=({}, {})), \
                patch.object(lab.Project, "start") as start:
            self.assertEqual(lab.run(args, self.home), 0)
            start.assert_not_called()
        repo = GitRepository(self.home / "product-1", "lab")
        self.assertEqual(repo.resolve("HEAD"), base)
        self.assertEqual(repo.text("remote"), "")
        self.assertFalse((repo.directory / "untracked").exists())

    def test_defaults_and_limits(self):
        self.assertFalse(options([]).start)
        self.assertFalse(options(["--start"]).allow_private_merge)
        for args in (["--base", "HEAD"], ["--allow-private-merge"], ["--attempts", "4"], ["--successes", "2"],
                     ["--calls", "0"], ["--tokens", "-1"]):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                options(args)

    def test_attempts_are_bounded_and_stops_are_not_retried(self):
        self.enterContext(patch("agent_runtime.project_context_report.context_report", return_value={"calls": []}))
        self.enterContext(patch.object(lab, "Store")).return_value.state = {}
        args = options(["--start", "--allow-private-merge", "--attempts", "3"])
        for outcomes, code in ((["retry", "verified"], 0), (["hold"], 2), (["retry"]*3, 2)):
            with self.subTest(outcomes=outcomes), patch.object(lab, "checkout") as checkout, \
                    patch.object(lab, "configure", return_value=({"test_paths": [], "execution": {}}, {})), \
                    patch.object(lab, "Project") as product, patch.object(lab, "RunService") as service, \
                    patch.object(lab, "drive", side_effect=outcomes) as drive:
                product.return_value.start.return_value.state = dict(policy_hash="p", runtime_hash="r")
                service.return_value.root = self.home
                service.return_value.usage.return_value = dict(reserved_calls=2, unknown_outcomes=0,
                                                               token_budget=dict(charged=700))
                service.return_value.status.return_value = dict(status="RUNNING", phase="developer",
                                                                diagnostic=None, merge_sha=None)
                self.assertEqual(lab.run(args, self.home), code)
                self.assertEqual(drive.call_count, len(outcomes))
                self.assertEqual(len(set(c.args[1] for c in checkout.call_args_list)), len(outcomes))
                report = json.loads((self.home / "results.json").read_bytes())
                self.assertEqual([r["outcome"] for r in report], outcomes)

    def test_uncertain_cost_or_policy_stops(self):
        status = dict(status="FAILED", diagnostic=dict(code="VERIFICATION_FAILED"),
                      paused=False, pending_effect=None, model_calls=1)
        usage = dict(unknown_outcomes=0, not_dispatched=0, recorded_calls=1, token_budget=dict(overrun=0))
        self.assertEqual(lab.classify(status, usage), "retry")
        for add in (dict(unknown_outcomes=1), dict(recorded_calls=0), dict(not_dispatched=1),
                    dict(token_budget=dict(overrun=1))):
            self.assertEqual(lab.classify(status, dict(usage, **add)), "hold")
        for add in (dict(paused=True), dict(pending_effect="x"), dict(diagnostic=dict(code="POLICY_BLOCKED"))):
            self.assertEqual(lab.classify(dict(status, **add), usage), "hold")

    def test_from_discovery_to_genuine_postmerge_under_pre_authorization(self):
        peer = fixtures.Consultations()
        self.addCleanup(peer.doCleanups)
        peer.setUp()
        peer.trial.records()
        self.enterContext(patch("agent_runtime.reasoning.Reasoning.execute", side_effect=peer.reply))
        project = peer.trial.project
        _, head, policy, goal, _ = project.inputs(peer.trial.args[1], None, keep=[peer.trial.args[3]])
        engine = project.start(policy, goal, head)
        service = RunService(engine.root)
        grant = lab.Grant(engine.root, project.product, head, engine.state["policy_hash"], engine.state["runtime_hash"],
                          frozenset(policy["allowed_paths"]), frozenset(policy["test_paths"]), 1, True)
        stop = self.home / "STOP"
        with patch.object(lab, "external_checks", return_value=True) as checks:
            stop.touch()
            self.assertEqual(lab.drive(service, grant, policy["execution"], stop), "hold")
            self.assertEqual(service.status()["model_calls"], 0)
            stop.unlink()
            self.assertEqual(lab.drive(service, replace(grant, allow_private_merge=False),
                                       policy["execution"], stop), "hold")
            self.assertEqual(service.status()["status"], "NEEDS_DECISION")
            self.assertEqual(checks.call_count, 1)
            self.assertEqual(service.decision()["recent_actions"], [])
            checks.reset_mock()
            self.assertEqual(lab.drive(service, grant, policy["execution"], stop), "verified")
            self.assertEqual(checks.call_count, 2)
            self.assertNotEqual(checks.call_args_list[0].args[1], checks.call_args_list[1].args[1])
            self.assertEqual(service.status()["status"], "COMPLETED")
            self.assertEqual(len(peer.consults()), 1)
            lab.record(self.home, [], "verified", service, [])
            report, = json.loads((self.home / "results.json").read_bytes())
            self.assertEqual(len(report["turns"]), report["calls"])
            self.assertEqual(report["merge"], service.status()["merge_sha"])
            self.assertNotIn("summary", report["turns"][0])

    def test_controller_diagnosis_is_disposable_and_has_no_run_authority(self):
        from scripts.history_trials import diagnosis
        from types import SimpleNamespace
        case = test_project_cli.ProjectTests()
        self.addCleanup(case.doCleanups)
        case.setUp()

        def local_codex(argv, *, env, cwd, **options):
            self.assertEqual(argv[:2], ["codex", "exec"])
            self.assertEqual(argv[argv.index("--sandbox") + 1], "workspace-write")
            self.assertIn('approval_policy="never"', argv)
            self.assertEqual(cwd, self.home / "diagnosis")
            self.assertNotIn("XDG_STATE_HOME", env)
            self.assertNotIn("GITHUB_TOKEN", env)
            self.assertEqual(GitRepository(cwd, "").text("remote"), "")
            (cwd / "app.py").write_text("offline")
            return SimpleNamespace(returncode=0, stdout=b"Proposed local correction.")

        with patch.object(diagnosis, "run", side_effect=local_codex), \
                patch.dict(os.environ, CODEX_HOME=str(self.home / "codex"), GITHUB_TOKEN="not-forwarded"):
            diagnosis.diagnose(case.product, self.home, [{"outcome": "retry"}])
        self.assertEqual(case.git("status", "--porcelain"), "")
        self.assertEqual((self.home / "diagnosis.txt").read_bytes(), b"Proposed local correction.")

    def test_only_scheduled_technical_waits(self):
        stop = self.home / "STOP"
        recovery = dict(next_attempt=100, failure_kind="not_dispatched", exhausted=False, pending_id="x")
        status = dict(pending_effect="x", technical_recovery=recovery)
        for override in (None, dict(recovery, exhausted=True), dict(recovery, pending_id=None),
                         dict(recovery, failure_kind="unknown_effect")):
            self.assertFalse(lab.await_recovery(dict(status, technical_recovery=override), stop))
        with patch.object(lab.time, "time", side_effect=[98, 98, 100]), patch.object(lab.time, "sleep") as sleep:
            self.assertTrue(lab.await_recovery(status, stop))
            sleep.assert_called_once_with(2)
        stop.touch()
        self.assertFalse(lab.await_recovery(status, stop))

    def test_external_failure_requests_a_bound_revision_instead_of_approval(self):
        peer = fixtures.Consultations()
        self.addCleanup(peer.doCleanups)
        peer.setUp()
        self.assertIn("NEEDS_DECISION", peer.start())
        project = peer.trial.project
        service = RunService(project.root())
        state = peer.trial.state()
        policy = state["policy"]
        grant = lab.Grant(project.root(), project.product, state["base"], state["policy_hash"],
                          state["runtime_hash"], frozenset(policy["allowed_paths"]),
                          frozenset(policy["test_paths"]), 1, True)
        stop = self.home / "STOP"
        original = service.act

        def failed_check(repo, head, execution, *, problems, script):
            self.assertEqual(script, lab.production_driver().script)
            problems.append("test_selected_metadata")
            return False

        def after_action(*args, **kwargs):
            result = original(*args, **kwargs)
            stop.touch()
            return result

        with patch.object(lab, "external_checks", side_effect=failed_check), \
                patch.object(service, "act", side_effect=after_action):
            self.assertEqual(lab.drive(service, grant, policy["execution"], stop), "hold")
        revision, = service.decision()["recent_actions"]
        self.assertEqual(revision["action"], "revise")
        self.assertIn(lab.DIAGNOSTICS["test_selected_metadata"], revision["reason"])
        self.assertEqual(service.status()["phase"], "developer")
        self.assertIsNone(service.status()["merge_sha"])
