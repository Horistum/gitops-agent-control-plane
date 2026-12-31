"""Return one reviewed local candidate for a bounded, owner-requested repair."""
from __future__ import annotations

from control_plane_core import fingerprint, required_reviews

from .authorization import approval_binding, risk_exceeded
from .cooldown import COOLDOWN_FILE, Cooldown
from .git import GitRepository
from .io import Closed
from .project_restore import _display, select
from .recovery import can_cancel_pending_model, pending_model_frame
from .reverification import recovery_binding
from . import project_checks, project_repairs
from .roles import repair


def _check_feedback(reason):
    if (not isinstance(reason, str) or not reason.strip() or len(reason) > 1000
            or any(not c.isprintable() and c not in "\n\t" for c in reason)):
        raise Closed("Describe the required correction in 1 to 1000 characters.")


def _require_revision(state, root, *, restoring=False):
    """Same eligibility check for status, terminal preview and locked dispatch."""
    task = state.get("task") or {}
    policy = state["policy"]
    if task.get("coverage_review"):
        raise Closed("Complete the independent review before revising this candidate.")
    if (not task or not task.get("working_set") or task["base"] == task["head"]
            or state.get("paused") or state.get("owner_intent") or state.get("technical_recovery")
            or policy["publication"]["kind"] != "local" or state["goal"]["auto_merge_ceiling"] != "none"
            or state.get("external_budget") or task.get("pr") or task.get("merge_sha")
            or task.get("base_refresh") or task.get("context_retrieval") or risk_exceeded(state)):
        raise Closed("Revision requires an active unmerged local candidate. Check agentctl status.")

    reviews = required_reviews({"risk": task["risk"], "critical": task.get("critical", False),
                                "adaptive": policy.get("adaptive_agent_graph", True),
                                "challenge": policy["challenge"]})
    pending = state.get("pending")
    held = task["phase"] == "await_human"
    phase = task.get("resume_phase") if held else task["phase"]
    if pending:
        if restoring:
            raise Closed("Resolve the pending operation before restoring changes.")
        # Never discard a tester's proposal, a completed receipt or a worker
        # journal. A lost call needs a separate, named cost acknowledgement.
        if (not held or phase not in ["tester", *reviews] or not can_cancel_pending_model(state)
                or pending.get("dispatch_state") != "dispatched"
                or (state.get("diagnostic") or {}).get("code") != "MODEL_OUTCOME_UNKNOWN"):
            raise Closed("Resolve the pending operation before requesting changes.")
        pending_model_frame(state, pending["id"])
        if root is not None:
            receipt = root / "receipts" / (pending["id"] + ".json")
            if receipt.exists() or receipt.is_symlink():
                raise Closed("Reconcile the recorded response with agentctl retry before requesting changes.")
            if policy["reasoning"]["kind"] == "codex":
                Cooldown(root / COOLDOWN_FILE).check()
    elif held:
        approval = (state["status"] == "NEEDS_DECISION" and phase == "merge" and task.get("approvable")
                    and task.get("approval_purpose") == "candidate-merge"
                    and task.get("approval_required") == approval_binding(state))
        failed = (state["status"] == "FAILED" and phase in {"verify", "independent_verify"}
                  and recovery_binding(state))
        result = task["role_results"].get(phase, {})
        blocked = (state["status"] == "FAILED" and phase in ["tester", *reviews]
                   and result.get("verdict") == "blocked"
                   and all(result.get(key) == task[key] for key in ("base", "head", "spec_hash")))
        if not (approval or failed or blocked):
            raise Closed("This hold does not permit a candidate revision. Check agentctl status.")
    elif state["status"] != "RUNNING" or phase not in [
            "verify", "tester", "independent_verify", *reviews, "publish", "ci", "merge"]:
        raise Closed("Cannot revise in this phase. Check agentctl status.")

    if not project_repairs.available(policy, task, "developer"):
        raise Closed("Repair budget exhausted. Review the remaining options with agentctl status.")
    additional = not restoring and project_checks.can_extend(policy, task) and project_checks.data_required(task)
    minimum = int(not restoring) + int(not task.get("frozen_tests") or additional or bool(task.get("supplement"))) + len(reviews)
    remaining = policy["limits"]["model_calls"] - state["model_calls"]
    if remaining < minimum:
        raise Closed(f"Revision needs at least {minimum} model calls. Only {remaining} remain.")
    return minimum


def can_revise(state, root=None, *, restoring=False):
    try:
        _require_revision(state, root, restoring=restoring)
    except Closed:
        return False
    return True


def _intent(state, repo, feedback, ids, restoring):
    selected, edits = select(repo, state, ids, restoring=restoring) if ids or restoring else ([], [])
    if selected and "edit_regions" in state["task"]:
        from .project_edits import active_regions
        active_regions(repo, dict(state["task"], revision_hunks=[h.scope() for h in selected]))
    # The decision hash does not include every checkpoint or the new text.
    binding = fingerprint({"purpose": "owner-restore/v1" if restoring else "owner-revision/v2",
                           "run": state["run_id"], "revision": state["revision"], "task": state["task"],
                           "feedback": feedback, "selected": [h.scope() for h in selected], "edits": edits,
                           "pending": (state.get("pending") or {}).get("id")})
    return binding, selected, edits


def revise_candidate(engine, name, binding, feedback, ids=()):
    """Invoked by actions.action under the writer lock. No provider dispatch."""
    state, task = engine.state, engine.task
    _check_feedback(feedback)
    pending = state.get("pending")
    restoring = name == "restore"
    _require_revision(state, engine.root, restoring=restoring)
    expected, selected, edits = _intent(state, engine.repo, feedback, ids, restoring)
    if binding != expected or (name == "revise-effect") != bool(pending):
        raise Closed("Candidate revision changed. Review the candidate again.")
    # The active pointer is outside the run checkpoint and can move during input.
    from .project import Project
    from .project_context import is_project
    if is_project(state) and Project(engine.policy["product"]).root() != engine.root:
        raise Closed("Revision requires the current local project run.")
    if engine.repo.resolve("refs/heads/" + engine.policy["base_branch"]) != task["base"]:
        raise Closed("The run's base branch changed. Revision refused.")
    if selected:
        ref = f"refs/heads/agent/{state['run_id']}/{task['id']}/{task['attempt']}"
        if engine.repo.resolve(ref) != task["head"]:
            raise Closed("The candidate branch changed. Review the candidate again.")
    ledger = engine.store.token_budget
    if ledger is not None:
        ledger.check_run(state)
        if pending and not ledger.pending(pending["id"]):
            raise Closed("Reconcile the recorded model charge before requesting changes.")

    if pending:
        from .actions import _abandon_model
        # Same receipt, cooldown, budget and exact-frame checks as retry-effect.
        # This advances the epoch, retaining the unknown reservation and cost.
        _abandon_model(engine, pending["id"], retry=True)
    else:
        state["effect_epoch"] += 1

    # Keep immutable receipts and frozen assertions. The shared reducer clears
    # candidate proofs, reviews, CI and merge authority, retaining plan scope.
    repair(engine, "developer", {"phase": "owner", "kind": "revision",
                                 "head": task["head"], "detail": feedback})
    if not restoring and project_checks.can_extend(engine.policy, task) and project_checks.data_required(task):
        affected = [row["id"] for row in engine.item()["acceptance"] if row["kind"] == "behavior"]
        project_checks.request_extension(engine.policy, task, feedback, affected)
    if task.get("verification_recovery"):
        task.setdefault("verification_recovery_history", []).append(task.pop("verification_recovery"))
    for key in ("approval_purpose", "approvable", "resume_phase", "hold_kind", "retryable",
                "independent_baseline", "production_head", "search_results", "external_facts",
                "requested_files", "context_rounds", "context_activity"):
        task.pop(key, None)
    task["role_results"].pop("developer", None)
    if not task.get("frozen_tests"):
        task["role_results"].pop("tester", None)
    task["memory"].pop("developer", None)
    task.pop("revision_hunks", None)
    if restoring:
        # The next tick performs the normal durable, path-checked commit. No
        # model is needed. It still has to pass verification and fresh review.
        task.update(proposal={"edits": edits, "restored": [h.scope() for h in selected]}, phase="apply_developer")
    elif selected:
        task["revision_hunks"] = [h.scope() for h in selected]
    state.update(status="RUNNING", phase=task["phase"])


def revise(root, feedback, ids=None):
    return _request(root, feedback, ids, restoring=False)


def _request(root, feedback, ids, *, restoring):
    """Preview without a lock, then authorize an exact repair, never a merge."""
    from .service import RunService
    from .project_supervisor import supervisor_active
    from .terminal_review import _escape, _patch, _review, _snapshot

    _check_feedback(feedback)
    service = RunService(root)
    store, decision = _snapshot(service)
    if (decision["diagnostic"] or {}).get("code") in {"AUTHORITY_CHANGED", "RUNTIME_CHANGED"}:
        raise Closed("Use the original controller and authority. Check agentctl status.")
    minimum = _require_revision(store.state, service.root, restoring=restoring)
    repo = GitRepository(service.root / "product.git", store.state["policy"]["base_branch"])
    binding, selected, _ = _intent(store.state, repo, feedback, ids, restoring)
    _review(store, decision, full=False)
    _patch(service, decision, required=True, full=False)
    print("Owner correction |", _escape(feedback))
    if selected:
        print("Selected source changes | untrusted text with control characters escaped")
        _display(selected, full=True)
    print("This uses one repair and clears merge approval. Frozen tests remain mandatory.")
    supervised = supervisor_active(root)
    if supervised:
        print("Supervisor active. Eligible work may advance automatically and incur additional charges.")
    if restoring:
        print("The next step applies only these reversals, without a model call.")
        print(f"Later testing and review will require at least {minimum} model calls.")
    else:
        if (project_checks.can_extend(store.state["policy"], store.state["task"])
                and project_checks.data_required(store.state["task"])):
            print("This data-handling revision also requires a new independent regression test.")
        print(f"The next step shares this feedback with the model. At least {minimum} calls will be needed.")
    if "tokens" in store.state["policy"]["limits"]:
        budget = service.usage()["token_budget"]
        print("Remaining tokens", budget["remaining"], "| no increase included")
    name = "restore" if restoring else "revise"
    if decision["pending_effect"]:
        name = "revise-effect"
        print("Abandon the displayed uncertain call. It may already have been charged.")
        print("It stays in the budget. Further calls on resume may incur additional charges.")
    try:
        answer = input(f"Type '{name}' to confirm or press Enter to leave unchanged > ")
    except (KeyboardInterrupt, EOFError):
        answer = ""
    if answer.strip() != name:
        print("No action taken.")
        return 0
    if not supervised and supervisor_active(root):
        raise Closed("Supervisor started during confirmation. Review agentctl status before acting.")
    service.act(name, decision["decision_hash"], binding=binding, reason=feedback,
                hunks=[h.id for h in selected])
    if supervisor_active(root):
        print("Correction recorded. Next: agentctl status")
        return 0
    print("Correction recorded. No model call was made.")
    print("Next: agentctl resume --one" if restoring else "Next: agentctl resume")
    return 0
