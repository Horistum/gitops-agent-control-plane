"""Public history projection of validated, read-only usage observations."""
from datetime import datetime, timezone
import json
import re

from control_plane_core import fingerprint

from .contracts import ROLE_SCHEMAS
from .io import Closed
from .project_repairs import separate
from .usage import TOKEN_FIELDS, model_observations, receipt_usage, usage_report


STATUSES = frozenset({"RUNNING", "WAITING_EXTERNAL", "NEEDS_DECISION", "BLOCKED_POLICY",
                      "FAILED", "CANCELLED", "COMPLETED"})
# Keep historical ISO spelling, but forbid arbitrary separators and normalized
# invalid offsets (e.g. +00:60 is otherwise accepted as one hour by Python).
STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}"
                   r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?")
COUNTS = ("reserved_calls", "recorded_calls", "unknown_outcomes", "not_dispatched")


def _instant(stamp):
    if not isinstance(stamp, str) or not STAMP.fullmatch(stamp):
        return None
    try:
        instant = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    # Comparing aware datetimes avoids overflow at the year 1/9999 boundaries.
    return instant if instant.tzinfo else instant.replace(tzinfo=timezone.utc)


def history_time_key(stamp):
    """Compare instants in UTC without changing stored or printed timestamps."""
    # Keep opaque legacy values in their original lexical order after dates.
    # Strict usage metadata checks still apply if a row is selected.
    instant = _instant(stamp)
    return (False, stamp) if instant is None else (True, instant)


def reported(report):
    """Return observed tokens once, preserving absent and reported-zero counters."""
    observed = report["token_observations"]
    fields = ("input_tokens", "output_tokens")
    values = [report["reported_tokens"][key] for key in fields if observed[key]]
    partial = report["unknown_outcomes"] > 0 or any(observed[k] < report["recorded_calls"] for k in fields)
    return sum(values) if values else None, partial


class _HistoryEvidence:
    """Check selected non-model records during the same reads as usage_report."""

    def __init__(self, store):
        self._store = store
        self.root, self.state = store.root, store.state
        self.unsent = set()
        intents = self.state.get("abandoned_effects", [])
        if self.state.get("pending") is not None:
            intents = [*intents, self.state["pending"]]
        for intent in intents:
            if intent["kind"] != "model" and "dispatch_state" in intent:
                raise Closed("Unexpected model dispatch metadata.")
            if "request" in intent and not isinstance(intent["request"].get("payload"), dict):
                raise Closed("Invalid history intent payload.")
            if intent.get("dispatch_state") == "not_started":
                self.unsent.add(intent["id"])

    def read_receipt(self, identity):
        if identity in self.unsent:
            raise Closed("Undispatched intent has a receipt.")
        receipt = self._store.read_receipt(identity)
        if "output" not in receipt or not isinstance(receipt["request"].get("payload"), dict):
            raise Closed("Invalid history receipt.")
        return receipt


def history_row(store):
    state = store.state
    stamp = state["updated_at"]
    if state["status"] not in STATUSES or _instant(stamp) is None:
        raise Closed("Invalid history metadata.")
    # Store.read_receipt binds the durable request to the same identity.
    # Compare canonical fingerprints, since Python considers False equal to 0.
    for identity, entry in state.get("receipts", {}).items():
        if "request" in entry and fingerprint(entry["request"]) != identity:
            raise Closed("History request differs from the consumed receipt.")
    report = usage_report(_HistoryEvidence(store), history=True)
    tokens, partial = reported(report)
    return {"run_id": state["run_id"], "updated_at": stamp, "status": state["status"],
            **{name: report[name] for name in COUNTS}, "reported_tokens": tokens, "partial": partial}


def _metrics(row):
    counts = " ".join(str(row[name]) for name in COUNTS)
    tokens = row["reported_tokens"]
    return f"{counts} {tokens if tokens is not None else '-'}" + (" (partial)" if row["partial"] else "")


def history_output(rows, *, json_output):
    totals = {name: sum(row[name] for row in rows) for name in COUNTS}
    observed = [row["reported_tokens"] for row in rows if row["reported_tokens"] is not None]
    totals["reported_tokens"] = sum(observed) if observed else None
    totals["partial"] = any(row["partial"] for row in rows)
    if json_output:
        return json.dumps({"runs": rows, "totals": totals})
    lines = ["Run ID Updated at Status Reserved calls Recorded calls Unknown outcomes Not dispatched Reported tokens"]
    lines.extend(f"{row['run_id']} {row['updated_at']} {row['status']} {_metrics(row)}" for row in rows)
    lines.append("Total - - " + _metrics(totals))
    return "\n".join(lines)


def _repair_call(request, output, status, reasoning):
    """Keep only controller counters and portable receipt usage, even for retired attempts."""
    request = request or {}  # Some older unknown reservations have no request body.
    payload = request.get("payload", {})
    task = payload.get("task", {})
    role = payload.get("phase")
    if not isinstance(task, dict) or (role is not None and role not in ROLE_SCHEMAS):
        raise Closed("Invalid repair usage metadata")
    position = (request.get("epoch", 0), request.get("attempt") or 0, request.get("turn", 0))
    counters = {key: task.get(key, 0) for key in ("baseline_repairs", "test_repairs", "repairs")}
    reserve = task.get("proof_reserve_used", False)
    if (any(type(n) is not int or n < 0 for n in (*position, *counters.values()))
            or type(reserve) is not bool):
        raise Closed("Invalid repair usage counters")
    usage = receipt_usage(output, reasoning)[0] if status in {"saved", "recorded"} else {}
    return dict(position=position, item=request.get("item"), attempt=request.get("attempt"),
                counters=counters if counters.keys() & task.keys() or role == "discovery" else None,
                reserve=reserve, role=role or "unknown", usage=usage, status=status)


def _periods(calls, policy):
    """A charge starts with the first request carrying it, never the review that triggered it."""
    kinds = {"baseline_repairs": "initial_test", "test_repairs": "test",
             "repairs": "production" if separate(policy) else "shared"}
    prior = {}
    for call in sorted(calls, key=lambda row: row["position"]):
        key = call["item"], call["attempt"]
        counts = call["counters"]
        if counts is None:
            yield "unclassified", None, call
            continue
        before, kind, number = prior.get(key, ({}, "initial", None))
        changed = [name for name in kinds if counts[name] != before.get(name, 0)]
        if len(changed) == 1 and counts[changed[0]] > before.get(changed[0], 0):
            name, = changed
            kind = "test_reserve" if name == "test_repairs" and call["reserve"] else kinds[name]
            number = counts[name]
        elif changed:
            # Missing intermediate frames cannot establish which charge came last.
            kind, number = "unclassified", None
        prior[key] = counts, kind, number
        yield kind, number, call


def _repair_metrics(calls):
    seen = {key: sum(key in call["usage"] for call in calls) for key in TOKEN_FIELDS}
    tokens = {key: sum(call["usage"].get(key, 0) for call in calls) if seen[key] else None
              for key in TOKEN_FIELDS}
    row = dict(reserved_calls=len(calls),
               recorded_calls=sum(c["status"] in {"recorded", "saved"} for c in calls),
               unknown_outcomes=sum(c["status"] in {"pending_unknown", "abandoned_unknown"} for c in calls),
               not_dispatched=sum(c["status"] == "not_dispatched" for c in calls),
               token_observations=seen, reported_tokens=tokens)
    total, partial = reported(row)
    return dict(row, reported_tokens=total, partial=partial, **tokens)


def repair_usage(store):
    """Reconcile initial work and repair periods without estimating missing provider counters."""
    state = store.state
    policy = state["policy"]
    calls = [_repair_call(request, output, status, policy.get("reasoning", {}))
             for _, request, output, status in model_observations(_HistoryEvidence(store))]
    if len(calls) != state["model_calls"]:
        raise Closed("Model reservations and repair usage evidence differ")
    groups, by_type = {}, {}
    for kind, number, call in _periods(calls, policy):
        key = call["item"], call["attempt"], kind, number
        groups.setdefault(key, {}).setdefault(call["role"], []).append(call)
        by_type.setdefault(kind, []).append(call)
    periods = [dict(attempt=attempt, repair_type=kind, repair_number=number,
                    by_role={role: _repair_metrics(group) for role, group in roles.items()},
                    totals=_repair_metrics([c for group in roles.values() for c in group]))
               for (_, attempt, kind, number), roles in groups.items()]
    return dict(schema=1, run_id=state["run_id"], revision=state.get("revision", 0), billing_ready=False,
                periods=periods, by_type={kind: _repair_metrics(group) for kind, group in by_type.items()},
                totals=_repair_metrics(calls))


def _repair_line(attempt, label, role, row):
    fields = [str(attempt if attempt is not None else "-"), label, role, *(str(row[k]) for k in COUNTS)]
    for key in ("input_tokens", "output_tokens", "cached_input_tokens", "reported_tokens"):
        partial = (row["partial"] if key == "reported_tokens" else
                   row["token_observations"][key] < row["reserved_calls"] - row["not_dispatched"])
        fields.append("-" if row[key] is None else str(row[key]) + ("*" if partial else ""))
    return " | ".join(fields)


def repair_output(report, *, json_output):
    if json_output:
        return json.dumps(report)
    lines = ["Attempt | Work | Role | Reserved | Recorded | Unknown | Unsent | Input | Output | Cached input"
             " | Reported tokens"]
    for period in report["periods"]:
        label = period["repair_type"]
        if period["repair_number"] is not None:
            label += " #" + str(period["repair_number"])
        for role, row in period["by_role"].items():
            lines.append(_repair_line(period["attempt"], label, role, row))
        if len(period["by_role"]) > 1:
            lines.append(_repair_line(period["attempt"], label, "Subtotal", period["totals"]))
    for kind, row in report["by_type"].items():
        lines.append(_repair_line("All", kind, "Total", row))
    lines.append(_repair_line("All", "All", "Total", report["totals"]))
    lines.append("Each repair includes requests from its first counter increase until the next repair or attempt.")
    lines.append("Reported input plus output includes cached input once. * means partial, - means unreported.")
    return "\n".join(lines)
