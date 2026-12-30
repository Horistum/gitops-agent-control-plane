"""Review local work in the terminal. The controller remains the only writer."""
from __future__ import annotations

from pathlib import Path
import time

from .cooldown import COOLDOWN_FILE, Cooldown
from .decisions import decision_document
from .diagnostics import safe_text
from .explain import action_guidance, evidence_summary
from .git import sha
from .io import Closed, Unavailable
from .planning import replan_minimum
from .recovery import TERMINAL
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
    if decision["evidence"]:
        print("\nController evidence")
        for name, proof in decision["evidence"].items():
            print("  ", _text(name), _text(evidence_summary(name, proof)))
        checks = decision["evidence"].get("acceptance", {}).get("rows", [])
        if checks:
            changed = sum(row["mode"] == "new_behavior" for row in checks)
            print("  Test bindings | new behavior", changed, "| preserved behavior", len(checks) - changed)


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
    elif command in {"replan", "cancel"}:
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


def _wait_for_retry(service, store, decision):
    """Wait for one eligible pending effect. Never hold the run lock or auto-confirm."""
    state = store.state
    if ("retry-effect" not in decision["actions"] or decision["paused"]
            or state["policy"]["reasoning"]["kind"] != "codex" or state.get("external_budget")
            or state["policy"]["reasoning"].get("worker") is not None):
        return store, decision
    receipt = service.root / "receipts" / (decision["pending_effect"] + ".json")
    if receipt.exists():
        return store, decision
    timer = Cooldown(service.root / COOLDOWN_FILE).active()
    if not timer:
        return store, decision
    seconds = timer["retry_after"]
    if seconds > 3601:
        raise Closed("Unusually long Codex cooldown. Check agentctl status before retrying.")
    print(f"Waiting {seconds}s for the local cooldown. Quota unknown. Ctrl+C leaves the run unchanged.",
          flush=True)
    time.sleep(seconds)
    current, refreshed = _snapshot(service)
    if refreshed["decision_hash"] != decision["decision_hash"]:
        raise Closed("Decision changed while waiting. Review agentctl status.")
    return current, refreshed


def decide(root: Path, command: str, *, full=False, wait=False) -> int:
    """Confirm one exact owner action without holding the writer lock during input."""
    service = RunService(root)
    store, decision = _snapshot(service)
    if command == "retry" and wait:
        store, decision = _wait_for_retry(service, store, decision)
    choice, binding = _choice(store, decision, command)
    name = choice["id"]
    full = full or command not in {"approve", "retry"} or name == "approve-work"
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
    result = service.act(name, decision["decision_hash"], binding=binding)
    print("Recorded", token, "|", _text(result["status"]), "| phase", _text(result["phase"]))
    if result["status"] not in TERMINAL:
        ready = not result["paused"] and result["status"] in {"RUNNING", "WAITING_EXTERNAL"}
        print("Next: agentctl resume" if ready else "Next: agentctl status")
    return 0
