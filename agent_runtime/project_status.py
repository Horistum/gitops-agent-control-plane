"""Compact operator views from one durable revision, with no provider requests."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import shlex

from .decisions import decision_document
from .explain import action_guidance
from .formatting import table
from .io import Closed
from .observations import latest_completed
from .project_repair_report import allowances, summaries
from .project_repairs import autonomous
from .project_usage import reported
from .store import Store
from .usage import TOKEN_FIELDS, usage_report


def print_history(records, *, json_output=False):
    if json_output:
        print(json.dumps(records))
        return
    for row in records:
        print(row["run_id"], row["updated_at"], row["status"], repr(row["objective"][:160]))


def _accounting(report):
    return [("Reserved calls", report["reserved_calls"]), ("Recorded calls", report["recorded_calls"]),
            ("Unknown outcomes", report["unknown_outcomes"]), ("Not dispatched", report["not_dispatched"]),
            ("Calls without usage", report["calls_without_usage"]), ("Protocol errors", report["protocol_errors"])]


def _tokens(totals, observations, count):
    # A missing observation never contributes a reported zero.
    return " | ".join("-" if not observations[name] else
                      str(totals[name]) + (f" ({observations[name]}/{count})" if observations[name] < count else "")
                      for name in ("input_tokens", "output_tokens", "cached_input_tokens"))


def _reported_tokens(report):
    total, partial = reported(report)
    if total is None:
        return "-"
    return str(total) + (" (partial)" if partial else "")


def usage_table(report):
    rows = _accounting(report)
    rows.append(("Reported tokens", _reported_tokens(report)))
    if "token_budget" in report:
        budget = report["token_budget"]
        rows.extend([("Token admission", f"{budget['charged']} / {budget['limit']}"),
                     ("Estimated portion", budget["estimated_tokens"]), ("Remaining", budget["remaining"])])
    lines = [table(rows), "", "Role | Recorded calls | Input | Output | Cached input"]
    roles = defaultdict(list)
    for call in report["calls"]:
        role = call["phase"]
        # Never render an untrusted label as additional terminal rows or columns.
        label = role if isinstance(role, str) and role.isidentifier() and len(role) <= 64 else "unknown"
        roles[label].append(call["usage"])
    for role, records in sorted(roles.items()):
        totals = {k: sum(row.get(k, 0) for row in records) for k in TOKEN_FIELDS}
        observations = {k: sum(k in row for row in records) for k in TOKEN_FIELDS}
        lines.append(f"{role} | {len(records)} | " + _tokens(totals, observations, len(records)))
    count = report["recorded_calls"]
    lines.append(f"Total | {count} | " + _tokens(report["reported_tokens"], report["token_observations"], count))
    lines.append("Cached input is included in input. Fractions show partial coverage. A dash means unreported.")
    return "\n".join(lines)


def _next(state, decision, actions, root, *, supervised=False, replan=None):
    from .project_revision import can_revise

    enabled = {row["id"] for row in actions if row["enabled"]}
    if state["status"] == "COMPLETED":
        return "agentctl export <new-branch>  |  agentctl diff"
    if state["status"] == "CANCELLED":
        return "agentctl run 'new goal'"
    code = (decision["diagnostic"] or {}).get("code")
    if code == "RUNTIME_CHANGED" and decision["pending_effect"]:
        return "Use the original agentctl status and review the pending effect there."
    if code in {"AUTHORITY_CHANGED", "RUNTIME_CHANGED"}:
        return "agent-control explain --state " + shlex.quote(str(root))
    if state["paused"] and "continue" in enabled:
        if (decision.get("technical_recovery") or {}).get("exhausted"):
            return "agentctl retry (review exhausted technical recovery)"
        return "agentctl continue  |  agentctl status"
    if supervised and state["status"] in {"RUNNING", "WAITING_EXTERNAL"} and not state["paused"]:
        return "agentctl pause  |  agentctl status  |  agentctl context --summary"
    if (state["policy"].get("project_workflow", {}).get("production_checks")
            and (state.get("pending") or {}).get("kind") in {"verify", "guard-check"}):
        command = "agentctl resume --one" if state["status"] == "RUNNING" else "agentctl retry"
        return command + " (local verification with the original controller checkout and driver)"
    revision = 'agentctl revise "correction"' if can_revise(state, root) else None
    restore = "agentctl restore" if can_revise(state, root, restoring=True) else None
    if decision["approvable"]:
        alternate = "cancel" if decision["approval_purpose"] == "work-plan" else "reject"
        options = ["agentctl diff", "agentctl approve", restore, revision, "agentctl " + alternate]
        return "  |  ".join(filter(None, options))
    if state["status"] in {"RUNNING", "WAITING_EXTERNAL"} and not state["paused"]:
        options = ["agentctl resume", restore, revision, "agentctl cancel" if "cancel" in enabled else None]
        return "  |  ".join(filter(None, options))
    commands = []
    phase = (state.get("task") or {}).get("resume_phase")
    failed = state["status"] == "FAILED" and autonomous(state["policy"]) and not state.get("pending")
    if phase in {"architect", "test_design", "tester"} or (failed and phase in {"developer", "chief_plan"}):
        commands.append("agentctl context --role " + phase)
    if "tokens" in state["policy"]["limits"] and (
            code in {"TOKEN_BUDGET_EXHAUSTED", "MODEL_OUTCOME_UNKNOWN"} or (failed and "replan" in enabled)
            or (replan and replan.tokens_only)):
        commands.append("agentctl budget")
    rate_limit = (decision["diagnostic"] or {}).get("details", {}).get("category") == "RATE_LIMIT"
    if "retry-effect" in enabled and rate_limit and state["policy"]["reasoning"]["kind"] == "codex":
        commands.append("agentctl retry --wait (check account online, then review possible additional charge)")
    elif enabled.intersection({"reconcile-effect", "retry-effect", "reverify", "reconcile", "continue"}):
        commands.append("agentctl retry")
    elif any(a["id"] == "retry-effect" and "cooldown" in a["condition"] for a in actions):
        commands.append("agentctl retry --wait (cooldown and online account check, possible additional charge)")
    if restore:
        commands.append(restore)
    if revision:
        commands.append(revision)
    if "replan" in enabled and (replan is None or replan.fits) and code != "TOKEN_BUDGET_EXHAUSTED":
        from .planning import replan_minimum
        if state["model_calls"] + replan_minimum(state) <= state["policy"]["limits"]["model_calls"]:
            commands.append("agentctl replan")
    if "cancel" in enabled:
        commands.append("agentctl cancel")
    return "  |  ".join(commands) or "Inspect this run with agent-control explain --state <run-directory>"


def _local_time(timestamp):
    try:
        return datetime.fromtimestamp(timestamp, timezone.utc).astimezone().isoformat(timespec="seconds")
    except (ValueError, OverflowError, OSError):
        return "unavailable"


def limit_rows(limits):
    """Current account observations are independent of run admission and past failures."""
    status = limits["status"]
    if status != "available":
        return [("Codex limits", f"{status}. Check /status in Codex CLI with the same account.")]
    rows = [("Codex account", "Current observation. Request success is not guaranteed.")]
    allowed = limits["ordinary_usage_allowed"]
    rows.append(("Ordinary usage allowed", "unknown" if allowed is None else allowed))
    for window in limits["windows"]:
        minutes = window["window_minutes"]
        duration = {300: "5h", 10080: "7d"}.get(minutes, f"{minutes} min" if minutes else "duration unknown")
        reset = window["resets_at"]
        when = _local_time(reset) if reset is not None else "unknown"
        rows.append((f"Codex {window['name']} ({duration})",
                     f"{100 - window['used_percent']}% left | reset {when}"))
    if limits["reached"]:
        rows.append(("Limit reported", limits["reached"]))
    if allowed is True:
        rows.append(("Scope", "Ordinary usage can be allowed while an individual request still receives HTTP 429."))
    return rows


def _provider_rows(details):
    rows = []
    if details.get("source") and details.get("evidence"):
        evidence = {"structured": "structured field", "http_message": "HTTP in CLI message",
                    "inferred": "text inference", "none": "cause unknown"}.get(details["evidence"], "unknown")
        rows.append(("Codex diagnostic", f"{details['source']} | {evidence}"))
        if details.get("http_status"):
            rows.append(("Reported HTTP status", details["http_status"]))
        if details.get("provider_code"):
            rows.append(("Provider code", details["provider_code"]))
        if details.get("retry_hint_seconds"):
            rows.append(("Bounded retry hint", f"{details['retry_hint_seconds']} seconds"))
    if details.get("category") == "RATE_LIMIT":
        reason = {"quota": "Usage or quota limit indicated.", "rate": "Request rate limit indicated."}
        rows.append(("Provider", reason.get(details.get("limit_kind"), "Limit type unknown.") +
                     " Check agentctl limits. Local cooldown expiry does not establish quota renewal."))
    return rows


def _dispatch_rows(state, receipt):
    pending = state.get("pending") or {}
    if pending.get("kind") != "model":
        return []
    if pending.get("dispatch_state") == "not_started":
        outcome = "Not dispatched. The same reservation can be used after recovery."
    elif receipt and receipt["present"]:
        outcome = "Receipt present. Reconcile it against this exact request before continuing."
    else:
        outcome = "Outcome unknown. The reservation stays charged. A replacement may cost extra."
    return [("Pending model call", pending["id"]), ("Dispatch", outcome)]


def print_status(root, *, historical=False, limits=None):
    from .project_supervisor import supervisor_active
    from .project_pause import PAUSE_FILE
    supervised = supervisor_active(root)
    store = Store(root)
    state = store.state
    decision = decision_document(state)
    actions, _, receipt = action_guidance(store, decision)
    rows = [("Run directory", root), ("Goal", state["goal"]["objective"]),
            ("Status", state["status"] + (" (paused)" if state["paused"] else "")),
            ("Phase", decision["phase"]), ("Model call limit", state["policy"]["limits"]["model_calls"])]
    if supervised:
        rows.append(("Supervisor", "active | eligible work advances automatically"))
    elif state["status"] not in {"COMPLETED", "CANCELLED"} and (root / "health.json").is_file():
        rows.append(("Supervisor", "inactive | agentctl resume --background to restart"))
    if not state["paused"] and (root / PAUSE_FILE).exists():
        rows.append(("Pause", "requested | pending between steps"))
    if decision["head"]:
        rows.append(("Candidate", decision["head"]))
    task = state.get("task")
    if task:
        rows.extend(allowances(state["policy"], task))
        if task.get("phase") == "await_human":
            rows.append(("Stopped at", task.get("resume_phase")))
        for key, label in (("baseline", "Original tests"), ("candidate_evidence", "Candidate tests")):
            if task.get(key):
                rows.append((label, len(task[key]["junit"]["executed_identities"])))
    if state["status"] == "COMPLETED":
        task = latest_completed(state)
        rows.extend([("Verified local merge", task["merge_sha"]),
                     ("Postmerge tests", len(task["postmerge_evidence"]["junit"]["executed_identities"]))])
    if task:
        rows.extend(("Repair reason", text) for text in summaries(task))
    if task and "guard_checks" in task:
        checks = task["guard_checks"]
        counts = {name: sum(row["status"] == name for row in checks)
                  for name in ("detected", "survived", "inconclusive")}
        rows.append(("Guard checks", " | ".join(f"{key} {count}" for key, count in counts.items())))
        missed = sum(bool(row.get("counterexamples")) for row in checks)
        if missed:
            rows.append(("Proven test gaps", f"{missed} mutations changed observed behavior | see agentctl diff"))
        if (task.get("frozen_tests") or {}).get("guard_repairs") and task.get("phase") != "independent_verify":
            from .project_evidence import report as guard_report
            unmatched = sum(1 for row in guard_report(task) if row.get("prior_location"))
            if unmatched:
                rows.append(("Prior guard sites", f"{unmatched} unmatched | see independent assessments"))
    if task and task.get("consultation"):
        rows.append(("Chief architect", "consulting for " + task["consultation"]["role"]))
    if task and task.get("consultations"):
        last = task["consultations"][-1]
        rows.append(("Chief decisions", f"{len(task['consultations'])} | last {last['role']} -> "
                     f"{last['target'] or 'owner'}"))
    if task and task.get("consultation_skips"):
        rows.append(("Advice skipped", f"{len(task['consultation_skips'])} | reserved capacity for required work"))
    if task and task.get("coverage_review"):
        from .project_coordination import production_required
        mixed = production_required(task["coverage_review"]["review"])
        action = "production repair and independent tests" if mixed else "independent test correction"
        rows.append(("Coverage", f"Architect review pending before {action}."))
    if task and task.get("supplement"):
        rows.append(("Coverage", "Additional independent tests required. Frozen tests retained."))
    elif task and (task.get("frozen_tests") or {}).get("checks"):
        controls = task["frozen_tests"]["checks"]
        count = sum(row["kind"] == "malformed" for row in controls)
        valid = sum(row.get("variant") == "compatible" for row in controls if row["kind"] == "malformed")
        rows.append(("Frozen checks", f"{len(controls)} independent cases | {count - valid} malformed inputs"
                     + (f" | {valid} valid controls" if valid else "")))
        proofs = task["frozen_tests"].get("repair_proofs")
        if proofs:
            rows.append(("Reproduced fixes", len(proofs)))
    diagnostic = decision["diagnostic"] or {}
    if diagnostic or state.get("reason"):
        rows.append(("Stop", diagnostic.get("code")))
        rows.append(("Reason", diagnostic.get("message") or state.get("reason")))
    if diagnostic.get("code") == "RUNTIME_CHANGED" and decision["pending_effect"]:
        # Report the saved hold separately. It cannot authorize action by this runtime.
        diagnostic = state.get("diagnostic") or {}
        rows.append(("Saved stop", diagnostic.get("code")))
        rows.append(("Saved reason", diagnostic.get("message") or state.get("reason")))
    details = diagnostic.get("details", {})
    rows.extend(_dispatch_rows(state, receipt))
    if state["policy"]["reasoning"]["kind"] == "codex":
        rows.extend(_provider_rows(details))
    for name, value in (("Local", details),
                        ("Recovery", state.get("technical_recovery") or {})):
        deadline = value.get("retry_at") or value.get("next_attempt")
        if type(deadline) in (float, int):
            rows.append((name + " retry after", _local_time(deadline)))
    replan = None
    try:
        report = usage_report(store)
        rows.extend(_accounting(report))
        budget = report.get("token_budget")
        if budget:
            rows.append(("Token admission", f"{budget['charged']} / {budget['limit']}"))
            rows.append(("Remaining tokens", budget["remaining"]))
            from .project_forecast import policy_hold, policy_recovery, replan_quote, status_forecast
            if policy_hold(state) and diagnostic.get("code") not in {"AUTHORITY_CHANGED", "RUNTIME_CHANGED"}:
                replan = replan_quote(state, budget)
                rows.extend(policy_recovery(state, replan))
            else:
                rows.extend(status_forecast(state, budget))
    except (Closed, ValueError, OSError) as exc:
        rows.append(("Usage unavailable", exc))
    if limits is not None:
        rows.extend(limit_rows(limits))
    print(table(rows))
    if historical:
        print("Retained run. Use --run-id", root.name, "when inspecting or exporting this result.")
    else:
        if Path(state["policy"]["product"]) != Path.cwd():
            print("Run these commands from", shlex.quote(state["policy"]["product"]))
        print("Next:", _next(state, decision, actions, root, supervised=supervised, replan=replan))
