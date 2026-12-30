"""One local supervisor; all authoritative transitions still use Controller.tick."""
from datetime import datetime, timezone
from pathlib import Path
import threading

from .io import atomic_json, locked


def supervise(root, *, poll_seconds=5, max_backoff=60, stop=None, max_ticks=0,
              service=None, wait=None, ready=None):
    from .project_pause import apply_pause

    root = Path(root).resolve()
    if not 0 < poll_seconds <= max_backoff <= 60 or max_ticks < 0:
        raise ValueError("Supervisor bounds must satisfy 0 < poll <= backoff <= 60")
    stop = stop or threading.Event()
    wait = wait or stop.wait
    delay, ticks = poll_seconds, 0
    with locked(root / "project-driver"), locked(root / "supervisor"):
        if service is None:
            from .project_supervisor import service_for_run
            service = service_for_run(root)
        idle_on_hold = getattr(service, "idle_on_hold", False)
        if ready is not None:
            ready()
        held_revision = None
        while not stop.is_set() and (not max_ticks or ticks < max_ticks):
            deferred = apply_pause(root)
            observed = service.status()
            # A local project at a stable owner hold needs no controller, Git
            # or health rewrite until an owner action changes the revision.
            if not deferred and held_revision is not None and observed.get("revision") == held_revision:
                ticks += 1
                wait(poll_seconds)
                continue
            started = datetime.now(timezone.utc).isoformat()
            atomic_json(root / "health.json", {"state": "ticking", "tick_started_at": started,
                                               "observed": observed})
            outcome = {"outcome": "busy"} if deferred else service.tick()
            ticks += 1
            state = outcome.get("state") or service.status()
            waiting = outcome.get("outcome") == "busy" or state["status"] == "WAITING_EXTERNAL"
            seconds = delay if waiting else (poll_seconds if state.get("paused") or state["status"] != "RUNNING" else 0)
            atomic_json(root / "health.json", {"state": "waiting" if seconds else "running",
                "tick_started_at": started, "tick_finished_at": datetime.now(timezone.utc).isoformat(),
                "next_poll_seconds": seconds, "observed": state})
            if state["status"] in {"COMPLETED", "CANCELLED"}:
                atomic_json(root / "health.json", {"state": "finished", "observed": state})
                return state
            held_revision = (state.get("revision") if idle_on_hold and seconds and not waiting
                             else None)
            if seconds:
                wait(seconds)
            delay = min(max_backoff, delay * 2) if waiting else poll_seconds
        state = service.status()
        atomic_json(root / "health.json", {"state": "stopped", "observed": state})
        return state
