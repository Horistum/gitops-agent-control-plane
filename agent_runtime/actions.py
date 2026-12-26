"""Owner commands with exact bindings and quiescent upgrade/retirement gates."""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import uuid

from control_plane_core import fingerprint, retirement, upgrade_boundary
from .controller import Controller
from .authorization import risk_exceeded
from .decisions import TERMINAL, approval_binding, decision_document, work_binding
from .diagnostics import record, safe_text
from .discovery import remember_discovery
from .github import outage
from .io import Closed, Unavailable, locked
from .lifecycle import require_own_merge
from .recovery import reset_technical_recovery, technical_failure
from .store import Store, runtime_fingerprint, validate_authority
from .observations import status_document


def close_unmerged(engine):
    """Look at what this attempt may have published, close it and report what GitHub shows.

    An unwelcome answer is a result as well: the owner decides about it. Only a question
    without an answer raises.
    """
    task = engine.task
    if task.get("merge_sha"):
        return {"merged": task["merge_sha"]}
    if not engine.github:
        merged = engine.repo.merged_locally(task["base"], task["head"])
        return {"merged": merged} if merged else {}
    published, branch = task.get("pr") or {}, task.get("branch")
    if not published and not branch:
        return {}  # Nothing of this attempt has left the machine.

    def outcome(pull):
        """None while the pull request is open and shows a commit of this attempt."""
        shown = (pull.get("head") or {}).get("sha")
        merged = pull.get("merge_commit_sha") if pull.get("merged_at") else None
        if pull.get("state") == "closed" and not merged:
            return {"closed": pull["number"]}
        try:
            engine.github.identity(pull, shown if shown == published.get("head") and not merged else task["head"])
        except Closed as exc:
            return {"unsettled": f"{exc}; it was {'merged as ' + merged if merged else 'left open'}"}
        return {"merged": merged} if merged else None

    def close(_):
        pull = engine.github.pull(published["number"]) if published else engine.github.find(branch)
        if pull is None:
            return {"unpublished": f"No pull request was found for branch {branch}"}
        result = outcome(pull)
        if not result:
            # A refusal proves nothing, and a concurrent merge must not be called
            # cancellation. What the pull request shows afterwards decides.
            with contextlib.suppress(Closed):
                engine.github.api(engine.github.prefix + f"/pulls/{pull['number']}", "PATCH", {"state": "closed"})
            result = outcome(engine.github.pull(pull["number"]))
        if not result:
            raise Unavailable(f"Pull request {pull['number']} is still open", code="CLOSE_NOT_CONFIRMED")
        return result

    return engine.store.effect("close-pr", {"branch": branch, "number": published.get("number"),
                                            "head": task["head"]}, close)


def settle(engine):
    """Find out what became of the attempt. Without an answer this is an outage, not a verdict."""
    task = engine.task
    try:
        result = close_unmerged(engine)
        if result.get("merged"):
            task["merge_sha"] = result["merged"]
            engine.store.save()
            if engine.github:
                engine.repo.fetch_merge(task["merge_sha"])
    except Unavailable:
        raise
    except Exception as exc:
        # A refused question, or an answer in a shape that nobody expected. Neither may keep the owner here.
        raise outage(exc) from exc
    if result.get("merged"):
        try:
            require_own_merge(engine, task["merge_sha"])
        except Closed as exc:
            return {"unsettled": str(exc)}
    return result


def left_behind(task):
    """What stays as it is when the owner does not wait for an answer."""
    if task.get("merge_sha"):
        return f"Merge {task['merge_sha']} was not verified"
    if task.get("pr"):
        return f"Pull request {task['pr']['number']} may still be open"
    if task.get("branch"):
        return f"Branch {task['branch']} may have an open pull request"
    return "The run repository could not be read"


def retire(engine, name, note=None):
    """Archive the attempt and leave it. The note says what stays as it is outside this run."""
    state, task = engine.state, engine.task
    if state.get("pending"):
        engine.store.release("owner " + name)
    if task:
        result = retirement(task, task["attempt"], state["archive"], name, status="cancelled")
        state["archive"].append({**result["previous"], **({"unsettled": note} if note else {})})
        state["attempts"][task["id"]] = result["next_attempt"]
        if task.get("frozen_tests"):
            state.setdefault("carried_tests", {})[task["id"]] = task["frozen_tests"]
        state.setdefault("carried_risks", {})[task["id"]] = task["risk"]
        if name == "replan":
            count = state.setdefault("owner_replans", {}).get(task["id"], 0)
            state["owner_replans"][task["id"]] = count + 1
    elif name == "replan":
        remember_discovery(state)
    state.update(task=None, discovery=None, status="CANCELLED" if name == "cancel" else "RUNNING", phase="reconcile")
    for key in ("reason", "diagnostic", "owner_intent", "stop_after_merge", "technical_recovery"):
        state.pop(key, None)
    if note and name == "cancel":
        state["reason"] = safe_text(f"Owner stopped the run. {note}.")
    state["effect_epoch"] += 1


def retire_attempt(engine, *, final=False):
    """Carry out the saved owner intent. A final cancel ends the run also without an answer."""
    state, task = engine.state, engine.task
    name, note = state["owner_intent"], None
    if task and final and task.get("merge_sha"):
        note = left_behind(task)
    elif task:
        try:
            result = settle(engine)
        except Unavailable as exc:
            if not final:
                raise
            result = {"unsettled": f"{left_behind(task)}: {exc}"}
        note = result.get("unsettled") or result.get("unpublished")
        if result.get("merged"):
            task["phase"] = "postmerge"
            state.update(status="RUNNING", phase="postmerge", stop_after_merge=name == "cancel")
            state.pop("owner_intent")
            return
        if name == "replan" and result.get("unsettled"):
            # A new attempt must not start next to a pull request that is not ours to close.
            state.pop("owner_intent")
            state["effect_epoch"] += 1  # The next command looks again.
            engine.store.save()
            raise Closed(note)
    retire(engine, name, note)


def action(root, name, binding=None, *, decision_hash=None, reason=""):
    root = root.resolve()
    with locked(root):
        # Pause is a stop-only owner action. Do not instantiate a controller
        # whose changed executable identity prevents reaching the upgrade gate.
        engine = None if name == "pause" else Controller(root)
        store = Store(root) if engine is None else engine.store
        state, task = store.state, store.state.get("task")
        validate_authority(state)
        document = decision_document(state)
        if decision_hash is not None and decision_hash != document["decision_hash"]:
            raise Closed("Displayed decision changed; reload before acting")
        if not isinstance(reason, str) or len(reason) > 1000:
            raise Closed("Owner reason must be a bounded string")
        before, unfinished = status_document(state), None
        if ((state.get("technical_recovery") or {}).get("exhausted")
                and name not in {"continue", "pause", "cancel"}):
            raise Closed("Technical retry budget exhausted; continue the exact episode before another recovery action")
        if name == "pause":
            state["paused"] = True
        elif name == "continue":
            reset_technical_recovery(state)
            state["paused"] = False
        elif name in {"approve", "approve-work"}:
            document = decision_document(state)
            work = name == "approve-work"
            purpose = "work-plan" if work else "candidate-merge"
            required = "work_approval_required" if work else "approval_required"
            current = work_binding(state) if work and task else approval_binding(state) if task else None
            if (not task or not task.get("approvable") or state["status"] != "NEEDS_DECISION"
                    or task.get("approval_purpose") != purpose
                    or not work and task.get("resume_phase") != "merge"
                    or binding != task.get(required) or not binding
                    or not document["approvable"] or binding != current):
                raise Closed("Approval must name the exact current " + ("work-plan" if work else "candidate") + " binding and purpose")
            if decision_hash is not None and decision_hash != document["decision_hash"]:
                raise Closed("Displayed decision changed; reload before approving")
            task["work_approval" if work else "approval"] = binding
            task["phase"] = task["resume_phase"]
            state["status"] = "RUNNING"
        elif name == "retry":
            raise Closed("This hold is not retryable: generic retry is retired. Use an offered bound reverify or explicit technical continue.")
        elif name == "reverify":
            from .reverification import reverify
            reverify(engine, binding)
        elif name == "reconcile":
            pending = state.get("pending")
            if not pending or pending["kind"] == "model":
                raise Closed("No replay-safe pending effect to reconcile")
            if task and task["phase"] == "await_human":
                task["phase"] = task["resume_phase"]
            state["status"] = "RUNNING"
        elif name == "reconcile-effect":
            engine.reconcile_model(binding)
        elif name == "retry-effect":
            pending = state.get("pending")
            if (not pending or pending["kind"] != "model" or pending["id"] != binding
                    or pending.get("dispatch_state") == "not_started"):
                raise Closed("Only an explicitly named indeterminate model call may be retried")
            engine.store.recover_model_receipt(binding, getattr(engine.reasoning, "recover_completed", None))
            if (root / "receipts" / (binding + ".json")).exists():
                raise Closed("A recorded model result must be reconciled, not repeated")
            state.setdefault("abandoned_effects", []).append(pending)
            state["pending"] = None
            state["effect_epoch"] += 1
            state["status"] = "RUNNING"
            if task and task["phase"] == "await_human":
                task["phase"] = task["resume_phase"]
        elif name in {"replan", "cancel"}:
            intent = state.get("owner_intent")
            if state["status"] in TERMINAL:
                raise Closed("This run has already ended")
            if (name == "replan" and ((task or {}).get("merge_sha")
                    or state.get("projection", {}).get("satisfied"))):
                raise Closed("Merged work cannot be replanned. Review the merged revision and its evidence.")
            if name == "replan" and risk_exceeded(state):
                raise Closed("Replanning cannot lower risk above the hard goal ceiling", code="RISK_CEILING")
            if name == "replan" and intent == "cancel":
                raise Closed("This run is being cancelled")
            if task and name == "replan" and state.get("owner_replans", {}).get(task["id"], 0) >= 2:
                raise Closed("Owner replan budget exhausted")
            if not task and name == "replan" and state["model_calls"] >= engine.policy["limits"]["model_calls"]:
                raise Closed("Model call budget exhausted; discovery replan cannot reset it", code="MODEL_BUDGET_EXHAUSTED")
            # Cancel waits for an answer about published work. Repeating it ends the run without one.
            final = name == "cancel" and (intent == "cancel" or bool(state.get("stop_after_merge")))
            state["owner_intent"] = name
            state.pop("technical_recovery", None)
            if state.get("pending") and state["pending"]["kind"] != "close-pr":
                # Nobody waits for it any more. A model call writes nothing outside this run, and
                # the pull request shows what became of an unanswered publication or merge.
                engine.store.release("owner " + name)
            engine.store.save()
            try:
                retire_attempt(engine, final=final)
            except Unavailable as exc:
                # The command is saved, and the next steps finish it: at once, unless GitHub named a time.
                if exc.retry_after:
                    technical_failure(engine, exc, int(engine.clock()))
                state.update(status="WAITING_EXTERNAL", reason=safe_text(exc))
                state["diagnostic"] = record(root, state, exc=exc, operation=name)
                unfinished = exc
        else:
            raise Closed("Unknown owner action")
        if name in {"approve", "approve-work", "reverify", "reconcile", "reconcile-effect", "retry-effect"}:
            for key in ("reason", "diagnostic", "technical_recovery"):  # The owner asks for a new look now.
                state.pop(key, None)
        state.setdefault("human_actions", []).append({"action": name, "binding": binding,
            "decision_hash": document["decision_hash"], "authority": "local-owner",
            "action_id": uuid.uuid4().hex, "at": datetime.now(timezone.utc).isoformat(),
            "reason": reason, "before": {key: before[key] for key in ("status", "phase", "head")},
            "after": {key: status_document(state)[key] for key in ("status", "phase", "head")}})
        store.save()
        if unfinished:
            raise unfinished
        return status_document(state)


def upgrade(root, *, suspend=False):
    with locked(root):
        store = Store(root)
        state, task = store.state, store.state.get("task")
        validate_authority(state)
        if state.get("pending") or state.get("owner_intent"):
            raise Closed("Upgrade cannot cross a pending effect or owner intent")
        view = {"paused": state["paused"], "active": task["id"] if task else None,
                "tasks": {task["id"]: task} if task else {}, "active_goal": state["goal"]["id"],
                "goals": {state["goal"]["id"]: {"status": "active", "hash": fingerprint(state["goal"])}}}
        boundary = upgrade_boundary(view, suspend=suspend)
        if boundary["suspend"]:
            result = retirement(task, task["attempt"], state["archive"], "runtime-upgrade")
            state.setdefault("carried_risks", {})[task["id"]] = task["risk"]
            state["archive"].append(result["previous"])
            state["attempts"][task["id"]] = result["next_attempt"]
            state.update(task=None, discovery=None, phase="reconcile", status="RUNNING")
        if not task:
            remember_discovery(state)
        state["runtime_hash"] = runtime_fingerprint()
        state["effect_epoch"] += 1
        state["discovery"] = None
        store.save()
        return {"upgraded": True, "paused": True, "runtime_hash": state["runtime_hash"]}
