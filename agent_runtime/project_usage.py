"""Public history projection of validated, read-only usage observations."""
from datetime import datetime
import json
import re

from .io import Closed
from .usage import usage_report


STATUSES = frozenset({"RUNNING", "WAITING_EXTERNAL", "NEEDS_DECISION", "BLOCKED_POLICY",
                      "FAILED", "CANCELLED", "COMPLETED"})
# Keep historical ISO spelling, but forbid arbitrary separators and normalized
# invalid offsets (e.g. +00:60 is otherwise accepted as one hour by Python).
STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}"
                   r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?")
COUNTS = ("reserved_calls", "recorded_calls", "unknown_outcomes", "not_dispatched")


def reported(report):
    """Return observed tokens once, preserving absent and reported-zero counters."""
    observed = report["token_observations"]
    fields = ("input_tokens", "output_tokens")
    values = [report["reported_tokens"][key] for key in fields if observed[key]]
    partial = report["unknown_outcomes"] > 0 or any(observed[k] < report["recorded_calls"] for k in fields)
    return sum(values) if values else None, partial


def history_row(store):
    state = store.state
    stamp = state["updated_at"]
    if state["status"] not in STATUSES or not isinstance(stamp, str) or not STAMP.fullmatch(stamp):
        raise Closed("Invalid history metadata.")
    datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    report = usage_report(store)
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
