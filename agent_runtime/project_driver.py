"""Foreground recovery for a checkout with the original trusted trial driver."""
from importlib.util import find_spec
from pathlib import Path

from control_plane_core import fingerprint

from .io import Closed
from .production_checks import require_driver


def needs_driver(state):
    task = state.get("task")
    if not state["policy"].get("project_workflow", {}).get("production_checks"):
        return False
    if task:
        return task["phase"] not in {"merge", "postmerge", "done"}
    return len(state["completed"]) < len(state["goal"]["items"])


def _bundled_driver():
    # Only a source checkout has this optional integration. Check both
    # namespace packages before import, so an unrelated installed package
    # or a product-side scripts/__init__.py can never supply code.
    directory = Path(__file__).resolve().parents[1]
    for package in ("scripts", "scripts.history_trials"):
        directory /= package.split(".")[-1]
        spec = find_spec(package)
        if (spec is None or spec.origin is not None or not directory.is_dir()
                or directory.resolve() != directory
                or {Path(p).resolve() for p in spec.submodule_search_locations or ()} != {directory}):
            return None
    from scripts.history_trials import run
    return run.production_driver()


def foreground_driver(state):
    """Reattach checks, never the trial's delegation or spending grant.

    Only the bundled checkout can supply the adapter. A saved run identifies
    its contract by digest and must never specify an import or executable.
    """
    if not needs_driver(state):
        return None
    pending = state.get("pending")
    if pending and pending.get("kind") in {"verify", "guard-check"}:
        request = pending.get("request")
        if (not isinstance(request, dict) or request.get("kind") != pending["kind"]
                or request.get("run_id") != state["run_id"]
                or pending.get("id") != fingerprint(request)):
            raise Closed("Verification intent changed. Restore the original session.")
    try:
        driver = _bundled_driver()
        require_driver(state["policy"], driver)
        return driver
    except (ImportError, OSError, ValueError, Closed):
        pass
    raise Closed("Use the original controller checkout and matching production check driver "
                 "for this session. Run its scripts/agentctl status from the original product.",
                 code="CHECK_DRIVER_CHANGED")
