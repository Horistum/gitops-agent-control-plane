"""Foreground trial feedback must work through a pipe without advancing the run."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import shutil
import signal
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from scripts.history_trials import run as lab


@unittest.skipUnless(shutil.which("git"), "Trial checkout requires Git")
class TrialCheckout(unittest.TestCase):
    def setUp(self):
        from runtime_support import build_product
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = lab.GitRepository(self.home / "source", "main")
        build_product(self.source.directory)
        for message in ("parent", "base"):
            self.source.command("commit", "--allow-empty", "-qm", message)
        self.base = self.source.resolve("HEAD")

    def test_missing_ancestor_stops_before_trial_configuration(self):
        shallow = self.home / "shallow"
        self.source.command("clone", "--no-local", "--depth=2", ".", str(shallow))
        args = lab.options(["--source", str(shallow), "--base", self.base, "--start"])
        with redirect_stdout(StringIO()), patch.object(lab, "configure") as configure:
            with self.assertRaisesRegex(lab.Closed, "complete history"):
                lab.run(args, self.home)
            configure.assert_not_called()
        self.assertEqual(lab.GitRepository(shallow, "main").text("rev-list", "--count", "HEAD"), "2")

    def test_complete_history_reaches_the_private_clone(self):
        product = self.home / "product"
        lab.checkout(self.source.directory, product, self.base)
        policy = dict(base_branch="lab", publication=dict(kind="local"))
        private = lab.GitRepository.initialize(product, self.home / "product.git", policy)
        self.assertEqual(private.resolve("HEAD"), self.base)
        self.assertEqual(private.resolve("HEAD~2"), self.source.resolve("HEAD~2"))


class TrialEfficiency(unittest.TestCase):
    def test_rejected_calls_count_only_with_complete_counters(self):
        trial = dict(outcome="verified", status="COMPLETED", merge="a"*40, calls=2, unknown=0)
        rejected = dict(status="protocol_error", verdict=None,
                        usage=dict(input_tokens=35255, output_tokens=191, cached_input_tokens=17607))
        corrected = dict(status="recorded", verdict="ready", usage=dict(input_tokens=3000, output_tokens=16))
        for outcome, target in (("hold", "unverified"), ("verified", "met")):
            score = lab.efficiency(dict(trial, outcome=outcome), [rejected, corrected])
            self.assertEqual(score, dict(target=target, reported_tokens=38462, lookups=0, lookup_tokens=0))
        incomplete = dict(rejected, usage=dict(input_tokens=35255))
        self.assertEqual(lab.efficiency(trial, [incomplete, corrected])["target"], "unmeasured")

    def test_only_a_verified_delivery_with_complete_observations_can_meet_the_target(self):
        trial = dict(outcome="verified", status="COMPLETED", merge="a"*40, calls=14, unknown=0)
        call = dict(status="recorded", verdict="ready",
                    usage=dict(input_tokens=24999, cached_input_tokens=24000, output_tokens=1))
        turns = [dict(call, verdict="need_context"), *([call]*13)]
        self.assertEqual(lab.efficiency(trial, turns), dict(
            target="met", reported_tokens=350000, lookups=1, lookup_tokens=25000))
        for key, value in (("merge", None), ("outcome", "hold"), ("status", "BLOCKED_POLICY")):
            self.assertEqual(lab.efficiency(dict(trial, **{key: value}), turns)["target"], "unverified")
        for usage in (dict(input_tokens=7), dict(output_tokens=0), {}):
            score = lab.efficiency(trial, [*turns[:-1], dict(call, usage=usage)])
            self.assertEqual(score, dict(target="unmeasured", reported_tokens=None, lookups=1, lookup_tokens=None))
        zero = dict(call, usage=dict(input_tokens=0, output_tokens=0))
        self.assertEqual(lab.efficiency(dict(trial, calls=15), [zero]*15)["target"], "exceeded")
        self.assertEqual(lab.efficiency(dict(trial, unknown=1), turns)["target"], "unmeasured")
        turns[-1] = dict(call, usage=dict(input_tokens=25001, output_tokens=0))
        self.assertEqual(lab.efficiency(trial, turns)["target"], "exceeded")


class TrialLog(StringIO):
    def __init__(self):
        super().__init__()
        self.reported = threading.Event()
        self.workers = []

    def write(self, text):
        count = super().write(text)
        if "elapsed" in text:
            self.workers.append(threading.current_thread())
            if len(self.workers) == 2:
                self.reported.set()
        return count


class TrialProgress(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.stop = self.home / "STOP"
        self.log = self.enterContext(redirect_stderr(TrialLog()))
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(patch("agent_runtime.project_progress._FIRST_REPORT", 0))
        self.enterContext(patch("agent_runtime.project_progress._INTERVAL", 0))
        self.store = self.enterContext(patch.object(lab, "Store"))
        self.store.return_value.state = {"policy": {}}
        self.service = Mock(root=self.home)
        self.service.status.return_value = dict(status="RUNNING", phase="tester", model_calls=11,
                                                paused=False, reason="PRIVATE")
        self.interrupt = signal.getsignal(signal.SIGINT)

    def wait_for_reports(self):
        self.assertTrue(self.log.reported.wait(5))
        self.assertIs(signal.getsignal(signal.SIGINT), self.interrupt)
        self.service.status.assert_called_once_with()
        self.store.assert_called_once_with(self.home)
        self.service.usage.assert_not_called()
        self.service.act.assert_not_called()
        self.assertEqual(list(self.home.iterdir()), [])

    def test_piped_progress_while_a_single_tester_step_runs(self):
        def finish(**kwargs):
            self.wait_for_reports()
            self.stop.touch()
            return {"outcome": "observed"}

        self.service.tick.side_effect = finish
        self.assertEqual(lab.drive(self.service, None, {}, self.stop), "hold")
        self.service.tick.assert_called_once()
        self.assertEqual(self.output.getvalue(), "RUNNING tester | calls 11\n")
        for line in self.log.getvalue().splitlines():
            self.assertRegex(line, r"^Working \| tester \| [0-9]+s elapsed$")
        self.assertFalse(any(worker.is_alive() for worker in self.log.workers))

    def test_interrupt_stops_reporting_without_replay_or_untrusted_phase(self):
        def interrupt(**kwargs):
            self.wait_for_reports()
            raise KeyboardInterrupt

        self.service.status.return_value["phase"] = "PRIVATE"
        self.service.tick.side_effect = interrupt
        with self.assertRaises(KeyboardInterrupt):
            lab.drive(self.service, None, {}, self.stop)
        self.service.tick.assert_called_once()
        self.assertIn("Working | step |", self.log.getvalue())
        self.assertNotIn("PRIVATE", self.log.getvalue())
        self.assertFalse(any(worker.is_alive() for worker in self.log.workers))

    def test_closed_pipe_does_not_interrupt_a_step(self):
        with patch.object(self.log, "write", side_effect=BrokenPipeError):
            with lab.StepProgress("tester", logged=True) as progress:
                progress._thread.join(5)
                self.assertFalse(progress._thread.is_alive())
                self.assertFalse(progress.stop_requested)

    def test_fast_trial_has_no_extra_output(self):
        with patch("agent_runtime.project_progress._FIRST_REPORT", 60):
            with lab.StepProgress("preflight", logged=True) as progress:
                self.assertTrue(progress._thread.is_alive())
        self.assertEqual(self.log.getvalue(), "")
        self.assertFalse(progress._thread.is_alive())

    def test_thread_limit_does_not_skip_or_redispatch_a_step(self):
        def finish(**kwargs):
            self.stop.touch()
            return {"outcome": "observed"}

        self.service.status.return_value["phase"] = "PRIVATE"
        self.service.tick.side_effect = finish
        with patch("threading.Thread.start", side_effect=RuntimeError("can't start new thread")):
            self.assertEqual(lab.drive(self.service, None, {}, self.stop), "hold")
        self.service.tick.assert_called_once()
        self.assertEqual(self.output.getvalue(), "RUNNING step | calls 11\n")
        self.assertEqual(self.log.getvalue(), "")
