"""Pack overlapping reads of the same Git snapshot without widening a selector."""
from __future__ import annotations

import re

from .project_repairs import autonomous


def developer_window(policy, task, phase):
    """Keep the original lookup path for critical, owner-directed and repair turns."""
    return (phase == "developer" and autonomous(policy) and task.get("risk") in {"low", "medium"}
            and not task.get("critical") and not task.get("candidate_critical_paths")
            and not task.get("revision_hunks") and not task.get("repairs"))


def prefer_requested_windows(task, phase, retained, previous, *, planning_targets=()):
    """Do not promote a narrow follow-up back to the full file through optional retention."""
    from .git import EXCERPT
    if (phase not in {"architect", "test_design", "tester"} or not previous
            or task.get("critical") or task.get("candidate_critical_paths")
            or task.get("risk") not in {"low", "medium"}):
        return retained
    # Only replace an *already observed* full read, never a planned production
    # window, a first read, an explicit full request or a required owner seed.
    seen = previous["sources"]
    narrowed = {m[1] for query in task.get("requested_files", [])
                if (m := EXCERPT.fullmatch(query)) and seen.get(m[1], {}).get("observed_sha256")}
    # An architect needs more than the lines it just requested. The earlier
    # full edit targets carry the exact anchors for a plan. The explicit
    # window still packs first and survives if the full file will not fit.
    if phase == "architect":
        narrowed.difference_update(planning_targets)
    narrowed.difference_update(task.get("working_set", []))
    return [q for q in retained if q not in narrowed]


def _slice(query, row, first, last):
    part = row["excerpt"]
    start = part["start"]
    if (first, last) == (start, part["end"]):
        return query, row
    lines = row["content"].splitlines(keepends=True)
    name = f"{query.rsplit('#L', 1)[0]}#L{first}-L{last}"
    return name, dict(row, content="".join(lines[first - start:last - start + 1]),
                      excerpt=dict(part, start=first, end=last))


def remove_region_echoes(sources, regions, pinned, limit):
    """Keep the neighbors of a large developer edit. Its exact bytes already travel with its ID."""
    for region in regions:
        path, text = region["path"], region["content"]
        if (path in pinned or region["whole_file"] or region["new_file"]
                or not region["line_count"] or len(text.encode()) < 512):
            continue
        first = region["first_line"]
        last = first + region["line_count"] - 1
        for query, source in list(sources.items()):
            part = source.get("excerpt")
            if (not part or "content" not in source or query.rsplit("#L", 1)[0] != path
                    or not part["start"] <= first <= last <= part["end"]):
                continue
            if _slice(query, source, first, last)[1]["content"] != text:
                continue
            retained = dict(_slice(query, source, a, b) for a, b in (
                (part["start"], first - 1), (last + 1, part["end"])) if a <= b)
            if len(sources) - 1 + len(retained) <= limit and retained.keys().isdisjoint(sources):
                del sources[query]
                sources.update(retained)
            break


def _compact(sources):
    """Use actual Git line bounds, including the last line of a short file.

    Work from left to right within each blob. Trimming only prefixes keeps
    the slot count and each excerpt's line count at or below their limits.
    Preserve the priority order across files, including omissions.
    """
    ranges = []
    for query, row in sources.items():
        part = row.get("excerpt")
        if part and "content" in row:
            path = query.rsplit("#L", 1)[0]
            ranges.append((path, part["start"], -part["end"], query))
    if not ranges:
        return sources
    kept, through = {}, {}
    for path, first, negative_end, query in sorted(ranges):
        row = sources[query]
        if "content" in sources.get(path, {}):
            kept[query] = None
            continue
        first = max(first, through.get(path, 0) + 1)
        last = -negative_end
        if first > last:
            kept[query] = None
        else:
            kept[query] = _slice(query, row, first, last)
            through[path] = last
    result = {}
    for query, source in sources.items():
        value = kept.get(query, (query, source))
        if value is not None:
            name, row = value
            # A clipped range can now have the same selector as an omission.
            if name not in result or "content" in row:
                result[name] = row
    return result


def _gaps(path, part, sources, *, observed_blob=None):
    """Return only unsupplied ranges, relative to the same immutable Git blob."""
    first, last = part["start"], part["end"]
    spans = sorted((row["excerpt"]["start"], row["excerpt"]["end"])
                   for q, row in sources.items() if row.get("excerpt") and q.rsplit("#L", 1)[0] == path
                   and ("content" in row if observed_blob is None
                        else row.get("observed_sha256") and row.get("sha256") == observed_blob))
    for start, end in spans:
        if first > last:
            return
        if start > first:
            yield first, min(start - 1, last)
        first = max(first, end + 1)
    if first <= last:
        yield first, last


def blank_extension(repo, head, query, row, seen):
    """Recognize Python layout gaps only when the complete blob proves they are blank.

    Two adjacent windows can leave a pair of empty lines between them. Keep
    the requested lines in the decision turn. Do not grant additional lookups
    just for those separators. A blank inside a multiline literal is data.
    """
    from io import StringIO
    import tokenize
    from .io import digest

    path = query.rsplit("#L", 1)[0] if "excerpt" in row else query
    if not path.endswith(".py") or not row.get("sha256"):
        return False
    lines = row["content"].splitlines(keepends=True)
    part = row.get("excerpt", dict(start=1, end=len(lines)))
    gaps = list(_gaps(path, part, seen, observed_blob=row["sha256"]))
    if not gaps or gaps == [(part["start"], part["end"])]:
        return False
    unseen = {n for a, b in gaps for n in range(a, b + 1)}
    if any(lines[n - part["start"]].strip(" \t\r\n") for n in unseen):
        return False
    # Tokenizing a fragment can mistake a line of a string for whitespace.
    # Bound this local proof and keep the normal allowance on uncertainty.
    text = (repo.context(head, [path], 100_000)[path].get("content", "")
            if "excerpt" in row else row["content"])
    if not text or len(text) > 100_000 or digest(text.encode()) != row["sha256"]:
        return False
    source = StringIO(text, newline=None)
    if len(source.readlines()) != len(text.splitlines()):
        return False
    source.seek(0)
    try:
        for token in tokenize.generate_tokens(source.readline):
            if token.type == tokenize.ERRORTOKEN:
                return False
            if token.type == tokenize.NL:
                unseen.discard(token.start[0])
    except (SyntaxError, tokenize.TokenError):
        return False
    return not unseen


def _uncovered(query, part, sources):
    """An omitted window can use its existing slot for one smaller gap."""
    path = query.rsplit("#L", 1)[0]
    gaps = list(_gaps(path, part, sources))
    if "content" in sources.get(path, {}) or not gaps:
        return None
    if len(gaps) == 1 and gaps[0] != (part["start"], part["end"]):
        start, end = gaps[0]
        return f"{path}#L{start}-L{end}"
    return query


def read_windows(repo, head, paths, omitted, maximum):
    """Reclaim slots and bytes after observing which requests actually fit."""
    rows = repo.context(head, paths, maximum)
    sources = _compact(rows)
    # A full file that did not fit cannot displace a successful excerpt.
    # Retry only omitted inputs when compaction makes more room for them.
    retry = {}
    for q, row in sources.items():
        if row.get("omitted") and row.get("bytes"):
            missing = _uncovered(q, row["excerpt"], sources) if row.get("excerpt") else q
            if missing != q or sources != rows:
                retry[q] = missing
    spare = len(paths) - len(sources)
    extra = [q for q in omitted[:spare] if q not in sources]
    if retry or extra:
        remaining = maximum - sum(len(row.get("content", "").encode()) for row in sources.values())
        queries = list(dict.fromkeys([q for q in retry.values() if q] + extra))
        fetched = repo.context(head, queries, remaining) if queries else {}
        for q, missing in retry.items():
            if not missing or "content" in fetched[missing]:
                del sources[q]
        sources.update({q: row for q, row in fetched.items() if q in extra or "content" in row})
        sources = _compact(sources)
    return sources, [q for q in omitted[spare:] if q not in sources]


def named_declaration(lines, objective):
    """Navigation hint inside an already verified Python dependency."""
    terms = set(re.findall(r"\w+", objective.casefold()))
    for i, line in enumerate(lines):
        match = re.match(r"^(?:async )?(?:def|class) (\w+)\b", line)
        if match and match[1].casefold() in terms:
            return i
    return None


def complementary_excerpt(query, row, sources, *, objective=None):
    """Include a recent dependency only where its lines are still absent."""
    if "excerpt" not in row:
        if not any(r.get("excerpt") and q.rsplit("#L", 1)[0] == query for q, r in sources.items()):
            return query, row
        # A search can supply a few incidental lines of the very module
        # containing the requested API. Retain the unseen declaration window
        # without resending the hit or expanding an explicit partial request.
        if objective and query.endswith(".py"):
            from .git import EXCERPT_LINES
            lines = row["content"].splitlines(keepends=True)
            index = named_declaration(lines, objective)
            if index is not None:
                part = dict(start=1, end=len(lines), total_lines=len(lines))
                for first, last in _gaps(query, part, sources):
                    if first <= index + 1 <= last and last - first < EXCERPT_LINES:
                        return _slice(query, dict(row, excerpt=part), first, last)
        return None
    gaps = list(_gaps(query.rsplit("#L", 1)[0], row["excerpt"], sources))
    return _slice(query, row, *gaps[0]) if len(gaps) == 1 else None


def supplied(query, sources):
    """Recognize requests covered by multiple deduplicated selectors."""
    from .git import EXCERPT
    if sources.get(query, {}).get("content"):
        return True
    match = EXCERPT.fullmatch(query)
    if not match:
        return False
    path, first, last = match.groups()
    if sources.get(path, {}).get("content"):
        return True
    part = {"start": int(first), "end": int(last)}
    return not any(_gaps(path, part, sources))


def synthesis_ready(task, previous, sources):
    """Finish an overlapping developer lookup with the requested evidence in hand.

    Only close a chain that has delivered a single small, complete dependency
    alongside previously observed files. A new search, partial implementation
    or an unresolved selector can still require another read.
    """
    activity = task.get("context_activity", [])
    requests = task.get("requested_files", [])
    if (len(activity) < 2 or any(event["kind"] != "need_context" for event in activity[-2:])
            or activity[-1].get("searches") or activity[-1].get("facts")
            or not requests or not all(supplied(q, sources) for q in requests)):
        return False
    paths = {q.rsplit("#L", 1)[0] for q in requests}
    seen = previous["sources"]
    prior_paths = {q.rsplit("#L", 1)[0] for q, record in seen.items() if record.get("observed_sha256")}
    added = set()
    fresh = total = 0
    for query, row in sources.items():
        if not row.get("content") or not row.get("sha256"):
            return False
        path = query.rsplit("#L", 1)[0] if "excerpt" in row else query
        if path not in paths:
            continue
        total += len(row["content"].encode())
        if seen.get(path, {}).get("observed_sha256") == row["sha256"]:
            continue
        lines = row["content"].splitlines(keepends=True)
        part = row.get("excerpt", dict(start=1, end=len(lines), total_lines=len(lines)))
        for start, end in _gaps(path, part, seen, observed_blob=row["sha256"]):
            # A small delta in an already seen file may complete a previously
            # unknown declaration or string. Never infer that it is trivial.
            if path in prior_paths or part["start"] != 1 or part["end"] != part["total_lines"]:
                return False
            added.add(path)
            fresh += sum(len(line.encode()) for line in lines[start - 1:end])
    return len(paths) >= 3 and len(added) == 1 and 0 < fresh <= 2_000 and 10 * fresh <= total
