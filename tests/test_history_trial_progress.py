"""Foreground trial feedback must work through a pipe without advancing the run."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import signal
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from scripts.history_trials import run as lab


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
