"""Review local work in the terminal. The controller remains the only writer."""
from __future__ import annotations

from pathlib import Path
import time

from .codex_limits import read_limits, recheck_delay, restricted
from .cooldown import COOLDOWN_FILE, Cooldown
from .decisions import decision_document
from .diagnostics import safe_text
from .explain import action_guidance, evidence_summary
from .formatting import table
from .git import sha
from .io import Busy, Closed, Unavailable
from .planning import replan_minimum
from .project_status import limit_rows
from .recovery import TERMINAL, pending_model_frame
from .service import RunService
from .store import Store, validate_authority


def _text(value):
    """Keep model output on one line, including C1 and bidi controls."""
    return _escape(safe_text(value, limit=5000))


def _escape(text):
    # Keep a literal escape sequence visually distinct from a control byte.
    return "".join(char if char.isprintable() and char != "\\" else ascii(char)[1:-1] for char in text)


def _snapshot(service):
    store = Store(service.root)
    validate_authority(store.state)
    if store.state["policy"]["publication"]["kind"] != "local":
        raise Closed("This workflow is for local Git runs only.")
    return store, decision_document(store.state)


def _review(store, decision, *, full=True):
    state = store.state
    item = decision["item"] or {}
    print("Local Git |", _text(decision["status"]), "| phase", _text(decision["phase"]),
          "| run", _text(decision["run_id"]))
    print("Checkout", _text(state["policy"]["product"]), "| branch", _text(state["policy"]["base_branch"]))
    print("Goal", _text(state["goal"]["objective"]))
    print("Model calls reserved", state["model_calls"], "of", state["policy"]["limits"]["model_calls"])
    if item:
        print(_text(item["id"]), "| attempt", _text(decision["attempt"]), "| risk", _text(decision["risk"]))
        if item["description"] != state["goal"]["objective"]:
            print("  ", _text(item["description"]))
        for criterion in item["acceptance"]:
            print("  ", _text(criterion["id"]), _text(criterion["text"]))
    if decision["reason"]:
        print("Reason", _text(decision["reason"]))
    if decision["pending_effect"]:
        print("Pending effect", _text(decision["pending_effect"]))
    if decision["approval_purpose"] == "work-plan":
        print("\nWork plan | approval permits work only. Merge requires a separate decision.")
        plan = decision["work_plan"]
        for key in ("working_files", "critical_paths", "steps", "scenarios"):
            for entry in plan[key]:
                print("  ", key, _text(entry))
    planned = (state.get("task") or {}).get("edit_regions")
    if planned:
        print("Planned source regions at", sha(planned["head"]), "| first line,count")
        for row in planned["spans"]:
            print("  ", _escape(row["path"]), f'{row["start"] + 1},{row["end"] - row["start"]}')
    for row in decision["feedback"]:
        if row.get("phase") == "owner" and row.get("kind") == "revision":
            print("Requested correction for", _text(row["head"]), "|", _text(row["detail"]))
    task = state.get("task") or {}
    for attempt in [*state.get("archive", []), task]:
        if full:
            from .project_repair_report import details
            for entry in details(attempt):
                print("Repair | attempt", _text(attempt["attempt"]), "|", _text(entry))
        for row in attempt.get("consultations", []):
            print("Chief decision | attempt", _text(attempt["attempt"]), "|", _text(row["kind"]),
                  "|", _text(row["role"]), "->", _text(row["target"] or "owner"), "|", _text(row["head"]))
            if full:
                print("  Blocker (untrusted)", _text(row["reason"]))
                print("  Guidance (untrusted)", _text(row["summary"]))
        for row in attempt.get("consultation_skips", []):
            print("Optional consultation skipped |", _text(row["role"]), "|", _text(row["code"]),
                  "|", _text(row["head"]))
    if decision.get("archived"):
        from .observations import latest_completed
        task = latest_completed(state) or {}
    if decision["reviews"]:
        print("\nModel reviews and findings | untrusted text")
        for role, review in decision["reviews"].items():
            verdict = _text(review["verdict"])
            if full:
                verdict += " " + _text(review["summary"])
            print("  ", _text(role), verdict)
            for finding in review.get("findings", []):
                print("    ", _text(finding["severity"]), _text(finding["kind"]), _text(finding["description"]))
    for finding in decision["approval_findings"]:
        print("Prior severe finding | attempt", _text(finding["attempt"]), _text(finding["phase"]),
              _text(finding["head"]), _text(finding["severities"]), _text(finding["kinds"]))
    proofs = (task.get("frozen_tests") or {}).get("repair_proofs") or []
    if task.get("repair_proof") and task["repair_proof"] not in proofs:
        proofs = [*proofs, task["repair_proof"]]
    for proof in proofs:
        print("Reproduced before repair", _text(proof["unfixed_head"]), "| failures", len(proof["failed"]))
        if full:
            for name in proof["failed"]:
                print("  ", _text(name))
    if "guard_checks" in task:
        print("Guard checks | isolated alternatives", len(task["guard_checks"]))
        from .project_evidence import report
        for row in report(task):
            site = ["call line", _text(row["call_line"])] if "call_line" in row else []
            if "last_or_line" in row:
                site = ["last OR operand line", _text(row["last_or_line"])]
            if "visibility_line" in row:
                site.extend(["possible earlier check", _text(row["visibility_line"])])
            origin = ["prior location"] if row.get("prior_location") else []
            print("  ", _text(row["id"]), *origin, _text(row["path"]), "line", _text(row["line"]), *site, _text(row["status"]))
            if full:
                for example in row.get("counterexamples", []):
                    print("    Confirmed test gap", _text(example))
                for name in row["example_failures"]:
                    print("    Assertion", _text(name))
        for role, result in task.get("role_results", {}).items():
            for row in result.get("guard_assessments", []):
                print("  Untrusted assessment", _text(role), _text(row["id"]), _text(row["status"]),
                      _text(row["test_id"]), _text(row["reason"]))
    if decision["evidence"]:
        print("\nController evidence")
        for name, proof in decision["evidence"].items():
            print("  ", _text(name), _text(evidence_summary(name, proof)))
        checks = decision["evidence"].get("acceptance", {}).get("rows", [])
        if checks:
            changed = sum(row["mode"] == "new_behavior" for row in checks)
            print("  Test bindings | new behavior", changed, "| preserved behavior", len(checks) - changed)
            tests = task.get("frozen_tests") or {}
            if full:
                for link in tests.get("case_bindings", []):
                    print("  Repair case", _text(link["case_hash"][:12]), _text(link["criterion_id"]),
                          _text(link["test_id"]))
            for row in tests.get("checks", []):
                print("  Independent check", _text(row["criterion_id"]), _text(row["variant"]),
                      _text(row["mode"]), _text(row["test_id"]))


def _patch(service, decision, *, required, full=True):
    if decision["base"]:
        print("\nBase     ", sha(decision["base"]))
    if not decision["head"] or decision["base"] == decision["head"]:
        if required:
            raise Closed("No candidate changes to approve.")
        print("No candidate changes yet.")
        return
    print("Candidate", sha(decision["head"]))
    if decision["merge_sha"]:
        print("Merge    ", sha(decision["merge_sha"]))
    try:
        # Compact approval still checks the exact same bound patch. Never
        # infer the set of paths from untrusted lines in a textual diff.
        result = service.diff(decision["decision_hash"], include_paths=not full)
        patch = result["diff"]
    except UnicodeDecodeError:
        raise Closed("The complete diff cannot be displayed as UTF-8.") from None
    if not patch or "\x00" in patch:
        raise Closed("Cannot review an empty or binary diff.")
    if not full:
        paths = result["paths"]
        if not paths:
            raise Closed("No changed paths for this candidate.")
        print("Changed files", len(paths))
        for path in paths:
            print("  ", _escape(path))
        # Keep source content private in the compact view. Never parse textual
        # diff headers to decide the path set or any permission.
        removed = sum(1 for line in patch.split("\n") if line.startswith("-") and not line.startswith("--- "))
        if removed:
            print("Review removed lines for unintended behavior changes (about", removed, "lines).")
        print("Review the full patch with agentctl diff. Approval also supports --full.")
        return
    # Preserve the complete patch (including long lines) outside diagnostic
    # masking. Prefix every line so file contents cannot mimic owner prompts.
    print("Private diff | untrusted file contents, backslashes and control characters escaped")
    for line in patch.removesuffix("\n").split("\n"):
        print("|", _escape(line))
    print("End of diff")


def show_diff(root: Path) -> int:
    service = RunService(root)
    store, decision = _snapshot(service)
    _review(store, decision)
    _patch(service, decision, required=False)
    task = store.state.get("task")
    from .project_context import is_project
    if (task and is_project(store.state) and task.get("working_set")
            and task["base"] != task["head"] and not task.get("merge_sha")):
        from .git import GitRepository
        from .project_restore import show_hunks
        try:
            show_hunks(GitRepository(service.root / "product.git", store.state["policy"]["base_branch"]), task)
        except Closed as exc:
            print("Hunk selection unavailable.", _text(exc))
    return 0


def _retry(decision, choices):
    if decision["technical_continue_allowed"] or decision["paused"] and decision["status"] not in TERMINAL:
        return "continue"
    for name in ("reverify", "reconcile", "reconcile-effect", "retry-effect"):
        if choices.get(name, {}).get("enabled"):
            return name
    if "retry-effect" in choices:
        raise Closed(choices["retry-effect"]["condition"])
    raise Closed("No bound recovery is available. Run agentctl status for the current stop.")


def _choice(store, decision, command):
    actions, _, _ = action_guidance(store, decision)
    choices = {row["id"]: row for row in actions}
    if command == "approve":
        name = decision["approval_action"]
    elif command == "reject":
        if not decision["head"] or decision["head"] == decision["base"] or decision["merge_sha"]:
            raise Closed("Only an unmerged candidate can be rejected. Use agentctl cancel to retire a run.")
        name = "cancel"
    elif command == "retry":
        name = _retry(decision, choices)
    elif command in {"pause", "continue", "replan", "cancel"}:
        name = command
    else:
        raise Closed("Unknown project decision.")
    if name not in decision["actions"]:
        raise Closed(f"Cannot {command} in this state. Run agentctl status.")
    if not choices[name]["enabled"]:
        raise Closed(choices[name]["condition"])
    if name == "replan":
        remaining = store.state["policy"]["limits"]["model_calls"] - store.state["model_calls"]
        if remaining < replan_minimum(store.state):
            raise Closed(choices[name]["condition"])
    bindings = {"approve": decision["binding"], "approve-work": decision["binding"],
                "reverify": decision["reverification_binding"],
                "reconcile-effect": decision["pending_effect"], "retry-effect": decision["pending_effect"],
                "cancel": decision["pending_effect"]}
    return choices[name], bindings.get(name)


def _current_project(store):
    from .project import Project
    from .project_context import is_project

    if is_project(store.state) and Project(store.state["policy"]["product"]).root() != store.root:
        raise Closed("The current project run changed. Review agentctl status.")


def _replacement_preview(store, *, wait):
    """Keep the original charge in both estimates. No reservation or owner action."""
    from .project_budget import replacement_budget
    from .project_context import downstream_roles, is_project

    state = store.state
    pending = state["pending"]
    if pending["id"] in state.get("receipts", {}):
        raise Closed("The recorded receipt is missing. Restore it before recovery.")
    role = pending["request"]["payload"]["phase"]
    if is_project(state):
        if role == "chief_plan" and (state.get("task") or {}).get("consultation"):
            from .project_consult import recovery_routes
            costs = [1 + len(steps) for _, _, _, steps in recovery_routes(state)]
            if not costs:
                raise Closed("No permitted chief return route remains.")
            minimum = min(costs)
        else:
            minimum = 1 + len(downstream_roles(state, role))
        remaining = state["policy"]["limits"]["model_calls"] - state["model_calls"]
        if minimum > remaining:
            raise Closed(f"The replacement and remaining route require at least {minimum} calls. "
                         f"Only {remaining} remain. The original reservation stays charged.")
    estimate, budget, reserve = replacement_budget(store)
    if budget is None:
        return
    print("Estimated replacement", estimate, "tokens for", role, "| delivery reserve", reserve,
          "| remaining", budget["remaining"],
          "| unknown reservations stay charged")
    shortfall = "run limit" if estimate + reserve > budget["remaining"] else None
    if role in state["policy"]["limits"]["tokens"]["limits"]:
        remaining = budget["by_role"][role]["remaining"]
        print("Remaining role allowance", remaining)
        if estimate > remaining:
            shortfall = "fixed role limit"
    if shortfall:
        # A rebuilt request can omit optional context or use a narrower final schema.
        warning = f"The replacement or remaining route exceeds the {shortfall}. Inspect agentctl budget."
        if wait:
            raise Closed(warning + " Use agentctl retry for manual review without waiting.")
        print(warning, "Resume checks the actual request and may stop before dispatch.")


def _retry_choice(service, store, decision, wait):
    """Inspect one replacement without a writer lock. Only --wait may contact Codex."""
    state = store.state
    reasoning = state["policy"]["reasoning"]
    if ("retry-effect" not in decision["actions"] or decision["paused"]
            or reasoning["kind"] != "codex" or state.get("external_budget")
            or reasoning.get("worker") is not None):
        return _choice(store, decision, "retry")
    _current_project(store)
    pending_model_frame(state, decision["pending_effect"])
    receipt = service.root / "receipts" / (decision["pending_effect"] + ".json")
    present = receipt.is_file()
    if receipt.is_symlink() or (receipt.exists() and not present):
        raise Closed("Invalid receipt path. Inspect the original model receipt before recovery.")
    if not present:
        _replacement_preview(store, wait=wait)
        if wait:
            _wait_for_retry(service, store, decision, receipt)
    choice, binding = _choice(store, decision, "retry")
    if present != (choice["id"] == "reconcile-effect"):
        raise Closed("Receipt changed during review. Inspect agentctl status.")
    return choice, binding


def _wait_for_retry(service, store, decision, receipt):
    """Wait for cooldown and at most one account reset. Neither permits dispatch."""
    state = store.state
    reasoning = state["policy"]["reasoning"]
    cooldown = Cooldown(service.root / COOLDOWN_FILE)

    def refresh():
        current, refreshed = _snapshot(service)
        if (refreshed["decision_hash"] != decision["decision_hash"]
                or current.state["revision"] != state["revision"]):
            raise Closed("Decision changed while waiting. Review agentctl status.")
        _current_project(current)
        if receipt.exists() or receipt.is_symlink():
            raise Closed("A receipt arrived. Use agentctl retry to review reconciliation.")
        cooldown.check()

    timer = cooldown.active()
    waited = timer["retry_after"] if timer else 0
    if waited:
        if waited > 3601:
            raise Closed("Unusually long Codex cooldown. Check agentctl status before retrying.")
        print(f"Waiting {waited}s for the local cooldown. Quota unknown. Ctrl+C leaves the run unchanged.",
              flush=True)
        time.sleep(waited)
        refresh()

    if Path(reasoning["codex_home"]).resolve().is_relative_to(Path(state["policy"]["product"]).resolve()):
        raise Closed("Codex account checks require a home outside the product checkout.")
    for attempt in range(2):
        print("Checking Codex account limits. No model turn or retry.", flush=True)
        limits = read_limits(reasoning)
        refresh()
        print(table(limit_rows(limits)))
        if limits["status"] == "login_required":
            raise Closed("Check codex login status for the run's Codex home before retrying.")
        if not restricted(limits):
            if attempt and limits.get("ordinary_usage_allowed") is not True:
                raise Closed("The earlier restriction could not be cleared. Check agentctl limits later.")
            if limits["status"] != "available" or limits["ordinary_usage_allowed"] is None:
                print("Account availability unknown. Check /status in Codex CLI before confirming.")
            return
        delay = recheck_delay(limits, time.time())
        if attempt or not delay or waited + delay > 3601:
            raise Closed("Codex reports an account restriction. Check agentctl limits later. No action taken.")
        print(f"Waiting {delay}s for one more account check. Ctrl+C leaves the run unchanged.", flush=True)
        time.sleep(delay)
        refresh()


def decide(root: Path, command: str, *, full=False, wait=False) -> int:
    """Confirm one exact owner action without holding the writer lock during input."""
    from .project_supervisor import supervisor_active

    service = RunService(root)
    store, decision = _snapshot(service)
    if command in {"pause", "continue"}:
        _current_project(store)
        if command == "pause" and decision["paused"]:
            print("Already paused. Check agentctl status.")
            return 0
        if command == "continue" and (decision.get("technical_recovery") or {}).get("exhausted"):
            raise Closed("Technical retries exhausted. Use agentctl retry to review the exact recovery.")
    if command == "retry":
        choice, binding = _retry_choice(service, store, decision, wait)
    else:
        choice, binding = _choice(store, decision, command)
    name = choice["id"]
    if name in {"reverify", "reconcile"}:
        from .project_driver import foreground_driver
        foreground_driver(store.state)
    if name == "pause":
        try:
            service.act("pause", decision["decision_hash"])
        except Busy:
            if not supervisor_active(service.root):
                raise Closed("Another step is active. Pause was not recorded. Retry agentctl pause.") from None
            from .project_pause import queue_pause
            queue_pause(store)
            print("Pause requested. The supervisor checks between steps. Verify with agentctl status.")
        else:
            print("Recorded pause | run", _text(decision["run_id"]))
            print("Next: agentctl status")
        return 0
    full = full or command not in {"approve", "retry", "continue"} or name == "approve-work"
    _review(store, decision, full=full)
    try:
        _patch(service, decision, required=name == "approve", full=full)
    except (Closed, Unavailable) as exc:
        # A failed diff must block authorization, without trapping the owner
        # in a run they can no longer recover or retire.
        if name in {"approve", "approve-work"}:
            raise
        print("Diff unavailable.", _text(exc))
    print("\n" + choice["description"], choice["condition"])
    if command == "reject":
        print("Rejecting cancels this run. Use agentctl replan for another attempt.")
    if name == "approve":
        print("Approval allows a merge into the run repository only. Your checkout stays unchanged.")
    supervised = supervisor_active(service.root)
    if supervised and name != "cancel":
        print("Supervisor active. Eligible work may advance automatically and incur additional charges.")
    token = "reject" if command == "reject" else name
    try:
        answer = input(f"Type '{token}' to confirm or press Enter to leave unchanged > ")
    except (KeyboardInterrupt, EOFError):
        answer = ""
    if answer.strip() != token:
        print("No action taken.")
        return 0
    if name in {"approve", "approve-work"}:
        # The local ref is a separate observation outside the decision hash.
        # The actual merge independently checks the base and updates it by CAS.
        if service.status()["product"]["base_ref_sha"] != decision["base"]:
            raise Closed("The run's base branch changed. Approval refused.")
    if name in {"retry-effect", "continue"}:
        _current_project(store)
    if name != "cancel" and not supervised and supervisor_active(service.root):
        raise Closed("Supervisor started during confirmation. Review agentctl status before acting.")
    result = service.act(name, decision["decision_hash"], binding=binding)
    print("Recorded", token, "|", _text(result["status"]), "| phase", _text(result["phase"]))
    if result["status"] not in TERMINAL:
        ready = not result["paused"] and result["status"] in {"RUNNING", "WAITING_EXTERNAL"}
        single = name in {"retry-effect", "reverify", "reconcile"}
        resume = "agentctl resume --one" if single else "agentctl resume"
        print("Next:", resume if ready and not supervisor_active(service.root) else "agentctl status")
    return 0
