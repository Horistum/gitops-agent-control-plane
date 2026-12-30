"""Read-only, path-level context diagnostics across attempts and controller versions."""
from __future__ import annotations

import json

from .contracts import COMMON, ROLE_SCHEMAS
from .diagnostics import safe_text
from .io import Closed, digest
from .paths import valid_path
from .store import Store
from .usage import model_observations, receipt_usage


def _path(name):
    # A model's requested path is untrusted. Never read or resolve it.
    if not valid_path(name):
        return "[invalid path]"
    return safe_text(name, limit=500)


def _sources(payload):
    """Keep omissions separate from files that were absent or undecodable."""
    inputs = {key: [] for key in ("full", "excerpts", "omitted", "missing", "binary")}
    size = 0
    spans = []
    for name, source in payload["sources"].items():
        kind = next((k for k in ("missing", "binary", "omitted") if source.get(k)), None)
        if not kind and isinstance(source.get("content"), str):
            part = source.get("excerpt")
            kind = "excerpts" if part else "full"
            raw = source["content"].encode()
            size += len(raw)
            # Retain byte lengths, never the source text, until receipt ordering.
            # Historical rows without blob provenance can match exact reads only.
            path = name.rsplit("#L", 1)[0] if part else name
            blob = source.get("sha256")
            if blob is not None and not isinstance(blob, str):
                raise Closed("Invalid context source identity")
            identity = (path, blob or (name, digest(raw)))
            if part:
                start, end = part["start"], part["end"]
                lengths = [len(line.encode()) for line in source["content"].splitlines(keepends=True)]
                if type(start) is not int or type(end) is not int or start < 1 or end - start + 1 != len(lengths):
                    raise Closed("Invalid context line range")
                spans.append((identity, start, lengths))
            else:
                spans.append((identity, None, len(raw)))
        inputs[kind or "omitted"].append(_path(name))
    inputs["omitted"].extend(_path(name) for name in payload.get("omitted_paths", []))
    return dict(source_bytes=size, _spans=spans, **inputs)


def _unique_bytes(spans, seen):
    """Count each blob line once per path, attempt and role, including overlaps."""
    new = 0
    for identity, first, size in spans:
        observed = seen.setdefault(identity, {})
        if observed is None:  # Whole file already supplied.
            continue
        if first is None:
            prior = sum(observed.values())
            if prior > size:
                raise Closed("Inconsistent context source byte counts")
            new += size - prior
            seen[identity] = None
        else:
            for index, length in enumerate(size, first):
                if index not in observed:
                    observed[index] = length
                    new += length
                elif observed[index] != length:
                    raise Closed("Inconsistent context source line lengths")
    return new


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
            allowed = COMMON["verdict"]["enum"]
            if role == "chief_plan" and "architect_consultation" in retrieval:
                routes = retrieval["architect_consultation"]["routes"]
                if not isinstance(routes, dict) or not routes.keys() <= {"fix", "ready", "test", "replan"}:
                    raise Closed("Invalid chief consultation routes")
                allowed = {"blocked", *routes}
            if response["verdict"] not in allowed:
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
    compact = retrieval.get("delivery_compaction")
    if compact is not None:
        saved = compact["saved_bytes"]
        if (compact["level"] not in {"optional", "repair"}
                or type(saved) is not int or saved <= 0):
            raise Closed("Invalid delivery compaction observation")
        row["compaction"] = dict(level=compact["level"], saved_bytes=saved)
    if role == "chief_plan" and "architect_consultation" in retrieval:
        referral = retrieval["architect_consultation"]
        origin = referral["issue"]["role"]
        trigger = referral["issue"]["kind"]
        target = referral["routes"].get(row["verdict"])
        if (origin not in ROLE_SCHEMAS or trigger not in {"blocked", "stalled", "repeat_finding",
                                                         "systemic_finding", "coverage_gap"}
                or (target is not None and target not in ROLE_SCHEMAS)):
            raise Closed("Invalid chief consultation context")
        row["consultation"] = dict(role=origin, trigger=trigger, target=target)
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
        rows = [_row(request, output, status, reasoning)
                for _, request, output, status in model_observations(store)]
    except (AttributeError, KeyError, TypeError):
        raise Closed("Malformed context evidence") from None
    state = store.state
    if len(rows) != state["model_calls"]:
        raise Closed("Model reservations and context evidence differ")
    rows.sort(key=lambda r: (r["epoch"], r["attempt"] or 0, r["turn"]))
    previous, seen = {}, {}
    for row in rows:
        key = row["role"], row["attempt"]
        row["unique_source_bytes"] = _unique_bytes(row.pop("_spans"), seen.setdefault(key, {}))
        row["repeated_source_bytes"] = row["source_bytes"] - row["unique_source_bytes"]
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
    print("Attempt | Role | Reserved | Lookups | Unknown | Unsent | Source bytes | Input | Output | Cached input"
          " | Unique bytes | Repeated bytes | Repeat % | Lookup tokens")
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

        size = sum(r["source_bytes"] for r in calls)
        repeat = sum(r["repeated_source_bytes"] for r in calls)
        # Charge a lookup to the turn that requested context. A successful
        # follow-up also does useful work and is not intrinsically overhead.
        lookups = [r["usage"] for r in observed if r["verdict"] == "need_context"]
        keys = ("input_tokens", "output_tokens")
        values = [usage[k] for usage in lookups for k in keys if k in usage]
        tokens = str(sum(values)) + ("*" if len(values) < 2 * len(lookups) else "")
        print(attempt or "-", role, len(calls), len(lookups),
              sum(r["status"] in {"abandoned_unknown", "pending_unknown"} for r in calls),
              len(calls) - len(observed), size,
              counter("input_tokens"), counter("output_tokens"), counter("cached_input_tokens"),
              size - repeat, repeat, f"{100 * repeat / size:.1f}" if size else "-",
              tokens if values or not lookups else "-", sep=" | ")
    print("Source bytes count prepared inputs. * means partial, - means unreported. Cached input is included.")
    print("Repeated bytes count identical source lines by path and blob within each role and attempt.")
    print("Lookup tokens count reported input plus output on need_context replies only.")
    reduced = [r["compaction"] for r in rows if "compaction" in r]
    if reduced:
        print("Compacted requests", len(reduced), "| input bytes removed before label",
              sum(r["saved_bytes"] for r in reduced), "| token savings unmeasured")
    for row in rows:
        _print_referral(row)


def _print_referral(row):
    if "consultation" in row:
        ref = row["consultation"]
        print("Chief consultation | attempt", row["attempt"], "| turn", row["turn"] + 1,
              "|", ref["role"], "|", ref["trigger"], "|", row["status"],
              row["verdict"] or "-", "->", ref["target"] or "-")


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
              "| new", row["unique_source_bytes"], "| repeated", row["repeated_source_bytes"],
              "| follow-ups left", str(remaining if remaining is not None else "-") + flags)
        _print_referral(row)
        if "compaction" in row:
            compact = row["compaction"]
            print("   compacted", compact["level"], "| input bytes removed before label", compact["saved_bytes"])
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
