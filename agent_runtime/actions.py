"""Owner commands with exact bindings and quiescent upgrade/retirement gates."""
from __future__ import annotations

from datetime import datetime, timezone
import uuid

from control_plane_core import CoreError, fingerprint, retirement, upgrade_boundary
from .controller import Controller
from .authorization import risk_exceeded
from .decisions import TERMINAL, approval_binding, decision_document, work_binding
from .diagnostics import record, safe_text
from .discovery import remember_discovery
from .git import sha
from .github import outage
from .io import Closed, Unavailable, locked
from .lifecycle import require_own_merge
from .recovery import reset_technical_recovery, technical_failure
from .store import Store, runtime_fingerprint, validate_authority
from .observations import status_document
from .workflow import require_evidence


def close_unmerged(engine):
    """Look at what this attempt may have published, close it and report what GitHub shows.

    An unwelcome answer is a result as well: the owner decides about it. Only a question
    without an answer raises.
    """
    task = engine.task
    if task.get("merge_sha"):
        return {"merged": task["merge_sha"], "unsettled": task.get("unsettled")}
    if not engine.github:
        merged = engine.repo.merged_locally(task["base"], task["head"])
        return {"merged": merged} if merged else {}
    published, branch = task.get("pr") or {}, task.get("branch")
    if not published and not branch:
        return {}  # Nothing of this attempt has left the machine.

    def outcome(pull):
        """None while the pull request is open and shows a commit of this attempt."""
        shown = (pull.get("head") or {}).get("sha")
        merged = sha(pull["merge_commit_sha"]) if pull.get("merged_at") else None
        if pull.get("state") == "closed" and not merged:
            return {"closed": pull["number"]}
        earlier = published and not merged and engine.repo.contains(published["head"], shown)
        try:
            engine.github.identity(pull, shown if earlier else task["head"])
        except Closed as exc:
            return {"merged": merged, "open": None if merged else pull["number"],
                    "unsettled": f"{exc}; it was {'merged as ' + merged if merged else 'left open'}"}
        return {"merged": merged} if merged else None

    def close(_):
        pull = engine.github.pull(published["number"]) if published else engine.github.find(branch)
        if pull is None:
            # GitHub can list a new pull request late. The next attempt must not start beside it.
            now = int(engine.clock())
            if engine.state["owner_intent"] == "replan" and now < engine.state["pending"].setdefault("look_until", now + 90):
                raise Unavailable(f"No pull request is visible for branch {branch} yet", code="EXTERNAL_PENDING")
            return {"unpublished": f"No pull request was found for branch {branch}"}
        result = outcome(pull)
        task["closed"] = (result or {}).get("closed")  # Left behind like this, if the base branch does not answer.
        if task["closed"] and engine.repo.contains(engine.base_tip(), pull["head"]["sha"]):
            # Whoever closed it has merged the branch with Git, and GitHub does not show that.
            result = {"unsettled": f"Pull request {pull['number']} is closed, but the base branch contains its commit"}
        if not result:
            # A concurrent merge must not be called cancellation. What the pull request shows afterwards decides.
            answer = engine.github.close(pull["number"])
            result = outcome(engine.github.pull(pull["number"]))
            if not result:
                raise Unavailable(f"Pull request {pull['number']} is still open ({answer})", code="CLOSE_NOT_CONFIRMED")
        return result

    return engine.store.effect("close-pr", {"branch": branch, "number": published.get("number"),
                                            "head": task["head"]}, close)


def settle(engine, final):
    """Find out what became of the attempt. Without an answer this is an outage, not a verdict."""
    task = engine.task
    try:
        result = close_unmerged(engine)
        if not result.get("merged"):
            return result
        task.update(merge_sha=result["merged"], unsettled=result.get("unsettled"))
        if final or result.get("unsettled"):
            return result  # Nobody is going to verify this merge, so the Git remote is not asked for it.
        if engine.github:
            engine.repo.fetch_merge(task["merge_sha"])
    except Unavailable:
        raise
    except Exception as exc:
        # A refused question, or an answer in a shape that nobody expected. Neither may keep the owner here.
        raise outage(exc) from exc
    try:
        require_own_merge(engine, task["merge_sha"])
        require_evidence(engine, "integration")
    except Closed as exc:
        if exc.code == "PROCESS_FAILED":
            raise outage(exc) from exc
        return {**result, "unsettled": str(exc)}
    except CoreError as exc:
        return {**result, "unsettled": f"Merge {task['merge_sha']} took place before this run had all evidence for it ({exc})"}
    return result


def left_behind(task):
    """What stays as it is when the owner does not wait for an answer."""
    if task["phase"] == "done":
        return f"Merge {task['merge_sha']} was verified"
    if task.get("merge_sha"):
        return f"Merge {task['merge_sha']} was not verified"
    if task.get("closed"):
        return f"Pull request {task['closed']} is closed, but the base branch may contain its commit"
    if task.get("pr"):
        return f"Pull request {task['pr']['number']} may still be open or already merged"
    if task.get("branch"):
        return f"Branch {task['branch']} may have an open pull request"
    return "The run repository could not be read"


def retire(engine, name, note=None, *, settled=False):
    """Archive the attempt and leave it. The note says what stays as it is outside this run."""
    state, task = engine.state, engine.task
    if state.get("pending"):
        engine.store.release("owner " + name)
    if task:
        result = retirement(task, task["attempt"], state["archive"], name, status="cancelled")
        state["archive"].append({**result["previous"], **({"unsettled": note} if note and not settled else {})})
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
    for key in ("reason", "diagnostic", "owner_intent", "stop_after_merge", "technical_recovery", "completion_recovery"):
        state.pop(key, None)
    if note and name == "cancel":
        state["reason"] = safe_text(f"Owner stopped the run. {note}.")
    state["effect_epoch"] += 1


def retire_attempt(engine, *, final=False):
    """Carry out the saved owner intent. The result is None or the refusal.

    A final cancel ends the run also without an answer.
    """
    state, task = engine.state, engine.task
    name, note, settled = state["owner_intent"], None, False
    if task:
        try:
            result = settle(engine, final)
        except Unavailable as exc:
            if not final:
                raise
            result = {"unsettled": f"{left_behind(task)}: {exc}"}
        merged, unsettled = result.get("merged"), result.get("unsettled")
        if unsettled and name == "replan":
            # A new attempt must not start next to a pull request that is not ours to close,
            # and this one can no longer publish or merge it either.
            state.pop("owner_intent")
            state["effect_epoch"] += 1  # The next look asks the pull request again.
            refusal = Closed(unsettled + (". Close it by hand, then repeat replan" if result.get("open") else ""),
                             code="PULL_REQUEST_CHANGED")
            engine.hold(str(refusal), kind="BLOCKED_POLICY", exc=refusal)
            return refusal
        if merged and not unsettled and not final:
            if task["phase"] != "done":
                # The run goes on after a replan, so its merge step still asks for a required approval.
                task["phase"] = "merge" if name == "replan" and engine.github else "postmerge"
            state.update(status="RUNNING", phase=task["phase"], stop_after_merge=name == "cancel",
                         reason=f"Merge {merged} already took place. " + (
                             "The run ends after its verification." if name == "cancel" else "The attempt goes on with it."))
            for key in ("diagnostic", "owner_intent"):
                state.pop(key, None)
            return None
        note = unsettled or (left_behind(task) if merged else result.get("unpublished"))
        settled = not unsettled and task["phase"] == "done"
    retire(engine, name, note, settled=settled)
    return None


def action(root, name, binding=None, *, decision_hash=None, reason="", busy=None):
    root = root.resolve()
    with locked(root, busy=busy):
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
            if engine.store.recorded(binding):
                raise Closed("A recorded model result must be reconciled, not repeated")
            engine.store.release("owner retry-effect")
            state["status"] = "RUNNING"
            if task and task["phase"] == "await_human":
                task["phase"] = task["resume_phase"]
        elif name in {"replan", "cancel"}:
            intent = state.get("owner_intent")
            if name == "cancel" and state["status"] == "CANCELLED":
                return before  # A step may have finished an unanswered cancel before its owner repeats it.
            if state["status"] in TERMINAL:
                raise Closed("This run has already ended")
            if name == "replan":
                if (task or {}).get("merge_sha") or state.get("projection", {}).get("satisfied"):
                    raise Closed("Merged work cannot be replanned. Review the merged revision and its evidence.")
                if risk_exceeded(state):
                    raise Closed("Replanning cannot lower risk above the hard goal ceiling", code="RISK_CEILING")
                if intent == "cancel":
                    raise Closed("This run is being cancelled")
                if task and state.get("owner_replans", {}).get(task["id"], 0) >= 2:
                    raise Closed("Owner replan budget exhausted")
                if state["model_calls"] >= engine.policy["limits"]["model_calls"]:
                    raise Closed("Model call budget exhausted; replan cannot reset it", code="MODEL_BUDGET_EXHAUSTED")
            else:
                state["paused"] = False  # The next steps have to finish it.
            # Cancel waits for an answer about published work. Repeating it ends the run without one.
            final = name == "cancel" and (intent == "cancel" or bool(state.get("stop_after_merge")))
            state["owner_intent"] = name
            state.pop("technical_recovery", None)
            if state.get("pending") and state["pending"]["kind"] != "close-pr":
                # Nobody waits for it any more. A model call writes nothing outside this run, and
                # the pull request shows what became of an unanswered publication or merge.
                # A closing keeps its identity: its answer may be recorded while GitHub is silent now.
                engine.store.release("owner " + name)
            engine.store.save()
            try:
                unfinished = retire_attempt(engine, final=final)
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
        exhausted = (state.pop("technical_recovery", None) or {}).get("exhausted")
        if not task:
            remember_discovery(state)
            if state["status"] not in TERMINAL and (exhausted or state.get("projection", {}).get("satisfied")):
                state["status"] = "RUNNING"  # Nothing is left to decide. The new runtime looks again.
        if state["status"] == "RUNNING":
            for key in ("reason", "diagnostic"):
                state.pop(key, None)
        state["runtime_hash"] = runtime_fingerprint()
        state["effect_epoch"] += 1
        state["discovery"] = None
        store.save()
        return {"upgraded": True, "paused": True, "runtime_hash": state["runtime_hash"]}
