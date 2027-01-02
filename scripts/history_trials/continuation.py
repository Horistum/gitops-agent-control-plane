"""Reopen one settled history trial under an explicit, larger lifetime allowance."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from pathlib import Path

from control_plane_core import fingerprint
from agent_runtime.io import Closed, atomic_json, digest, locked, read_json
from agent_runtime.project import Project, _private
from agent_runtime.project_budget import _increase, _snapshot
from agent_runtime.project_pause import PAUSE_FILE
from agent_runtime.service import RunService
from agent_runtime.store import Store
from agent_runtime.token_budget import TOKEN_FILE

from .gates import Grant, require


def _binding(root, row, state):
    # runtime_hash covers the installed controller. Also bind this supervisor,
    # its acceptance checks, the stored run, and the complete reservation log.
    scripts = {p.name: digest(p.read_bytes()) for p in Path(__file__).parent.glob("*.py")}
    return fingerprint([str(root), scripts, row, state, digest((root / TOKEN_FILE).read_bytes())])


def seal(row, grant, status, usage):
    """Offer continuation only on a settled global admission stop before approval."""
    details = (status.get("diagnostic") or {}).get("details", {})
    if (row["outcome"] != "retry" or row["status"] != "BLOCKED_POLICY" or
            row["stop"] != "TOKEN_BUDGET_EXHAUSTED" or details.get("scope") != "run"
            or not status.get("item")):
        return
    state = Store(grant.root).state
    if state["model_calls"] >= state["policy"]["limits"]["model_calls"]:
        return
    row.update(base=grant.base, delegated=grant.allow_private_merge, limit=usage["token_budget"]["limit"],
               needed=row["tokens"] + details["estimated"])
    row["checkpoint"] = _binding(grant.root, row, state)


def session_directory(path):
    session = path.expanduser().absolute()
    require(session.parent == Path.home().resolve() and session.name.startswith("agentctl-trials."),
            "Use the original private agentctl-trials directory under HOME.")
    _private(session)
    _private(session / "state")
    return session


def _open(args, session):
    reports = read_json(session / "results.json")
    require(isinstance(reports, list) and 1 <= len(reports) <= 3 and isinstance(reports[-1], dict),
            "Expected a retained trial report.")
    row = reports[-1]
    require({"base", "delegated", "tokens", "calls", "limit", "failed_checks"} <= row.keys()
            and isinstance(row["failed_checks"], list) and row.get("run") == args.run_id
            and row.get("checkpoint") and row.get("outcome") == "retry"
            and row.get("stop") == "TOKEN_BUDGET_EXHAUSTED" and row.get("status") == "BLOCKED_POLICY",
            "The most recent trial has no matching budget continuation checkpoint.")
    require(not args.allow_private_merge or row["delegated"] is True,
            "Cannot add private merge delegation during continuation.")
    product = _private(session / f"product-{len(reports)}")
    project = Project(product)
    root = project.root()
    require(root.name == args.run_id and root.is_relative_to(session / "state"),
            "The trial is no longer the current local run.")
    return reports, product, RunService(root)


def _authorize(args, session, row, service, product, sources, minimum):
    """Called under both driver and writer locks. An interrupted grant is never charged twice."""
    root = service.root
    review = _snapshot(root)
    state, budget = review.store.state, review.budget
    policy = state["policy"]
    require(policy["reasoning"]["kind"] == "codex" and policy["execution"]["kind"] == "podman"
            and policy["project_workflow"].get("coordinated_review") == "v1"
            and set(policy["allowed_paths"]) == set(sources) and state["base"] == row["base"]
            and not state.get("pending") and not state.get("technical_recovery")
            and budget["charged"] == row["tokens"] and budget["recorded"] == row["calls"]
            and not budget["unknown"] and not budget["not_dispatched"] and not budget["overrun"],
            "Trial authority or accounting mismatch.")
    grant = Grant(root, product, row["base"], state["policy_hash"], state["runtime_hash"],
                  frozenset(sources), frozenset(policy["test_paths"]), minimum, args.allow_private_merge)
    status, decision = grant._read(service)
    require(not decision["archived"] and not decision["merge_sha"] and not status["completed"]
            and status["product"]["base_ref_sha"] == grant.base
            and not any(r["action"] == "approve" for r in state.get("human_actions", [])),
            "A continuation requires an unapproved trial on its original base.")
    require(not any(p.exists() or p.is_symlink() for p in (session / "STOP", root / PAUSE_FILE)),
            "A stop or pause was requested. No further work authorized.")

    # Commit the expected post-grant identity first. A crash after the owner
    # action but before the first tick can replay exactly that revision once.
    marker = session / "continuation.json"

    def expected(after, revision):
        snapshot = dict(after, updated_at=None, revision=revision, history=after.get("history", [])[-1000:])
        return dict(total=args.tokens, delegated=args.allow_private_merge, binding=_binding(root, row, snapshot))

    if state["status"] == "RUNNING":
        require(budget["limit"] == args.tokens and read_json(marker) == expected(state, state["revision"]),
                "Previous continuation changed. No additional authorization.")
    else:
        saved = dict(row)
        binding = saved.pop("checkpoint")
        require(state["status"] == "BLOCKED_POLICY" and review.estimate is not None
                and budget["limit"] == row["limit"] and binding == _binding(root, saved, state),
                "Budget stop changed. No additional authorization.")
        _increase(review, args.tokens, before_save=lambda after: atomic_json(
            marker, expected(after, after["revision"] + 1)))
    print("Continuing", root.name, "| total", args.tokens, "| already charged", budget["charged"],
          "| calls", row["calls"], "of", policy["limits"]["model_calls"], flush=True)
    return grant, policy["execution"], state["revision"]


@contextmanager
def reopen(args, session, sources, minimum):
    """Bind the final report and retain exclusive ownership through its replacement."""
    with ExitStack() as locks:
        try:
            reports, product, service = _open(args, session)
            row = reports.pop()
            locks.enter_context(locked(service.root / "project-driver"))
            with locked(service.root):
                grant, execution, revision = _authorize(args, session, row, service, product, sources, minimum)
        except (ValueError, LookupError, TypeError, AttributeError, RecursionError, OverflowError):
            raise Closed("Invalid retained trial data. Cannot continue.") from None
        yield reports, service, grant, execution, list(row["failed_checks"]), revision
