"""Read-only, path-level context diagnostics across attempts and controller versions."""
from __future__ import annotations

import json

from control_plane_core import fingerprint

from .contracts import COMMON, ROLE_SCHEMAS
from .diagnostics import safe_text
from .io import Closed
from .paths import valid_path
from .store import Store
from .usage import receipt_usage


def _calls(store):
    """Observe just this snapshot's reservations, even during receipt publication."""
    state = store.state
    if (store.root / "receipts").is_symlink():
        raise Closed("Invalid receipt directory")
    consumed = state.get("receipts", {})
    for identity, entry in consumed.items():
        receipt = store.read_receipt(identity)
        request = receipt["request"]
        if (not isinstance(entry, dict) or entry.get("kind") != request.get("kind")
                or entry.get("output_hash") != receipt["output_hash"]):
            raise Closed("Consumed receipt differs from the recorded state")
        if request["kind"] == "model":
            yield request, receipt["output"], "recorded"

    seen = set(consumed)
    for intent in [*state.get("abandoned_effects", []), state.get("pending")]:
        if not intent or intent["kind"] != "model":
            continue
        key, request = intent["id"], intent["request"]
        if (key in seen or fingerprint(request) != key or request["kind"] != "model"
                or request["run_id"] != state["run_id"]):
            raise Closed("Invalid context reservation")
        seen.add(key)
        if (store.root / "receipts" / (key + ".json")).exists():
            yield request, store.read_receipt(key)["output"], "saved"
        elif intent.get("dispatch_state") == "not_started":
            yield request, None, "not_dispatched"
        else:
            yield request, None, "pending_unknown" if intent is state.get("pending") else "abandoned_unknown"


def _path(name):
    # A model's requested path is untrusted. Never read or resolve it.
    if not valid_path(name):
        return "[invalid path]"
    return safe_text(name, limit=500)


def _sources(payload):
    """Keep omissions separate from files that were absent or undecodable."""
    inputs = {key: [] for key in ("full", "excerpts", "omitted", "missing", "binary")}
    size = 0
    for name, source in payload["sources"].items():
        kind = next((k for k in ("missing", "binary", "omitted") if source.get(k)), None)
        if not kind and isinstance(source.get("content"), str):
            kind = "excerpts" if source.get("excerpt") else "full"
            size += len(source["content"].encode())
        inputs[kind or "omitted"].append(_path(name))
    inputs["omitted"].extend(_path(name) for name in payload.get("omitted_paths", []))
    return dict(source_bytes=size, **inputs)


def _row(request, output, status, reasoning):
    payload = request["payload"]
    task = payload["task"]
    retrieval = payload.get("retrieval", {})
    searches = task.get("search_results", {})
    role = payload["phase"]
    if role not in ROLE_SCHEMAS:
        raise Closed("Invalid context role")
    response = {}
    counters = {}
    if status in {"saved", "recorded"}:
        if not isinstance(output, dict):
            raise Closed("Invalid model receipt output")
        counters, _ = receipt_usage(output, reasoning)
        if output.get("protocol_error"):
            status = "protocol_error"
        else:
            response = output["result"]
            if response["verdict"] not in COMMON["verdict"]["enum"]:
                raise Closed("Invalid context verdict")
    row = dict(usage=counters, role=role, attempt=request["attempt"], epoch=request["epoch"], turn=task.get("turn", 0),
               round=task.get("context_rounds", 0) + 1, status=status, verdict=response.get("verdict"),
               followups_remaining=retrieval.get("context_followups_remaining"),
               final_test_turn=bool(retrieval.get("final_test_turn")),
               final_architect_turn=bool(retrieval.get("final_architect_turn")),
               stalled=bool(retrieval.get("stalled")),
               **_sources(payload), searches=len(searches),
               searches_with_hits=sum(bool(r.get("matches")) for r in searches.values()),
               requested_files=[_path(name) for name in response.get("requested_files", [])],
               requested_searches=len(response.get("requested_searches", [])),
               edits=len(response.get("edits", [])) if response else None)
    adjustments = retrieval.get("excerpt_adjustments", {})
    for key in ("split", "rejected"):
        count = adjustments.get(key, 0)
        if type(count) is not int or count < 0:
            raise Closed("Invalid excerpt adjustment count")
        row[key + "_ranges"] = count
    if any(type(row[key]) is not int or row[key] < 0 for key in ("epoch", "turn", "round")) or any(
            row[key] is not None and type(row[key]) is not int for key in ("attempt", "followups_remaining")):
        raise Closed("Invalid context position")
    return row


def context_report(store, role=None):
    """Compare consecutive input selectors per role. No prompt, search text or proposal bodies."""
    try:
        reasoning = store.state["policy"].get("reasoning", {})
        rows = [_row(*call, reasoning) for call in _calls(store)]
    except (AttributeError, KeyError, TypeError):
        raise Closed("Malformed context evidence") from None
    state = store.state
    if len(rows) != state["model_calls"]:
        raise Closed("Model reservations and context evidence differ")
    rows.sort(key=lambda r: (r["epoch"], r["attempt"] or 0, r["turn"]))
    previous = {}
    for row in rows:
        key = row["role"], row["attempt"]
        current = set(row["full"] + row["excerpts"])
        before = previous.get(key, set()) if row["round"] > 1 else set()
        row["dropped"] = sorted(before - current)
        row["already_supplied"] = sorted(current.intersection(row["requested_files"]))
        if row["status"] in {"recorded", "protocol_error"}:
            previous[key] = current
    return dict(schema=1, run_id=state["run_id"], revision=state.get("revision", 0),
                calls=[row for row in rows if role is None or row["role"] == role])


def _summary(rows):
    """Aggregate observations within each attempt. Missing counters never become zero."""
    print("Attempt | Role | Reserved | Lookups | Unknown | Unsent | Source bytes | Input | Output | Cached input")
    groups = {}
    for row in rows:
        groups.setdefault((row["attempt"], row["role"]), []).append(row)
    for (attempt, role), calls in groups.items():
        observed = [r for r in calls if r["status"] != "not_dispatched"]

        def counter(name):
            values = [r["usage"][name] for r in observed if name in r["usage"]]
            if not values:
                return "-"
            return str(sum(values)) + ("*" if len(values) < len(observed) else "")

        print(attempt or "-", role, len(calls), sum(r["verdict"] == "need_context" for r in calls),
              sum(r["status"] in {"abandoned_unknown", "pending_unknown"} for r in calls),
              len(calls) - len(observed), sum(r["source_bytes"] for r in calls),
              counter("input_tokens"), counter("output_tokens"), counter("cached_input_tokens"), sep=" | ")
    print("Source bytes count prepared inputs. * means partial, - means unreported. Cached input is included.")


def print_context(root, *, role=None, json_output=False, summary=False):
    report = context_report(Store(root), role)
    if json_output:
        print(json.dumps(report))
        return 0
    print("Run", report["run_id"], "| source bytes exclude metadata")
    if summary:
        _summary(report["calls"])
        return 0
    print("Prepared inputs and response requests for the next turn. Dropped compares consecutive inputs.")
    if not report["calls"]:
        print("No matching model calls.")
    for row in report["calls"]:
        remaining = row["followups_remaining"]
        flags = (" | final test turn" if row["final_test_turn"] else "")
        if row["final_architect_turn"]:
            flags += " | final architect turn"
        if row["stalled"]:
            flags += " | stalled"
        print(row["role"], "| attempt", row["attempt"] or "-", "| round", row["round"],
              "|", row["status"], row["verdict"] or "-", "| bytes", row["source_bytes"],
              "| follow-ups left", str(remaining if remaining is not None else "-") + flags)
        if row["split_ranges"] or row["rejected_ranges"]:
            print("   prior ranges split", row["split_ranges"], "| rejected", row["rejected_ranges"])
        if row["searches"]:
            print("   searches with hits", row["searches_with_hits"], "of", row["searches"])
        for key in ("full", "excerpts", "omitted", "missing", "binary", "dropped",
                    "requested_files", "already_supplied"):
            paths = row[key]
            if paths:
                suffix = " ... use --json for more" if len(paths) > 12 else ""
                print("  ", key.replace("_", " "), len(paths), ascii(paths[:12]) + suffix)
        if row["requested_searches"]:
            print("   requested searches", row["requested_searches"])
        if row["role"] == "tester" and row["edits"] is not None:
            ignored = row["edits"] and row["verdict"] != "ready"
            print("   ignored test edits" if ignored else "   proposed test edits", row["edits"])
    return 0
