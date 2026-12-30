"""Owner-authorized increases to one local run's token admission limit."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import uuid

from control_plane_core import fingerprint

from .contracts import ROLE_SCHEMAS
from .decisions import decision_document
from .diagnostics import runtime_mismatch
from .io import Closed, locked
from .project import Project
from .project_context import is_project, reserve_tokens
from .reasoning import provider_request
from .recovery import TERMINAL, pending_model_frame
from .store import Store, runtime_fingerprint, validate_authority
from .token_budget import INCREASE_ACTION, TokenBudget
from .usage import usage_report


@dataclass(frozen=True)
class _Review:
    store: Store
    budget: dict
    decision: str
    estimate: int | None
    reserve: int

    def binding(self):
        # A decision hash alone need not change on every state revision or settlement.
        return fingerprint([self.store.state["revision"], self.decision, self.budget,
                            self.estimate, self.reserve])


def _role_hold(state):
    diagnostic = state.get("diagnostic") or {}
    details = diagnostic.get("details", {})
    if diagnostic.get("code") == "TOKEN_BUDGET_EXHAUSTED" and details.get("scope") == "role":
        role = details.get("role")
        if not isinstance(role, str) or role not in state["policy"]["limits"]["tokens"]["limits"]:
            raise Closed("Cannot establish the blocked role limit.")
        return role
    return None


def _blocked_estimate(state):
    """Only a run-level admission failure may be lifted by an increase."""
    diagnostic = state.get("diagnostic") or {}
    if diagnostic.get("code") != "TOKEN_BUDGET_EXHAUSTED":
        return None
    details = diagnostic["details"]
    task = state.get("task")
    phase = task.get("resume_phase") if task else "reconcile"
    role = phase if task else "discovery"
    if details.get("scope") != "run":
        raise Closed("Increasing the run total cannot change a role limit.")
    if (state["status"] != "BLOCKED_POLICY" or state.get("pending")
            or diagnostic.get("operation") != "tick" or diagnostic.get("run_id") != state["run_id"]
            or diagnostic.get("phase") != phase or details.get("role") != role or role not in ROLE_SCHEMAS
            or type(details.get("estimated")) is not int or details["estimated"] <= 0
            or (task and (task["phase"] != "await_human" or task.get("approvable")
                          or task.get("hold_kind") != "BLOCKED_POLICY" or phase == "discovery"))
            or (not task and not state.get("discovery"))):
        raise Closed("Cannot establish a resumable token admission hold.")
    return details["estimated"]


def _snapshot(root):
    """Check current project identity, run authority and accounting under the writer lock."""
    store = Store(root)
    state = store.state
    validate_authority(state)
    if Project(state["policy"]["product"]).root() != root:
        raise Closed("Budget changes require the current local project run.")
    current = runtime_fingerprint()
    if state["runtime_hash"] != current:
        raise runtime_mismatch(state, current)
    if state["status"] in TERMINAL or state.get("owner_intent"):
        raise Closed("Budget changes require an active run without a pending owner action.")
    ledger = TokenBudget.for_run(root, state)
    if not is_project(state) or ledger is None:
        raise Closed("This run has no local token admission limit.")
    ledger.check_run(state)
    budget = ledger.report()
    usage = usage_report(store)
    if budget != usage["token_budget"]:
        raise Closed("Reconcile pending reservations before changing the token limit.")
    pending = state.get("pending")
    # Allow inspection of a role hold while keeping _increase fail-closed.
    estimate = None if _role_hold(state) else _blocked_estimate(state)
    reserve = 0
    if pending:
        if (state["status"] != "BLOCKED_POLICY" or pending["kind"] != "model"
                or (state.get("diagnostic") or {}).get("code") != "MODEL_OUTCOME_UNKNOWN"
                or pending.get("dispatch_state") != "dispatched" or not ledger.pending(pending["id"])):
            raise Closed("Resolve the pending effect before changing the token limit.")
        pending_model_frame(state, pending["id"])
        payload = pending["request"]["payload"]
        estimate = ledger.estimate(provider_request({**payload, "effect_id": pending["id"]}))
        reserve = reserve_tokens(ledger, state, payload["phase"])
    return _Review(store, budget, decision_document(state)["decision_hash"], estimate, reserve)


def _position(state):
    return {"status": state["status"], "phase": state["phase"], "head": (state.get("task") or {}).get("head")}


def _increase(review, total):
    store, budget = review.store, review.budget
    state = store.state
    before = _position(state)
    if _blocked_estimate(state) is not None:
        task = state.get("task")
        if task:
            task["phase"] = task.pop("resume_phase")
            for field in ("hold_kind", "approvable", "retryable"):
                task.pop(field, None)
        state.update(status="RUNNING", phase=task["phase"] if task else "reconcile")
        state.pop("reason", None)
        state.pop("diagnostic")
    grant = {"run_id": state["run_id"], "policy_hash": state["policy_hash"], "revision": state["revision"],
             "previous": budget["limit"], "total": total, "charged": budget["charged"]}
    action = {"action": INCREASE_ACTION, "authority": "local-owner", "action_id": uuid.uuid4().hex,
              "at": datetime.now(timezone.utc).isoformat(), "decision_hash": review.decision,
              "reason": "Increase the token limit for this run", "before": before, "after": _position(state),
              "token_budget": grant}
    action["binding"] = fingerprint(action)
    state.setdefault("human_actions", []).append(action)
    store.save()


def budget_command(root, total=None):
    """Review or raise one run cap. Never hold the writer lock during owner input."""
    with locked(root):
        review = _snapshot(root)
    state, budget, estimate = review.store.state, review.budget, review.estimate
    limit, charged = budget["limit"], budget["charged"]
    print("Run", state["run_id"], "|", state["status"], "|", state["phase"])
    print("Token admission", charged, "/", limit, "| remaining", budget["remaining"],
          "| estimated portion", budget["estimated_tokens"])
    maximum = state["policy"]["limits"]["model_calls"]
    print("Model calls", state["model_calls"], "/", maximum,
          "| unknown outcomes", budget["unknown"])
    caps = state["policy"]["limits"]["tokens"]["limits"]
    for role in sorted(caps):
        row = budget["by_role"][role]
        print("Role", role, "| charged", row["charged"], "/", row["limit"],
              "| remaining", row["remaining"], "| estimated portion", row["estimated_tokens"])
    if estimate is not None:
        label = "Estimated replacement" if state.get("pending") else "Estimated next admission"
        print(label, estimate, "| estimated total needed", charged + estimate)
        if review.reserve:
            print("Estimated total including later role minimums", charged + estimate + review.reserve,
                  "| more context or repairs can cost more")
    role = _role_hold(state)
    if state.get("pending"):
        phase = state["pending"]["request"]["payload"]["phase"]
        if phase in caps and estimate > budget["by_role"][phase]["remaining"]:
            role = phase
    if role:
        message = (f"The next {role} request exceeds its role limit. Increasing the run total cannot change it. "
                   "Inspect agentctl diff before cancelling. Use agentctl init --replace with all settings "
                   f"and a larger --role-tokens {role}=N for a new run.")
        if total is not None:
            raise Closed(message)
        print(message)
        return 0
    if state["model_calls"] >= maximum:
        message = "The model call limit has already been reached. Raising tokens cannot change it."
        if total is not None:
            raise Closed(message)
        print(message)
        return 0
    if total is None:
        print("To raise only this run's limit, use agentctl budget --tokens NEW_TOTAL.")
        return 0
    if type(total) is not int or not max(limit, charged) < total <= 10**12:
        raise Closed("Choose a new total above the current limit and charge, up to 1000000000000.")
    if not state.get("pending") and estimate is not None and total < charged + estimate:
        raise Closed(f"The next admission needs an estimated total of at least {charged + estimate}.")
    print("New total", total, "| remaining after increase", total - charged)
    print("Future calls may incur charges. Existing charges, call limits and provider quotas are unchanged.")
    if state.get("pending"):
        print("The prior call may have been charged. A retry still requires separate confirmation.")
        if total < charged + estimate + review.reserve:
            print("This total may be insufficient for a replacement and the remaining work.")
    if input(f"Type 'increase {total}' to confirm or press Enter to leave unchanged > ").strip() != f"increase {total}":
        print("Budget unchanged.")
        return 0
    with locked(root):
        current = _snapshot(root)
        if current.binding() != review.binding():
            raise Closed("Run or accounting changed. Review the budget again.")
        _increase(current, total)
    print("Token limit increased to", total, "for this run only. No calls sent.")
    print("Next: agentctl status")
    return 0
