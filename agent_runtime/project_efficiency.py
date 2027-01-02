"""Decide whether another project read can improve on a delivered set of Git lines."""
from __future__ import annotations

from .context import observed_lines
from .project_windows import supplied


def _seen(query, row, prior):
    path = query.rsplit("#L", 1)[0] if "excerpt" in row else query
    part = row.get("excerpt") or dict(start=1, end=len(row["content"].splitlines()))
    return observed_lines(prior, path, row["sha256"], part["start"], part["end"])


def converged(task, previous, sources):
    """Recognize repeated direct dependencies disguised by small new search hits.

    A single new line in an explicit request is enough to keep investigating.
    Count a hit only when all its alternatives are visible. Never infer that
    missing, rejected, or undispatched reads prove convergence.
    """
    activity = task.get("context_activity", [])
    if len(activity) < 3 or any(r["kind"] != "need_context" for r in activity[-3:]):
        return False
    last = activity[-1]
    direct = last.get("direct_count", 0)
    requested = task.get("requested_files", [])
    if (direct < 2 or direct > len(requested) or last.get("rejected") or last.get("facts")
            or any(not r.get("content") or not r.get("sha256") or r.get("truncated")
                   or r.get("missing") or r.get("omitted") or r.get("binary") for r in sources.values())
            or not all(supplied(q, sources) for q in requested)):
        return False
    searches = task.get("search_results", {})
    if not searches or len(searches) != last.get("searches"):
        return False
    if any(not result["matches"] or any(not supplied(hit["excerpt"], sources)
                                        for hit in result["matches"]) for result in searches.values()):
        return False
    # Compare delivered lines, including a split / clipped original selector.
    # Treat a merged search hit in a directly requested file as direct too.
    paths = {q.rsplit("#L", 1)[0] for q in requested[:direct]}
    if len(paths) < 2:
        return False
    selected = paths | {q.rsplit("#L", 1)[0] for q in requested[direct:]}
    prior = {q: r for q, r in previous["sources"].items() if not r.get("truncated")}
    repeated = additions = 0
    for query, row in sources.items():
        path = query.rsplit("#L", 1)[0]
        if path not in selected:
            continue  # Unrelated automatic seeds are not progress on this request.
        size = len(row["content"].encode())
        if _seen(query, row, prior):
            if path in paths:
                repeated += size
        elif path in paths:
            return False
        else:
            additions += size
    return additions <= 2_000 and repeated >= max(1, 10 * additions)


def _index_memory(payload):
    memory = payload["memory"]
    notes = [{k: entry[k] for k in ("phase", "summary", "source_paths") if k in entry}
             for entry in memory["entries"]]
    history = {}
    for query, row in memory["sources"].items():
        fallback = "previously read" if row.get("observed_sha256") else "unknown"
        history[query] = next((k for k in ("missing", "omitted", "binary", "truncated") if row.get(k)), fallback)
    return dict(payload, memory=dict(entries=notes, prior_sources=history))


def _index_evidence(payload, check):
    """Reuse exact test IDs already visible in this same prompt.

    Only structured observation fields are eligible. Never rewrite diagnostics,
    test bodies, evidence hashes, bindings or author-provided strings.
    """
    from .io import canonical

    task = payload["task"]
    baseline = task.get("independent_baseline", {})
    junit = baseline.get("junit", {})
    if not junit:
        return payload
    proposal = task.get("proposed_tests", {})
    bindings = proposal.get("bindings", {})
    tester = payload["phase"] == "tester"
    if tester:
        if not check.get("supplement"):
            return payload
        rows = [dict(row, ref=f"B{index}") for index, row in enumerate(bindings.get("sample", []), 1)]
    else:
        rows = check.get("observed", [])
    refs = {row["test_id"]: row["ref"] for row in rows}
    aliases = set(refs.values())
    if not refs or len(refs) != len(rows) or len(aliases) != len(rows):
        return payload

    def shorten(ids):
        return [refs.get(name, name) for name in ids]

    observed = dict(junit)
    if "failed_identities" in junit:
        group = junit["failed_identities"]
        if not aliases.isdisjoint(group["sample"]):
            return payload
        observed["failed_identities"] = dict(group, sample=shorten(group["sample"]))
    if "details" in junit:
        details = junit["details"]
        if any(row["id"] in aliases for row in details["sample"]):
            return payload
        observed["details"] = dict(details, sample=[
            dict(row, id=refs.get(row["id"], row["id"])) for row in details["sample"]])
    updated = dict(task, independent_baseline=dict(baseline, junit=observed))
    data = dict(check)
    if tester:
        updated["proposed_tests"] = dict(proposal, bindings=dict(bindings, sample=rows))
        data["test_refs"] = "Input-only B aliases in baseline observations use proposed_tests.bindings.sample."
    else:
        data["test_refs"] = "P references in baseline observations and reproductions use observed."
        if "reproduced" in check:
            row = check["reproduced"]
            data["reproduced"] = dict(row, failed=shorten(row["failed"]))
        if "earlier_reproductions" in check:
            data["earlier_reproductions"] = [
                dict(row, failed=shorten(row["failed"])) for row in check["earlier_reproductions"]]
    if len(canonical([updated, data])) + 128 >= len(canonical([task, check])):
        return payload
    return dict(payload, task=updated, retrieval=dict(payload["retrieval"], independent_checks=data))


def _index_cases(payload, check):
    """Keep distinct instructions and every example. Suppress only entire repeated lines."""
    examples = {row[key] for case in check["cases"] for row in (case, *case.get("also_reproduce", []))
                for key in ("description", "guard_evidence", "gap_evidence") if key in row}
    lines = [line for line in check["supplement"].split("\n") if line not in examples]
    summary = "\n".join(lines) or "Address every case."
    if len(summary) >= len(check["supplement"]):
        return payload
    return dict(payload, retrieval=dict(payload["retrieval"], independent_checks=dict(check, supplement=summary)))


def prompt_view(payload):
    """Project direct Codex inputs only. Receipts retain every original hash."""
    from .prompts import PROJECT_PROFILE

    retrieval = payload.get("retrieval", {})
    if retrieval.get("codex_profile") != PROJECT_PROFILE:
        return payload
    if "lookup_reason" in retrieval:
        # Keep cost diagnostics on the private receipt, outside the provider input.
        payload = dict(payload, retrieval={k: v for k, v in retrieval.items() if k != "lookup_reason"})
    if retrieval.get("memory_index") == "v1":
        payload = _index_memory(payload)
    check = retrieval.get("independent_checks", {})
    if (payload.get("task") and payload["phase"] in {"tester", "reviewer", "architect_accept"}
            and all(check.get(key) == "v1" for key in ("evidence_review", "delivery_economy", "coordinated_review"))):
        if payload["phase"] == "tester" and check.get("cases") and check.get("supplement"):
            payload = _index_cases(payload, check)
            check = payload["retrieval"]["independent_checks"]
        return _index_evidence(payload, check)
    return payload
