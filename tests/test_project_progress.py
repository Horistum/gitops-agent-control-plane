"""Progress and interruption checks with disposable Git and an offline provider."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import signal
import sys
import threading
import unittest
from unittest.mock import patch

from agent_runtime.io import run
from agent_runtime.project_progress import StepProgress
from agent_runtime.store import Store
import test_project_cli as fixtures


class ProjectInterruptTests(unittest.TestCase):
    def setUp(self):
        case = self.case = fixtures.ProjectTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.isolated_test_peer()
        case.invoke(*case.setup, "--tokens", "320000")
        self.handler = signal.getsignal(signal.SIGINT)
        self.addCleanup(signal.signal, signal.SIGINT, self.handler)
        signal.signal(signal.SIGINT, signal.default_int_handler)

    def test_child_signals_parent_then_finishes_without_losing_or_repeating_the_call(self):
        dispatched = []

        def signalling_peer(argv, **kwargs):
            envelope = json.loads(kwargs["data"])
            if "input" in envelope:
                dispatched.append(envelope["input"]["phase"])
                script = ("import os, signal, sys\n"
                          "os.kill(os.getppid(), signal.SIGINT)\n"
                          "os.execv(sys.argv[1], sys.argv[1:])\n")
                argv = [sys.executable, "-c", script, *argv]
            return run(argv, **kwargs)

        with patch("agent_runtime.reasoning.run", side_effect=signalling_peer):
            output = self.case.invoke("run", "Return two", answer="run", expected=130)
        self.assertIn("Stopped after the current step", output)
        self.assertEqual(dispatched, ["discovery"])
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
        state = Store(self.case.project.root()).state
        self.assertIsNone(state["pending"])
        self.assertEqual((state["status"], state["phase"]), ("RUNNING", "baseline"))
        with patch("agent_runtime.reasoning.run") as provider:
            usage = json.loads(self.case.invoke("usage", "--json"))
            self.assertEqual((usage["reserved_calls"], usage["recorded_calls"], usage["unknown_outcomes"]),
                             (1, 1, 0))
            self.assertIn("baseline -> architect", self.case.invoke("resume", "--one", expected=2))
            provider.assert_not_called()

    def test_second_interrupt_forces_stop_and_keeps_unknown_effect_protection(self):
        def stop_twice(*args):
            signal.raise_signal(signal.SIGINT)
            signal.raise_signal(signal.SIGINT)

        with patch("agent_runtime.reasoning.Reasoning.execute", side_effect=stop_twice) as provider:
            self.assertIn("No automatic retry", self.case.invoke("run", "Return two", answer="run", expected=130))
            self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
            self.assertIn("MODEL_OUTCOME_UNKNOWN", self.case.invoke("resume", expected=2))
            provider.assert_called_once()

    def test_confirmation_remains_immediately_interruptible(self):
        with patch("builtins.input", side_effect=KeyboardInterrupt), patch("agent_runtime.reasoning.run") as call, \
                redirect_stderr(StringIO()), redirect_stdout(StringIO()):
            code = fixtures.main(["run", "Return two", "--product", str(self.case.product)])
        self.assertEqual(code, 130)
        call.assert_not_called()
        self.assertFalse(self.case.project.current.exists())


class ProgressOutputTests(unittest.TestCase):
    def test_safe_tty_progress_and_stop_notice_use_only_stderr(self):
        reported, stopping = threading.Event(), threading.Event()

        class Terminal(StringIO):
            def isatty(self):
                return True

            def write(self, text):
                count = super().write(text)
                if "elapsed" in text:
                    reported.set()
                if "Stopping after" in text:
                    stopping.set()
                return count

        with redirect_stdout(StringIO()) as out, redirect_stderr(Terminal()) as err, \
                patch("agent_runtime.project_progress._FIRST_REPORT", 0):
            with StepProgress("developer\nPRIVATE") as progress:
                self.assertTrue(reported.wait(3))
                progress._interrupt(signal.SIGINT, None)
                self.assertTrue(stopping.wait(3))
        self.assertEqual(out.getvalue(), "")
        self.assertNotIn("PRIVATE", err.getvalue())
        self.assertIn("Working | step |", err.getvalue())
        self.assertIn("Ctrl+C again", err.getvalue())
        self.assertFalse(progress._thread.is_alive())

    def test_redirected_stream_creates_no_heartbeat_thread(self):
        with redirect_stderr(StringIO()) as err, patch("threading.Thread") as thread:
            with StepProgress("developer"):
                thread.assert_not_called()
        self.assertEqual(err.getvalue(), "")
