"""Fair, revision-local source selection for the investigation sessions."""
from functools import cache

from agent_runtime.io import Closed, canonical


def _size(value):
    return len(canonical(value))


def _omission(row):
    if "content" not in row:
        return row
    metadata = row.copy()
    content = metadata.pop("content")
    return dict(metadata, omitted=True, bytes=len(content.encode()))


def _prefix(query, row, limit, read):
    """Fit complete lines in memory, retaining the original blob digest."""
    if "content" not in row:
        if not row.get("omitted"):
            return None
        # Fetch a bounded window when the original request exceeded the read cap.
        if "excerpt" not in row:
            query += "#L1-L400"
            if len(query) > 4096:
                return None
            row = read(query)
        if row.get("omitted") and "excerpt" in row:
            # Very long lines can overflow even a 400-line read. Make one
            # smaller request based on the observed byte count.
            span = row["excerpt"]
            start = span["start"]
            count = span["end"] - start + 1
            if count > 1:
                n = max(1, min(count - 1, count * limit // row["bytes"]))
                path = query.rsplit("#L", 1)[0]
                row = read(f"{path}#L{start}-L{start + n - 1}")
        if "content" not in row:
            return None
    lines = row["content"].splitlines(keepends=True)
    excerpt = row.get("excerpt", {})
    path = query.rsplit("#L", 1)[0] if excerpt else query
    start = excerpt.get("start", 1)
    total = excerpt.get("total_lines", len(lines))
    low, high, best = 1, min(400, len(lines)), None
    while low <= high:
        count = (low + high) // 2
        end = start + count - 1
        key = f"{path}#L{start}-L{end}"
        info = dict(sha256=row["sha256"], content="".join(lines[:count]),
                    excerpt=dict(start=start, end=end, total_lines=total))
        if len(key) <= 4096 and _size({key: info}) - 1 <= limit:
            best = key, info
            low = count + 1
        else:
            high = count - 1
    return best


def select_sources(index, queries, terms, *, max_bytes=16000, seen=()):
    """Prioritize fresh requests, then search excerpts, then repeated reads."""
    # Validate the entire batch with the index's public request grammar, without
    # reading blobs. Individual reads below are independent of request order.
    index.context(queries, max_bytes=2)
    seen = set(seen)
    ordered = sorted(dict.fromkeys(queries), key=seen.__contains__)
    sources = {q: {"omitted": True} for q in ordered}
    bundle = {"sources": sources, "matches": {}}

    def free():
        return max_bytes - _size(bundle)

    if type(max_bytes) is not int or free() < 0:
        raise Closed("Source budget cannot represent all requested keys")

    @cache
    def read(query):
        return index.context([query], max_bytes=max(128000, max_bytes))[query]

    def annotate(group):
        for query in group:
            marker = _omission(read(query))
            if _size(marker) - _size(sources[query]) <= free():
                sources[query] = marker

    def cost(query):
        return _size(read(query)) - _size(sources[query])

    fresh = [q for q in ordered if q not in seen]
    repeated = [q for q in ordered if q in seen]
    annotate(fresh)
    # Keep all fresh reads intact when they fit together.
    slack = free() - sum(cost(q) for q in fresh)
    search_space = free() if slack < 0 else min(free(), slack)
    limit = min(5000, max(2, max_bytes // 4), search_space + 2)
    matches = {} if terms in ([], ()) else index.search(terms, max_bytes=limit)
    bundle["matches"] = matches
    hits = {g["matches"][0]["excerpt"]: g["matches"][0]["path"]
            for g in matches.values() if g["matches"]}

    def pack(group, *, include_search=False):
        # Grant small requests in full first and split their unused bytes among
        # larger requests. The output retains the original order within a tier.
        pending = {q: None for q in group if not (read(q).get("missing") or read(q).get("binary"))}
        for q in sorted(pending, key=cost):
            if "content" in read(q) and cost(q) <= free() // len(pending):
                sources[q] = read(q)
                del pending[q]
        windows = {}
        for q in pending:
            related = [key for key, path in hits.items() if path == q and key not in sources]
            windows.update(dict.fromkeys(related or [q]))
        if include_search:
            windows.update(dict.fromkeys(key for key, path in hits.items()
                                         if key not in sources and path not in sources))
        for i, key in enumerate(windows):
            share = free() // (len(windows) - i)
            row = read(key)
            if key not in sources and "content" in row and _size({key: row}) - 1 <= share:
                sources[key] = row
            else:
                part = _prefix(key, row, share, read)
                if part and part[0] not in sources:
                    sources[part[0]] = part[1]

    pack(fresh, include_search=True)
    annotate(repeated)
    pack(repeated)
    return bundle


def pack_supplement(index, queries, max_bytes):
    """Pack previously omitted requests in their given order, without search."""
    return select_sources(index, queries, (), max_bytes=max_bytes)
