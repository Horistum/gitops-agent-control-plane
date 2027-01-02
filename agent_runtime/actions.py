"""Owner commands with exact bindings and quiescent upgrade/retirement gates."""
from __future__ import annotations

from datetime import datetime, timezone
import uuid

from control_plane_core import fingerprint, require_merge_identity, retirement, upgrade_boundary
from .controller import Controller
from .decisions import approval_binding, decision_document, work_binding
from .discovery import remember_discovery
from .io import Closed, locked
from .store import Store, runtime_fingerprint, validate_authority
from .observations import status_document
from .recovery import (TERMINAL, can_cancel_pending_model, pending_model_frame, require_model_budget,
                       require_replan, reset_technical_recovery)


def _abandon_model(engine, binding, *, retry):
    """Keep unknown calls charged. An exact durable result always wins over abandonment."""
    state = engine.state
    pending = state.get("pending")
    if (not pending or pending["kind"] != "model" or pending["id"] != binding
            or (retry and pending.get("dispatch_state") == "not_started")):
        raise Closed("Only an explicitly named indeterminate model call may be retired")
    holder, restored = pending_model_frame(state, binding)
    ledger = engine.store.token_budget
    if "tokens" in engine.policy["limits"]:
        ledger.check_run(state)
    path = engine.root / "receipts" / (binding + ".json")
    if not path.exists():
        engine.store.recover_model_receipt(binding, getattr(engine.reasoning, "recover_completed", None))
    if path.exists() or path.is_symlink():
        raise Closed("A recorded model result must be reconciled, not repeated or abandoned")
    if retry:
        require_model_budget(state)
        cooldown = getattr(engine.reasoning, "cooldown", None)
        if cooldown is not None:
            cooldown.check()
        holder.clear()
        holder.update(restored)
        state["effect_epoch"] += 1
        state["status"] = "RUNNING"
    elif pending["dispatch_state"] == "not_started" and ledger is not None and ledger.pending(binding):
        # A crash can land after token reservation but before dispatch.
        ledger.release(binding)
    state.setdefault("abandoned_effects", []).append(pending)
    state["pending"] = None


def close_unmerged(engine):
    task = engine.task
    if task.get("merge_sha"):
        return {"merged": task["merge_sha"]}
    if task.get("pr"):
        number = task["pr"]["number"]
        published_head = task["pr"]["head"]
        def close(_):
            pull = engine.github.pull(number)
            engine.github.identity(pull, pull.get("base", {}).get("sha"), published_head)
            if pull.get("merged_at"):
                if published_head != task["head"]:
                    raise Closed("An earlier published candidate merged during repair; diagnosis is required")
                return {"merged": pull["merge_commit_sha"]}
            if pull.get("state") == "open":
                engine.github.api(engine.github.prefix + f"/pulls/{number}", "PATCH", {"state": "closed"})
            # Confirm the write; a concurrent merge must not be called cancellation.
            observed = engine.github.pull(number)
            engine.github.identity(observed, observed.get("base", {}).get("sha"), published_head)
            if observed.get("merged_at"):
                if published_head != task["head"]:
                    raise Closed("An earlier published candidate merged during repair; diagnosis is required")
                return {"merged": observed["merge_commit_sha"]}
            if observed.get("state") != "closed":
                raise Closed("PR closure did not establish an unmerged terminal state")
            return {"closed": number}
        return engine.store.effect("close-pr", {"number": number, "head": published_head}, close)
    return {}


def retire_attempt(engine):
    """Resume the persisted owner intent, including uncertain PR closure."""
    state, task = engine.state, engine.task
    name = state["owner_intent"]
    if task:
        result = close_unmerged(engine)
        if result.get("merged"):
            task["merge_sha"] = result["merged"]
            engine.store.save()
            if engine.github:
                engine.repo.fetch_merge(task["merge_sha"])
            require_merge_identity(task["base"], task["head"], engine.repo.parents(task["merge_sha"]))
            task["phase"] = "postmerge"
            state.update(status="RUNNING", phase="postmerge", stop_after_merge=name == "cancel")
            state.pop("owner_intent")
            return
        result = retirement(task, task["attempt"], state["archive"], name, status="cancelled")
        state["archive"].append(result["previous"])
        state["attempts"][task["id"]] = result["next_attempt"]
        if task.get("frozen_tests"):
            state.setdefault("carried_tests", {})[task["id"]] = task["frozen_tests"]
        state.setdefault("carried_risks", {})[task["id"]] = task["risk"]
        if name == "replan":
            if task.get("supplement") or task.get("check_boundaries"):
                state.setdefault("carried_checks", {})[task["id"]] = {
                    k: task[k] for k in ("supplement", "check_boundaries") if k in task}
            count = state.setdefault("owner_replans", {}).get(task["id"], 0)
            state["owner_replans"][task["id"]] = count + 1
    if not task and name == "replan":
        remember_discovery(state)
    state.update(task=None, discovery=None, status="CANCELLED" if name == "cancel" else "RUNNING", phase="reconcile")
    state.pop("reason", None)
    state.pop("diagnostic", None)
    state["effect_epoch"] += 1
    state.pop("owner_intent")


def action(root, name, binding=None, *, decision_hash=None, reason="", hunks=()):
    root = root.resolve()
    if hunks and name not in {"revise", "revise-effect", "restore"}:
        raise Closed("Hunk selection only applies to candidate corrections.")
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
        before = status_document(state)
        if state["status"] in TERMINAL:
            if name == "cancel" and state["status"] == "CANCELLED":
                return before  # A repeated cancellation is a read, not another retirement.
            if name not in {"pause", "continue"}:
                raise Closed("This run has already ended")
        if ((state.get("technical_recovery") or {}).get("exhausted")
                and name not in {"continue", "pause", "cancel"}):
            raise Closed("Technical retry budget exhausted; continue the exact episode before another recovery action")
        if name == "pause":
            state["paused"] = True
        elif name == "continue":
            if state["status"] not in TERMINAL:
                reset_technical_recovery(state)
            state["paused"] = False
        elif name in {"approve", "approve-work"}:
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
            if not work:
                from .lifecycle import require_merge_evidence
                require_merge_evidence(engine)
            task["work_approval" if work else "approval"] = binding
            task["phase"] = task["resume_phase"]
            state["status"] = "RUNNING"
        elif name in {"revise", "revise-effect", "restore"}:
            if decision_hash is None:
                raise Closed("Request changes against the exact displayed decision.")
            from .project_revision import revise_candidate
            revise_candidate(engine, name, binding, reason, hunks)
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
            _abandon_model(engine, binding, retry=True)
        elif name in {"replan", "cancel"}:
            if state.get("owner_intent") not in {None, name}:
                raise Closed("Reconcile the existing owner intent first")
            local_stop = name == "cancel" and can_cancel_pending_model(state)
            if local_stop:
                if decision_hash is None:
                    raise Closed("Cancelling with a pending model call requires the exact decision hash")
                if binding is None:
                    binding = document["pending_effect"]
                _abandon_model(engine, binding, retry=False)
            if state.get("pending") and not (state.get("owner_intent") == name
                    and state["pending"]["kind"] == "close-pr"):
                raise Closed("Reconcile pending effects before retiring an attempt")
            # A previously committed intent may have to finish a PR close.
            if name == "replan" and not state.get("owner_intent"):
                require_replan(state)
            state["owner_intent"] = name
            # A local terminal stop has no external effect. Commit it with
            # the abandoned reservation and owner record in a single save.
            if not local_stop:
                engine.store.save()
            retire_attempt(engine)
        else:
            raise Closed("Unknown owner action")
        if name in {"approve", "approve-work", "reverify", "reconcile", "reconcile-effect", "retry-effect",
                    "revise", "revise-effect", "restore"}:
            state.pop("reason", None)
            state.pop("diagnostic", None)
        state.setdefault("human_actions", []).append({"action": name, "binding": binding,
            **({"hunks": list(hunks)} if hunks else {}),
            "decision_hash": document["decision_hash"], "authority": "local-owner",
            "action_id": uuid.uuid4().hex, "at": datetime.now(timezone.utc).isoformat(),
            "reason": reason, "before": {key: before[key] for key in ("status", "phase", "head")},
            "after": {key: status_document(state)[key] for key in ("status", "phase", "head")}})
        store.save()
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
            state.pop("reason", None)
            state.pop("diagnostic", None)
        if not task:
            remember_discovery(state)
        state["runtime_hash"] = runtime_fingerprint()
        state["effect_epoch"] += 1
        state["discovery"] = None
        store.save()
        return {"upgraded": True, "paused": True, "runtime_hash": state["runtime_hash"]}
