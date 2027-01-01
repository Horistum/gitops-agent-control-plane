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


def prompt_view(payload):
    """Project a checkpoint for direct Codex only. Receipts retain every original hash.

    All delivered sources, edit anchors and evidence travel intact. Historical
    request hashes, byte counts and per-excerpt digests serve the controller,
    not a role deciding what to read at the same revision.
    """
    from .prompts import PROJECT_PROFILE

    retrieval = payload.get("retrieval", {})
    if retrieval.get("codex_profile") != PROJECT_PROFILE or retrieval.get("memory_index") != "v1":
        return payload
    memory = payload["memory"]
    notes = [{k: entry[k] for k in ("phase", "summary", "source_paths") if k in entry}
             for entry in memory["entries"]]
    history = {}
    for query, row in memory["sources"].items():
        fallback = "previously read" if row.get("observed_sha256") else "unknown"
        history[query] = next((k for k in ("missing", "omitted", "binary", "truncated") if row.get(k)), fallback)
    return dict(payload, memory=dict(entries=notes, prior_sources=history))
