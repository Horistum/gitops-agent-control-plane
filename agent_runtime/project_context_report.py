"""Read-only, path-level context diagnostics across attempts and controller versions."""
from __future__ import annotations

import json

from .contracts import COMMON, ROLE_SCHEMAS
from .diagnostics import safe_text
from .io import Closed, digest
from .paths import valid_path
from .project_context import LOOKUP_LIMITS, LOOKUP_REASONS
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
            # Retain only lengths and blank line accounting until receipt ordering.
            # Historical rows without blob provenance can match exact reads only.
            path = name.rsplit("#L", 1)[0] if part else name
            blob = source.get("sha256")
            if blob is not None and not isinstance(blob, str):
                raise Closed("Invalid context source identity")
            identity = (path, blob or (name, digest(raw)))
            if part:
                start, end = part["start"], part["end"]
                lengths = [(len(line.encode()), not line.strip())
                           for line in source["content"].splitlines(keepends=True)]
                if type(start) is not int or type(end) is not int or start < 1 or end - start + 1 != len(lengths):
                    raise Closed("Invalid context line range")
                spans.append((identity, start, lengths))
            else:
                blank = sum(len(line.encode()) for line in source["content"].splitlines(keepends=True)
                            if not line.strip())
                spans.append((identity, None, (len(raw), blank)))
        inputs[kind or "omitted"].append(_path(name))
    inputs["omitted"].extend(_path(name) for name in payload.get("omitted_paths", []))
    return dict(source_bytes=size, _spans=spans, **inputs)


def _unique_bytes(spans, seen):
    """Count each blob line once per path, attempt and role, including overlaps."""
    new = blank = 0
    for identity, first, size in spans:
        observed = seen.setdefault(identity, {})
        if observed is None:  # Whole file already supplied.
            continue
        if first is None:
            length, whitespace = size
            prior = sum(n for n, _ in observed.values())
            prior_blank = sum(n for n, empty in observed.values() if empty)
            if not 0 <= whitespace - prior_blank <= length - prior:
                raise Closed("Inconsistent context source byte counts")
            new += length - prior
            blank += whitespace - prior_blank
            seen[identity] = None
        else:
            for index, pair in enumerate(size, first):
                if index not in observed:
                    observed[index] = pair
                    length, empty = pair
                    new += length
                    if empty:
                        blank += length
                elif observed[index] != pair:
                    raise Closed("Inconsistent context source line lengths")
    return new, blank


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
               synthesis_turn=retrieval.get("synthesis_turn") is True,
               **_sources(payload), searches=len(searches),
               searches_with_hits=sum(bool(r.get("matches")) for r in searches.values()),
               requested_files=[_path(name) for name in response.get("requested_files", [])],
               requested_searches=len(response.get("requested_searches", [])),
               edits=len(response.get("edits", [])) if response else None)
    if role in {"reviewer", "architect_accept"} and response.get("findings"):
        # Count provider observations, never report private finding text.
        counts = dict(product=0, proof=0, advisory=0)
        for finding in response["findings"]:
            if finding["severity"] == "low":
                counts["advisory"] += 1
            elif finding["kind"] in {"testing", "evidence"}:
                counts["proof"] += 1
            else:
                counts["product"] += 1
        row["review_findings"] = counts
    if "lookup_limit" in retrieval:
        reason = retrieval["lookup_limit"]
        if not isinstance(reason, str) or reason not in LOOKUP_LIMITS:
            raise Closed("Invalid context limit observation")
        row["lookup_limit"] = reason
    if "lookup_reason" in retrieval:
        reason = retrieval["lookup_reason"]
        count = row["followups_remaining"]
        if not isinstance(reason, str) or reason not in LOOKUP_REASONS or type(count) is not int or count < 1:
            raise Closed("Invalid lookup allowance observation")
        row["lookup_reason"] = reason
    if searches:
        # Never output the literal search term or treat additional locations
        # as scheduled file reads.
        row["secondary_matches"] = sum(max(0, len(r.get("matches", [])) - 1) for r in searches.values())
    if "test_correction" in retrieval:
        row["test_corrections"] = len(response.get("corrections", [])) if response else None
    incremental = retrieval.get("change_review", {}).get("incremental")
    if incremental is not None:
        paths = incremental.get("paths")
        current = incremental.get("same_head") is True
        eligible = (role in {"tester", "architect_accept"} and "added_test" not in incremental
                    if current else role == "reviewer" and "same_head" not in incremental)
        if (not eligible or not isinstance(paths, list) or not paths
                or not all(valid_path(path) for path in paths) or len(set(paths)) != len(paths)):
            raise Closed("Invalid incremental review observation")
        row["incremental_paths"] = len(paths)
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
    last = None
    for row in rows:
        key = row["role"], row["attempt"]
        new, blank = _unique_bytes(row.pop("_spans"), seen.setdefault(key, {}))
        row.update(unique_source_bytes=new, new_blank_bytes=blank)
        row["repeated_source_bytes"] = row["source_bytes"] - row["unique_source_bytes"]
        # A lookup is paid for on the requesting turn. Attribute only an
        # adjacent delivery to it, never a later retry, repair or role.
        if row["verdict"] == "need_context":
            row["lookup_result"] = None
        if (last and last["verdict"] == "need_context" and last["status"] == "recorded"
                and row["status"] in {"recorded", "saved"}
                and (last["role"], last["attempt"]) == key and row["epoch"] == last["epoch"]
                and row["turn"] == last["turn"] + 1 and row["round"] == last["round"] + 1):
            last["lookup_result"] = dict(new_bytes=new, new_blank_bytes=blank,
                                         searches_with_hits=row["searches_with_hits"])
        last = row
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
    lookups = [r["usage"] for r in rows if r["verdict"] == "need_context"]
    values = [usage[k] for usage in lookups for k in ("input_tokens", "output_tokens") if k in usage]
    partial = " (partial)" if len(values) < 2 * len(lookups) else ""
    print("All lookup tokens", str(sum(values) if values or not lookups else "-") + partial)
    observed = [r["usage"] for r in rows if r["status"] != "not_dispatched"]
    if lookups and all({"input_tokens", "output_tokens"} <= usage.keys() for usage in observed):
        total = sum(v["input_tokens"] + v["output_tokens"] for v in observed)
        if total:
            print("Lookup share of reported tokens", f"{100 * sum(values) / total:.1f}%")
    findings = [r["review_findings"] for r in rows if "review_findings" in r]
    if findings:
        print("Review findings across calls |",
              " | ".join(f"{key} {sum(row[key] for row in findings)}" for key in ("product", "proof", "advisory")))
    for reason in ("stalled", "synthesis", "overlap", "coordination", "repair_read"):
        decisions = [r for r in rows if r.get("lookup_limit") == reason
                     and (reason != "coordination" or r["followups_remaining"] == 0)]
        if decisions:
            print("Final turns due to", LOOKUP_LIMITS[reason], "| prepared", len(decisions),
                  "| ready", sum(r["verdict"] == "ready" for r in decisions),
                  "| blocked", sum(r["verdict"] == "blocked" for r in decisions))
    linked = [r["lookup_result"] for r in rows if r.get("lookup_result")]
    if linked:
        print("Observed lookup returns", len(linked), "| no new nonblank lines",
              sum(r["new_bytes"] == r["new_blank_bytes"] for r in linked),
              "| searches with hits", sum(r["searches_with_hits"] for r in linked))
    reduced = [r["compaction"] for r in rows if "compaction" in r]
    if reduced:
        print("Compacted requests", len(reduced), "| input bytes removed before label",
              sum(r["saved_bytes"] for r in reduced), "| token savings unmeasured")
    incremental = [r["incremental_paths"] for r in rows if "incremental_paths" in r]
    if incremental:
        print("Incremental reviews", len(incremental), "| narrowed paths across requests", sum(incremental))
    for reason, label in LOOKUP_REASONS.items():
        count = sum(r.get("lookup_reason") == reason and r["verdict"] == "need_context" for r in rows)
        if count:
            print("Lookup requests", count, "|", label)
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
    print("Dropped compares exact selectors. Overlapping ranges may still cover those lines.")
    if not report["calls"]:
        print("No matching model calls.")
    for row in report["calls"]:
        remaining = row["followups_remaining"]
        flags = (" | final test turn" if row["final_test_turn"] else "")
        if row["final_architect_turn"]:
            flags += " | final architect turn"
        if row["stalled"]:
            flags += " | stalled"
        if row["synthesis_turn"]:
            flags += " | synthesis turn"
        if row.get("lookup_limit"):
            flags += " | limited by " + LOOKUP_LIMITS[row["lookup_limit"]]
        print(row["role"], "| attempt", row["attempt"] or "-", "| round", row["round"],
              "|", row["status"], row["verdict"] or "-", "| bytes", row["source_bytes"],
              "| new", row["unique_source_bytes"], "| repeated", row["repeated_source_bytes"],
              "| follow-ups left", str(remaining if remaining is not None else "-") + flags)
        if row.get("lookup_reason"):
            print("   lookup allowed |", LOOKUP_REASONS[row["lookup_reason"]])
        _print_referral(row)
        if "lookup_result" in row:
            usage = row["usage"]
            tokens = (usage["input_tokens"] + usage["output_tokens"]
                      if {"input_tokens", "output_tokens"} <= usage.keys() else "-")
            result = row["lookup_result"]
            if result is None:
                print("   lookup tokens", tokens, "| no confirmed adjacent return")
            else:
                print("   lookup tokens", tokens, "| next input new bytes", result["new_bytes"],
                      "| of which blank lines", result["new_blank_bytes"],
                      "| searches with hits", result["searches_with_hits"])
        if "compaction" in row:
            compact = row["compaction"]
            print("   compacted", compact["level"], "| input bytes removed before label", compact["saved_bytes"])
        if "incremental_paths" in row:
            print("   incremental review | narrowed paths", row["incremental_paths"])
        if row["split_ranges"] or row["rejected_ranges"]:
            print("   prior ranges split", row["split_ranges"], "| rejected", row["rejected_ranges"])
        if row["searches"]:
            print("   searches with hits", row["searches_with_hits"], "of", row["searches"],
                  "| additional locations", row["secondary_matches"])
        for key in ("full", "excerpts", "omitted", "missing", "binary", "dropped",
                    "requested_files", "already_supplied"):
            paths = row[key]
            if paths:
                suffix = " ... use --json for more" if len(paths) > 12 else ""
                print("  ", key.replace("_", " "), len(paths), ascii(paths[:12]) + suffix)
        if row["requested_searches"]:
            print("   requested searches", row["requested_searches"])
        if row.get("test_corrections") is not None:
            print("   proposed test corrections", row["test_corrections"])
        elif row["role"] == "tester" and row["edits"] is not None:
            ignored = row["edits"] and row["verdict"] != "ready"
            print("   ignored test edits" if ignored else "   proposed test edits", row["edits"])
    return 0
