"""Terminal feedback and a graceful stop at one durable project step."""
from __future__ import annotations

import signal
import sys
import threading
import time


_FIRST_REPORT = 5
_INTERVAL = 15


class StepProgress:
    """Keep the CLI alive through receipt settlement and the final state save.

    The process runner already isolates providers in their own sessions. Catch
    SIGINT only around a controller tick so prompts and waits remain cancellable.
    A stop ends this CLI invocation, leaving normal run recovery rules intact.
    """

    def __init__(self, phase, *, logged=False):
        self.phase = phase if isinstance(phase, str) and phase.isidentifier() and len(phase) <= 64 else "step"
        if self.phase == "reconcile":
            self.phase = "reconcile/discovery"
        # A foreground trial pipes stderr into its log. It has its own stop
        # mechanism and must retain the caller's interrupt handling.
        self._logged = logged
        self.stop_requested = False
        self._stream = sys.stderr
        self._done = threading.Event()
        self._thread = None
        self._previous = None

    def _interrupt(self, signum, frame):
        # Never acquire a lock or use a buffered stream in a signal handler.
        if self.stop_requested:
            raise KeyboardInterrupt
        self.stop_requested = True

    def _report(self):
        start = time.monotonic()
        deadline = start + _FIRST_REPORT
        announced = False
        while not self._done.wait(0.25):
            now = time.monotonic()
            if now < deadline and self.stop_requested == announced:
                continue
            announced = self.stop_requested
            message = f"Working | {self.phase} | {int(now - start)}s elapsed"
            if not self._logged:
                message += (" | Stopping after this step. Ctrl+C again forces an interrupt and may lose a result."
                            if announced else " | Ctrl+C stops after this step.")
            try:
                print(message, file=self._stream, flush=True)
            except (OSError, ValueError):
                return  # The terminal closed. The controller still owns the step.
            deadline = now + _INTERVAL

    def __enter__(self):
        try:
            if self._stream is not None and (self._logged or self._stream.isatty()):
                self._thread = threading.Thread(target=self._report, daemon=True)
                try:
                    self._thread.start()
                except RuntimeError:
                    # Exhausting the thread allowance must not fail the step.
                    self._thread = None
            if (not self._logged and threading.current_thread() is threading.main_thread()
                    and signal.getsignal(signal.SIGINT) not in (None, signal.SIG_IGN)):
                self._previous = signal.signal(signal.SIGINT, self._interrupt)
        except BaseException:
            self._done.set()
            raise
        return self

    def __exit__(self, *exc):
        if self._previous is not None:
            signal.signal(signal.SIGINT, self._previous)
        self._done.set()
        if self._thread is not None:
            self._thread.join()
