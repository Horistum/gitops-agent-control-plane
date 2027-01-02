"""Cooperative stop requests for a busy local project supervisor."""
from pathlib import Path

from .decisions import decision_document
from .io import Busy, Closed, atomic_json, locked, read_json
from .project_context import is_project
from .recovery import TERMINAL
from .service import RunService
from .store import Store, validate_authority


PAUSE_FILE = "project-pause.json"


def _marker(store):
    state = store.state
    validate_authority(state)
    if not is_project(state) or state["run_id"] != store.root.name:
        raise Closed("A queued pause requires the active local project run.")
    # If we crash after recording pause, a subsequent continue supersedes
    # this request even when the file has survived both decisions.
    previous = next((row["action_id"] for row in reversed(state.get("human_actions", []))
                     if row["action"] in {"pause", "continue"}), None)
    return {"run_id": state["run_id"], "policy_hash": state["policy_hash"], "previous": previous}


def queue_pause(store):
    """Keep the request separate from the controller checkpoint and its writer."""
    root = store.root
    with locked(root / "pause-queue"):
        marker = _marker(store)
        current = Store(root)
        if (marker != _marker(current) or current.state["paused"]
                or current.state["status"] in TERMINAL):
            raise Closed("Pause state changed. Check agentctl status.")
        atomic_json(root / PAUSE_FILE, marker)


def apply_pause(root):
    """Return True to defer a tick if the request still awaits the writer."""
    root = Path(root)
    path = root / PAUSE_FILE
    if not path.exists() and not path.is_symlink():
        return False
    try:
        with locked(root / "pause-queue"):
            try:
                marker = read_json(path, maximum=512)
            except FileNotFoundError:
                return False
            store = Store(root)
            if marker == _marker(store) and not store.state["paused"] and store.state["status"] not in TERMINAL:
                decision = decision_document(store.state)
                try:
                    RunService(root).act("pause", decision["decision_hash"])
                except Busy:
                    return True
                except Closed:
                    # A concurrent owner decision can race the snapshot.
                    if Store(root).state["revision"] != store.state["revision"]:
                        return True
                    raise
            path.unlink()
    except Busy:
        return True
    return False
