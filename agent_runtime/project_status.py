"""Compact operator views from one durable revision, with no provider requests."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
import shlex

from .decisions import decision_document
from .explain import action_guidance
from .formatting import table
from .io import Closed
from .observations import latest_completed
from .store import Store
from .usage import TOKEN_FIELDS, usage_report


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
    fields = ("input_tokens", "output_tokens")
    observations = report["token_observations"]
    if not any(observations[name] for name in fields):
        return "-"
    # Cached input is already included in input. Admission estimates are not usage.
    total = sum(report["reported_tokens"][name] for name in fields if observations[name])
    partial = report["unknown_outcomes"] or any(
        observations[name] < report["recorded_calls"] for name in fields
    )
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


def _next(state, decision, actions, root):
    enabled = {row["id"] for row in actions if row["enabled"]}
    if state["status"] == "COMPLETED":
        return "agentctl export <new-branch>  |  agentctl diff"
    if state["status"] == "CANCELLED":
        return "agentctl run 'new goal'"
    code = (decision["diagnostic"] or {}).get("code")
    if code in {"AUTHORITY_CHANGED", "RUNTIME_CHANGED"}:
        return "agent-control explain --state " + shlex.quote(str(root))
    if state["paused"] and "continue" in enabled:
        return "agentctl retry (confirm continue to unpause)"
    if decision["approvable"]:
        alternate = "cancel" if decision["approval_purpose"] == "work-plan" else "reject"
        return f"agentctl diff  |  agentctl approve  |  agentctl {alternate}"
    if state["status"] in {"RUNNING", "WAITING_EXTERNAL"} and not state["paused"]:
        return "agentctl resume" + ("  |  agentctl cancel" if "cancel" in enabled else "")
    commands = []
    if enabled.intersection({"reconcile-effect", "retry-effect", "reverify", "reconcile", "continue"}):
        commands.append("agentctl retry")
    elif any(a["id"] == "retry-effect" and "cooldown" in a["condition"] for a in actions):
        commands.append("agentctl retry after cooldown (possible additional charge)")
    if "replan" in enabled and code != "TOKEN_BUDGET_EXHAUSTED":
        from .planning import replan_minimum
        if state["model_calls"] + replan_minimum(state) <= state["policy"]["limits"]["model_calls"]:
            commands.append("agentctl replan")
    if "cancel" in enabled:
        commands.append("agentctl cancel")
    return "  |  ".join(commands) or "Inspect this run with agent-control explain --state <run-directory>"


def print_status(root, *, historical=False):
    store = Store(root)
    state = store.state
    decision = decision_document(state)
    actions, _, _ = action_guidance(store, decision)
    rows = [("Run directory", root), ("Goal", state["goal"]["objective"]),
            ("Status", state["status"] + (" (paused)" if state["paused"] else "")),
            ("Phase", decision["phase"]), ("Model call limit", state["policy"]["limits"]["model_calls"])]
    if decision["head"]:
        rows.append(("Candidate", decision["head"]))
    if state["status"] == "COMPLETED":
        task = latest_completed(state)
        rows.extend([("Verified local merge", task["merge_sha"]),
                     ("Postmerge tests", len(task["postmerge_evidence"]["junit"]["executed_identities"]))])
    diagnostic = decision["diagnostic"] or {}
    if diagnostic or state.get("reason"):
        rows.append(("Stop", diagnostic.get("code")))
        rows.append(("Reason", diagnostic.get("message") or state.get("reason")))
    if diagnostic.get("details", {}).get("category") == "RATE_LIMIT":
        rows.append(("Provider", "Rate limited. The retry time is a local minimum, quota is unknown."))
    for name, value in (("Provider", diagnostic.get("details", {})),
                        ("Recovery", state.get("technical_recovery") or {})):
        deadline = value.get("retry_at") or value.get("next_attempt")
        if type(deadline) in (float, int):
            rows.append((name + " retry after", datetime.fromtimestamp(deadline, timezone.utc).astimezone()))
    try:
        report = usage_report(store)
        rows.extend(_accounting(report))
        budget = report.get("token_budget")
        if budget:
            rows.append(("Token admission", f"{budget['charged']} / {budget['limit']}"))
    except (Closed, ValueError, OSError) as exc:
        rows.append(("Usage unavailable", exc))
    print(table(rows))
    if historical:
        print("Retained run. Use --run-id", root.name, "when inspecting or exporting this result.")
    else:
        if Path(state["policy"]["product"]) != Path.cwd():
            print("Run these commands from", shlex.quote(state["policy"]["product"]))
        print("Next:", _next(state, decision, actions, root))
