"""Detach one local project supervisor after a private, lock-bound handshake."""
from __future__ import annotations

import fcntl
import os
from pathlib import Path
import signal
import socket
import stat
import subprocess
import sys
import threading

from control_plane_core import fingerprint

from .controller import Controller
from .io import Busy, Closed, atomic_json, locked
from .project import Project
from .project_context import is_project
from .recovery import TERMINAL
from .service import RunService
from .store import Store


START_TIMEOUT = 15
_FAILED = "Background startup failed. No work was dispatched. Check agentctl status."


def supervisor_active(root):
    """Observe the exclusive supervisor lock. A stale PID or health file proves nothing."""
    try:
        directory = os.open(Path(root) / "supervisor", os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open("writer.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise Closed("Invalid supervisor lock.")
            # Multiple simultaneous status readers are compatible.
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False
        finally:
            os.close(fd)
    except FileNotFoundError:
        return False
    except OSError:
        raise Closed("Cannot verify the supervisor lock.") from None


def _identity(state):
    return fingerprint([state["run_id"], state["policy_hash"], state["runtime_hash"]])


def _checked(root):
    """Validate the original authority, installed runtime, project pointer and private directory."""
    try:
        state = Controller(root).state
        if (not is_project(state) or Project(state["policy"]["product"]).root() != root
                or state["status"] in TERMINAL):
            raise Closed("Invalid run")
    except Exception:
        raise Closed("Background mode requires the current, verified, unfinished local project run.") from None
    if state["policy"]["project_workflow"].get("review_code", False) is not False:
        raise Closed("This run requires --review-code. Resume it in the foreground.")
    if state["policy"]["project_workflow"].get("production_checks"):
        raise Closed("Production checks require the original driver. Use agentctl resume --one in the foreground.")
    return _identity(state)


def check_background(root):
    """Preflight only. The child repeats validation after acquiring its real lock."""
    root = Path(root).absolute()
    if supervisor_active(root):
        raise Busy("A supervisor is already active. Check agentctl status.")
    return _checked(root)


class _ProjectService(RunService):
    """Publish only operational counters in health.json, never the full status document."""
    # Owner-only holds resume by a new durable revision. The explicit
    # service and the detached module use the same polling semantics.
    idle_on_hold = True

    def __init__(self, root, binding):
        super().__init__(root)
        self.binding = binding

    def _summary(self, state):
        if (state["run_id"] != self.root.name or type(state["paused"]) is not bool
                or type(state["model_calls"]) is not int or type(state["revision"]) is not int
                or state["status"] not in TERMINAL | {"RUNNING", "WAITING_EXTERNAL", "NEEDS_DECISION",
                                                       "FAILED", "BLOCKED_POLICY"}):
            raise Closed("Invalid supervisor observation.")
        return {key: state[key] for key in ("run_id", "status", "paused", "revision", "model_calls")}

    def status(self):
        state = Store(self.root).state
        if _identity(state) != self.binding:
            raise Closed("Run identity changed.")
        return self._summary(state)

    def tick(self):
        # A budget increase advances the revision but preserves the original
        # policy hash. Check that binding again before each controller entry.
        self.status()
        outcome = super().tick()
        if "state" in outcome:
            outcome["state"] = self._summary(outcome["state"])
        return outcome


def service_for_run(root):
    """Use the same project safeguards when a persistent worker owns the loop."""
    state = Store(root).state
    if "project_workflow" not in state["policy"]:
        return RunService(root)
    # A service manager may restart a completed unit after the owner has
    # already moved to another project run. There is no work left to launch.
    binding = _identity(state) if state["status"] in TERMINAL else _checked(root)
    return _ProjectService(root, binding)


def _serve(root, binding, channel):
    from .supervisor import supervise

    stop = threading.Event()
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    service = _ProjectService(root, binding)

    def ready():
        # A parent that timed out or disappeared before acknowledgement must
        # never leave an unreported process making model calls.
        with locked(root):
            if _checked(root) != binding or stop.is_set():
                raise Closed("Background run changed.")
            service.status()
            channel.settimeout(START_TIMEOUT)
            channel.sendall(b"R")
            if channel.recv(1) != b"G":
                raise Closed("Background startup abandoned.")
            channel.close()

    try:
        supervise(root, stop=stop, service=service, ready=ready)
        return 0
    except Exception as exc:
        if channel.fileno() != -1:
            try:
                channel.sendall(b"B" if isinstance(exc, Busy) else b"F")
            except OSError:
                pass
        else:
            # Never include paths, raw exceptions, diagnostics or provider data.
            # Reacquire the lock before writing so a successor owns its own health.
            with locked(root / "supervisor"):
                atomic_json(root / "health.json", {"state": "error", "error": "SUPERVISOR_STOPPED"})
        return 1


def start_background(root):
    """Return a PID only after the detached child has acquired the supervisor lock."""
    root = Path(root).absolute()
    binding = check_background(root)
    trusted = str(Path(__file__).resolve().parents[1])
    if os.pathsep in trusted:
        raise Closed("The controller import directory contains a path separator.")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    env["PYTHONPATH"] = trusted
    parent, child = socket.socketpair()
    process = None
    with parent, child:
        try:
            process = subprocess.Popen(
                [sys.executable, "-B", "-S", "-P", "-m", "agent_runtime.project_supervisor",
                 str(root), binding, str(child.fileno())],
                cwd="/", env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, pass_fds=(child.fileno(),), start_new_session=True, umask=0o077)
            child.close()
            parent.settimeout(START_TIMEOUT)
            response = parent.recv(1)
            if response == b"B":
                raise Busy("A writer already owns this run. Check agentctl status.")
            if response != b"R":
                raise Closed(_FAILED)
            # Reap the child in long-lived API hosts. A CLI may exit immediately.
            threading.Thread(target=process.wait, daemon=True).start()
            parent.sendall(b"G")
            return process.pid
        except (OSError, RuntimeError) as exc:
            if process is not None:
                process.kill()
                process.wait()
            if isinstance(exc, Closed):
                raise
            raise Closed(_FAILED) from None


if __name__ == "__main__":
    with socket.socket(fileno=int(sys.argv[3])) as channel:
        raise SystemExit(_serve(Path(sys.argv[1]), sys.argv[2], channel))
