"""Share long added lines with the exact source already present in this request."""
from __future__ import annotations

import re

from control_plane_core import fingerprint

from .io import canonical, digest


_HUNK = re.compile(r"@@ -[0-9]+(?:,[0-9]+)? \+([0-9]{1,10})(?:,[0-9]+)? @@")
_AMBIGUOUS = re.compile(r"[\r\v\f\x1c-\x1e\x85\u2028\u2029]")


def _reference(sources, path, first, additions):
    """Only substitute a visible contiguous slice that reproduces every added byte."""
    for query in sorted(sources):
        source = sources[query]
        part = source.get("excerpt")
        start = part["start"] if part else 1
        if (query.rsplit("#L", 1)[0] if part else query) != path or first < start:
            continue
        text = source.get("content")
        if (not text or not source.get("sha256") or _AMBIGUOUS.search(text)
                or any(source.get(k) for k in ("truncated", "missing", "omitted", "binary"))):
            continue
        if not part and source["sha256"] != digest(text.encode()):
            continue
        offset = first - start
        lines = text.splitlines(keepends=True)
        if part and start + len(lines) - 1 != part["end"]:
            continue
        if ["+" + line for line in lines[offset:offset + len(additions)]] == additions:
            return dict(source=query, added_lines=[first, first + len(additions) - 1])


def _region_reference(regions, head, path, first, additions):
    """Resolve an addition inside a single, current editable region."""
    for region in regions:
        if region["path"] != path or first < region["first_line"]:
            continue
        text = region["content"]
        start = region["first_line"] - 1
        end = start + region["line_count"]
        offset = first - 1 - start
        lines = text.splitlines(keepends=True)
        if (_AMBIGUOUS.search(text) or len(lines) != region["line_count"]
                or fingerprint(["regions/v1", head, path, start, end, text])[:16] != region["id"]):
            continue
        if ["+" + line for line in lines[offset:offset + len(additions)]] == additions:
            return dict(editable_region=region["id"], added_lines=[first, first + len(additions) - 1])


def share_additions(task, payload):
    """Encode only duplicated additions. Leave all context and deletions literal.

    The private Git patch and its hash are never changed. This representation
    is only for a provider, after frozen tests and source delivery are checked.
    No lookup, earlier memory or other role is needed to reconstruct the diff.
    """
    retrieval = payload["retrieval"]
    review = retrieval.get("change_review", {})
    patch = review.get("modified_patch", "")
    if (len(patch) < 800 or review.get("truncated") is not False
            or review.get("head") != task.get("head") or review.get("base") != task.get("base")
            or review.get("patch_sha256") != digest(patch.encode()) or _AMBIGUOUS.search(patch)):
        return
    files = set(review.get("modified_originals", []))
    regions = retrieval.get("editable_regions", []) if payload["phase"] == "developer" else []
    if len({r["id"] for r in regions}) != len(regions):
        return
    lines = patch.splitlines(keepends=True)
    parts = []
    path = first = None
    left = i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("diff --git "):
            path = first = None
        elif first is None and line.startswith("+++ b/"):
            path = line[6:].removesuffix("\n")
        elif line.startswith("@@"):
            match = _HUNK.match(line)
            if not match or path not in files:
                return
            first = int(match[1])
        elif first is not None and line.startswith(" "):
            first += 1
        elif first is not None and line.startswith("+"):
            end = i + 1
            while end < len(lines) and lines[end].startswith("+"):
                end += 1
            if sum(map(len, lines[i:end])) >= 400:
                ref = (_region_reference(regions, task["head"], path, first, lines[i:end]) if regions
                       else _reference(payload["sources"], path, first, lines[i:end]))
                if ref:
                    parts.extend(("".join(lines[left:i]), ref))
                    left = end
            first += end - i
            i = end
            continue
        i += 1
    if not parts:
        return
    parts.append("".join(lines[left:]))
    encoding = (
        "Concatenate literal diff strings and source additions in order. Each object adds the indicated "
        "inclusive file lines from sources[source], numbered from 1, each prefixed with '+'.")
    if regions:
        encoding = ("Concatenate strings and additions in order. For each object find editable_regions by "
                    "id=editable_region. Take inclusive added_lines in file coordinates (content starts at "
                    "first_line), prefix each line with '+'.")
    view = dict(review, patch_parts=parts, patch_encoding=encoding)
    del view["modified_patch"]
    if len(canonical(view)) + 256 < len(canonical(review)):
        retrieval["change_review"] = view
