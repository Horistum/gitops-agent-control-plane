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
from .project_forecast import policy_hold, print_remaining_forecast
from .project_repair_report import allowances
from .reasoning import provider_request
from .recovery import TERMINAL, pending_model_frame
from .store import Store, runtime_fingerprint, validate_authority
from .token_budget import INCREASE_ACTION, TokenBudget
from .usage import usage_report


@dataclass(frozen=True)
class _Review:
    store: Store
    budget: dict
    decision: str | None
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


def _checked_budget(store, *, pending_view=False):
    """Verify both the journal and receipt projection before quoting an allowance."""
    ledger = TokenBudget.for_run(store.root, store.state)
    if ledger is None:
        return None, None
    ledger.check_run(store.state)
    budget = usage_report(store)["token_budget"]
    # A durable receipt can precede ledger settlement. The same projection
    # as agentctl usage is safe for observation, never for a grant or retry.
    if not pending_view and budget != ledger.report():
        raise Closed("Reconcile pending reservations before changing the token limit.")
    return ledger, budget


def _replacement_cost(state, ledger):
    pending = state.get("pending")
    if (not pending or pending["kind"] != "model" or pending.get("dispatch_state") != "dispatched"
            or not ledger.pending(pending["id"])):
        raise Closed("Resolve the pending effect before changing the token limit.")
    pending_model_frame(state, pending["id"])
    payload = pending["request"]["payload"]
    return ledger.estimate(provider_request({**payload, "effect_id": pending["id"]}))


def _replacement_reserve(ledger, state, estimate, *, strict):
    if not is_project(state):
        return 0
    phase = state["pending"]["request"]["payload"]["phase"]
    if phase == "chief_plan" and (state.get("task") or {}).get("consultation"):
        from .project_consult import replacement_reserve
        return replacement_reserve(ledger, state, estimate, strict=strict)
    return reserve_tokens(ledger, state, phase)


def replacement_budget(store):
    """Read-only retry preview. The unknown reservation stays in the charge."""
    ledger, budget = _checked_budget(store)
    if ledger is None:
        return None, None, 0
    cost = _replacement_cost(store.state, ledger)
    return cost, budget, _replacement_reserve(ledger, store.state, cost, strict=True)


def _snapshot(root, *, read_only=False):
    """Only callers holding the writer lock may request an actionable review."""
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
    pending = state.get("pending")
    replacement = (state["status"] == "BLOCKED_POLICY"
                   and (state.get("diagnostic") or {}).get("code") == "MODEL_OUTCOME_UNKNOWN")
    pending_view = bool(read_only and pending and not replacement)
    ledger, budget = _checked_budget(store, pending_view=pending_view and pending["kind"] == "model")
    if not is_project(state) or ledger is None:
        raise Closed("This run has no local token admission limit.")
    # Allow inspection of a role hold while keeping _increase fail-closed.
    estimate = None if _role_hold(state) else _blocked_estimate(state)
    reserve = 0
    if pending and not pending_view:
        if not replacement:
            raise Closed("Resolve the pending effect before changing the token limit.")
        estimate = _replacement_cost(state, ledger)
        reserve = _replacement_reserve(ledger, state, estimate, strict=False)
    decision = None if read_only else decision_document(state)["decision_hash"]
    return _Review(store, budget, decision, estimate, reserve)


def _observe(root):
    """Read without competing with a tick. Retry once across an atomic state change."""
    path = root / "state.json"
    before = path.lstat()
    try:
        return _snapshot(root, read_only=True)
    except Closed:
        if path.lstat() == before:
            raise
    return _snapshot(root, read_only=True)


def _position(state):
    return {"status": state["status"], "phase": state["phase"], "head": (state.get("task") or {}).get("head")}


def _check_total(review, total):
    state, estimate = review.store.state, review.estimate
    limit, charged = review.budget["limit"], review.budget["charged"]
    if state["model_calls"] >= state["policy"]["limits"]["model_calls"]:
        raise Closed("The model call limit has already been reached. Raising tokens cannot change it.")
    if _role_hold(state):
        raise Closed("Increasing the run total cannot change a role limit.")
    if type(total) is not int or not max(limit, charged) < total <= 10**12:
        raise Closed("Choose a new total above the current limit and charge, up to 1000000000000.")
    if not state.get("pending") and estimate is not None and total < charged + estimate:
        raise Closed(f"The next admission needs an estimated total of at least {charged + estimate}.")


def _increase(review, total, *, before_save=None):
    """Persist the authorized increase under the caller's run lock."""
    _check_total(review, total)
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
    if before_save is not None:
        before_save(state)
    store.save()


def budget_command(root, total=None):
    """Review or raise one run cap. Never hold the writer lock during owner input."""
    if total is None:
        review = _observe(root)
    else:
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
    if state.get("task"):
        for label, amount in allowances(state["policy"], state["task"]):
            print(label, amount)
    caps = state["policy"]["limits"]["tokens"]["limits"]
    for role in sorted(caps):
        row = budget["by_role"][role]
        print("Role", role, "| charged", row["charged"], "/", row["limit"],
              "| remaining", row["remaining"], "| estimated portion", row["estimated_tokens"])
    if total is None and state.get("pending") and estimate is None:
        print("Pending effect. Forecast deferred until the step settles. Check agentctl status.")
        return 0
    if estimate is not None:
        label = "Estimated replacement" if state.get("pending") else "Estimated next admission"
        reserve = (state.get("diagnostic") or {}).get("details", {}).get("delivery_reserve", 0)
        if reserve:
            print(label, estimate, "| request", estimate - reserve, "| delivery reserve", reserve,
                  "| estimated total needed for this step", charged + estimate)
        else:
            print(label, estimate, "| estimated total needed for this step", charged + estimate)
    planning_total = print_remaining_forecast(state, budget, estimate)
    if total is None and policy_hold(state):
        # A normal-path sample or increase hint would imply a return to the
        # rejected request. The separate replan quote includes prior charges.
        return 0
    if total is None and state["policy"]["project_workflow"].get("delivery_economy") == "v1":
        from .project_history_cost import print_sample
        print_sample(state, budget["charged"])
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
    _check_total(review, total)
    from .project_supervisor import supervisor_active
    supervised = supervisor_active(root)
    if supervised:
        print("Supervisor active. Raising this limit can immediately restart eligible work.")
    print("New total", total, "| remaining after increase", total - charged)
    if total < planning_total:
        print("The proposed total is", planning_total - total, "tokens below the context forecast.")
    print("Future calls may incur charges. Existing charges, call limits and provider quotas are unchanged.")
    if state.get("pending"):
        print("The prior call may have been charged. A retry still requires separate confirmation.")
        if total < charged + estimate + review.reserve:
            print("This total may be insufficient for a replacement and the remaining work.")
    if input(f"Type 'increase {total}' to confirm or press Enter to leave unchanged > ").strip() != f"increase {total}":
        print("Budget unchanged.")
        return 0
    with locked(root):
        if not supervised and supervisor_active(root):
            raise Closed("Supervisor started during confirmation. Review agentctl status before acting.")
        current = _snapshot(root)
        if current.binding() != review.binding():
            raise Closed("Run or accounting changed. Review the budget again.")
        _increase(current, total)
    print("Token limit increased to", total, "for this run only.")
    print("Next: agentctl status")
    return 0
