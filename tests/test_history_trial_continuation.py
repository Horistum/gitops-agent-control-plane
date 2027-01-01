"""One disposable checkout, with a genuine admission stop and a deterministic Codex peer."""
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.io import Busy, Closed, atomic_json, locked, read_json
from agent_runtime.project import Project
from agent_runtime.project_cli import parser
from agent_runtime.service import RunService
from agent_runtime.store import Store
from scripts.history_trials import run as lab
import test_project_coordination as fixtures


class Continuation(unittest.TestCase):
    def setUp(self):
        peer = self.peer = fixtures.Coordinated()
        self.addCleanup(peer.doCleanups)
        peer.setUp()
        home = peer.trial.case.root
        session = self.session = Path(tempfile.mkdtemp(prefix="agentctl-trials.", dir=home))
        (session / "state").mkdir(mode=0o700)
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(patch.dict(os.environ, HOME=str(home), XDG_STATE_HOME=str(session / "state")))
        self.enterContext(patch.object(lab, "SOURCES", ("app.py",)))
        self.enterContext(patch.object(lab, "MINIMUM", 1))
        self.external = self.enterContext(patch.object(lab, "external_checks", return_value=True))

        def answer(payload):
            response = peer.answer(payload)
            if payload["phase"] == "architect_accept" and peer.trial.observed.count("architect_accept") == 1:
                response["usage"]["output_tokens"] = 280000
            return response

        self.enterContext(patch("agent_runtime.reasoning.Reasoning.execute", side_effect=answer))

    def stop(self, delegated=True):
        case = self.peer.trial.case
        product = self.session / "product-1"
        head = case.git("rev-parse", "HEAD")
        lab.checkout(case.product, product, head)
        project = Project(product)
        project.configure(parser().parse_args([*case.setup, "--test-pattern", "test_base.py", "--tokens", "320000"]))
        _, _, policy, goal, _ = project.inputs(self.peer.args[1], None)
        policy["project_workflow"]["coordinated_review"] = "v1"
        engine = project.start(policy, goal, head)
        self.root = engine.root
        service = self.service = RunService(self.root)
        grant = lab.Grant(self.root, product, head, engine.state["policy_hash"], engine.state["runtime_hash"],
                          frozenset(lab.SOURCES), frozenset(policy["test_paths"]), lab.MINIMUM, delegated)
        outcome = lab.drive(service, grant, policy["execution"], self.session / "STOP")
        lab.record(self.session, [], outcome, service, [], grant=grant)
        state = Store(self.root).state
        self.assertEqual(state["diagnostic"]["code"], "TOKEN_BUDGET_EXHAUSTED", self.output.getvalue())
        self.assertEqual(state["task"]["resume_phase"], "tester")
        self.opts = ["--resume-session", str(self.session), "--run-id", self.root.name, "--start"]
        self.args = lab.options([*self.opts, "--allow-private-merge", "--tokens", "525000"])
        return state

    def resume(self):
        return lab.resume(self.args, self.session)

    def test_one_explicit_increase_preserves_existing_work_and_all_verification(self):
        before = self.stop()
        with patch.object(Project, "start", side_effect=AssertionError("unexpected restart")), \
                patch.object(lab, "options", return_value=self.args):
            mode = os.umask(0o077)
            try:
                self.assertEqual(lab.main(), 0, self.output.getvalue())
            finally:
                os.umask(mode)
        after = Store(self.root).state
        self.assertEqual(after["status"], "COMPLETED")
        self.assertEqual(after["policy_hash"], before["policy_hash"])
        self.assertEqual(after["run_id"], before["run_id"])
        self.assertTrue(before["receipts"].keys() <= after["receipts"].keys())
        self.assertEqual(self.peer.trial.observed.count("discovery"), 1)
        self.assertEqual(self.peer.trial.observed.count("developer"), 1)
        self.assertEqual(self.peer.trial.observed.count("tester"), 2)
        self.assertEqual(self.external.call_count, 2)
        text = self.output.getvalue()
        self.assertEqual(text.count("tokens left"), after["model_calls"])
        self.assertIn("one pass ~", text)
        self.assertIn("Stop TOKEN_BUDGET_EXHAUSTED", text)
        self.assertIn("short by", text)
        self.assertEqual(self.service.usage()["token_budget"]["limit"], 525000)
        report, = read_json(self.session / "results.json")
        self.assertEqual(report["outcome"], "verified")
        self.assertEqual(report["run"], self.root.name)
        self.assertEqual(report["calls"], after["model_calls"])
        self.assertNotIn("checkpoint", report)
        with self.assertRaises(Closed):
            self.resume()

    def test_explicit_run_and_total_only_no_implicit_trial_or_permission_increase(self):
        argv = ["--resume-session", str(self.session), "--run-id", "a" * 32, "--start", "--tokens", "600000"]
        for bad in (argv[:4] + argv[5:], argv[:-2], argv[:2] + argv[4:], [*argv, "--attempts", "1"],
                    [*argv, "--calls", "20"], [*argv, "--base", "a" * 40], [*argv, "--debug-controller"],
                    argv[:-1] + ["1000001"], [*argv, "--source", "elsewhere"]):
            with self.subTest(bad=bad), self.assertRaises(SystemExit), redirect_stderr(StringIO()):
                lab.options(bad)
        self.stop(delegated=False)
        held = Store(self.root).state
        with self.assertRaisesRegex(Closed, "delegation"):
            self.resume()
        self.assertEqual(Store(self.root).state, held)
        self.args.allow_private_merge = False
        with patch.object(lab, "drive", return_value="hold") as drive:
            self.assertEqual(self.resume(), 2)
            self.assertFalse(drive.call_args.args[1].allow_private_merge)
        self.external.assert_not_called()

    def test_busy_changed_unfunded_unknown_or_legacy_trial_never_dispatches(self):
        before = self.stop()
        reports = read_json(self.session / "results.json")
        with patch.object(lab, "drive") as drive:
            with locked(self.root / "project-driver"), self.assertRaises(Busy):
                self.resume()
            with locked(self.root), self.assertRaises(Busy):
                self.resume()
            self.args.tokens = reports[-1]["needed"] - 1
            with self.assertRaisesRegex(Closed, "next admission"):
                self.resume()
            self.args.tokens = 525000
            stop = self.session / "STOP"
            stop.touch()
            with self.assertRaisesRegex(Closed, "pause"):
                self.resume()
            stop.unlink()
            for row in [dict(reports[-1], checkpoint=None), dict(reports[-1], run="f" * 32),
                        dict(reports[-1], delegated=False), dict(reports[-1], tokens=0),
                        dict(reports[-1], stop="MODEL_OUTCOME_UNKNOWN"), dict(reports[-1], failed_checks=[["x"]])]:
                atomic_json(self.session / "results.json", [row])
                with self.assertRaises(Closed):
                    self.resume()
            atomic_json(self.session / "results.json", reports)
            with patch("agent_runtime.project_budget.runtime_fingerprint", return_value="d" * 64), self.assertRaises(Closed):
                self.resume()
            self.assertEqual(Store(self.root).state, before)
            Store(self.root).save()
            with self.assertRaisesRegex(Closed, "changed"):
                self.resume()
            drive.assert_not_called()
        self.assertEqual(self.service.usage()["token_budget"]["limit"], 320000)

    def test_interruption_either_side_of_budget_commit_never_grants_twice(self):
        before = self.stop()
        write = Store.save

        def interrupted(store):
            write(store)
            raise OSError("crash after commit")

        with patch.object(lab, "drive", return_value="hold") as drive:
            with patch("agent_runtime.store.atomic_json", side_effect=OSError("disk full")), self.assertRaises(OSError):
                self.resume()
            self.assertEqual(Store(self.root).state, before)
            with patch.object(Store, "save", interrupted), self.assertRaisesRegex(OSError, "after commit"):
                self.resume()
            self.assertEqual(self.service.usage()["token_budget"]["limit"], 525000)
            self.args.tokens = 600000
            with self.assertRaises(Closed):
                self.resume()
            self.args.tokens = 525000
            drive.assert_not_called()
            self.assertEqual(self.resume(), 2)
            drive.assert_called_once()
            self.assertEqual(self.service.usage()["owner_actions"], {"increase-budget": 1})
            self.assertEqual(self.service.usage()["reserved_calls"], before["model_calls"])

    def test_interrupted_driver_preserves_checkpoint_only_until_work_advances(self):
        before = self.stop()
        report = self.session / "results.json"
        original = report.read_bytes()
        with patch.object(lab, "drive", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.resume()
        self.assertEqual(report.read_bytes(), original)
        self.assertEqual(self.service.usage()["reserved_calls"], before["model_calls"])
        self.assertEqual(self.service.usage()["owner_actions"], {"increase-budget": 1})

        def interrupt_after_tick(service, *args, **kwargs):
            self.assertEqual(service.tick()["outcome"], "observed")
            raise KeyboardInterrupt

        with patch.object(lab, "drive", side_effect=interrupt_after_tick), self.assertRaises(KeyboardInterrupt):
            self.resume()
        row, = read_json(report)
        self.assertEqual(row["outcome"], "hold")
        self.assertNotIn("checkpoint", row)
        self.assertEqual(row["calls"], before["model_calls"] + 1)
        usage = self.service.usage()
        self.assertEqual(row["tokens"], usage["token_budget"]["charged"])
        self.assertEqual(usage["owner_actions"], {"increase-budget": 1})
        # A stale report restored after the tick cannot release another call.
        report.write_bytes(original)
        with patch.object(lab, "drive") as drive, self.assertRaises(Closed):
            self.resume()
        drive.assert_not_called()
        self.assertEqual(self.service.usage(), usage)

    def test_malformed_retained_data_stops_without_a_traceback_grant_or_dispatch(self):
        before = self.stop()
        state = self.root / "state.json"
        report = self.session / "results.json"
        with patch.object(lab, "options", return_value=self.args), patch.object(lab, "drive") as drive:
            for path, invalid in ((report, b"PRIVATE"), (state, b"{}"), (state, b'{"policy":null}')):
                with self.subTest(path=path, invalid=invalid), redirect_stderr(StringIO()) as errors:
                    original = path.read_bytes()
                    mode = os.umask(0o077)
                    try:
                        path.write_bytes(invalid)
                        self.assertEqual(lab.main(), 2)
                        self.assertEqual(path.read_bytes(), invalid)
                    finally:
                        os.umask(mode)
                        path.write_bytes(original)
                    self.assertIn("Invalid retained trial data", errors.getvalue())
                    self.assertNotIn("PRIVATE", errors.getvalue())
                    self.assertNotIn("Traceback", errors.getvalue())
            drive.assert_not_called()
        self.assertEqual(Store(self.root).state, before)
        self.assertFalse((self.session / "continuation.json").exists())
