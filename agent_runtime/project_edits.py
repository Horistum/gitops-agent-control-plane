"""Plan minimal source regions and assemble edits from immutable Git blobs.

The architect identifies existing text, never assigns offsets or write rights.
A developer can only name controller-issued regions from the current revision.
"""
from __future__ import annotations

from collections import defaultdict

from control_plane_core import fingerprint

from .git import RejectedEdit
from .io import Closed, digest
from .project_restore import line_hunks


def scoped_provider(policy):
    reasoning = policy["reasoning"]
    return ("worker" not in reasoning and
            (reasoning["kind"] == "codex" or reasoning.get("protocol") == 2))


def _source(repo, head, path):
    raw = repo.read(head, path)
    if raw is None:
        return None
    if b"\0" in raw:
        raise Closed("Planned edits require text sources.")
    try:
        return raw.decode()
    except UnicodeDecodeError:
        raise Closed("Planned edits require UTF-8 sources.") from None


def _locate(path, text, original):
    if not text:
        if original:
            raise Closed(f"Use an empty anchor for a missing or empty file: {path}")
        return 0, 0
    # Copy-pasting a final newline is optional. No stripping indentation,
    # whitespace folding, substring matching or fuzzy patch application.
    wanted = original.splitlines()
    if (not original.strip() and original != text) or not 1 <= len(wanted) <= 40:
        raise Closed(f"Expected a nonblank anchor with 1 to 40 complete lines: {path}")
    values = text.splitlines()
    matches = [i for i, line in enumerate(values)
               if line == wanted[0] and values[i:i + len(wanted)] == wanted]
    if len(matches) != 1:
        raise Closed(f"Anchor must match exactly once. Include adjacent original lines: {path}")
    start, = matches
    return start, start + len(wanted)


def bind_regions(repo, task, output, *, maximum=None):
    """Call only after validating the exact working set against owner policy."""
    working = set(output["working_set"])
    anchors = output["anchors"]
    if {a["path"] for a in anchors} != working or len(working) > 32:
        raise Closed("Every working file needs its own planned edit region.")
    if sum(len(a["original"].encode()) for a in anchors) > 48_000:
        raise Closed("Planned source regions exceed 48000 bytes.")
    regions = []
    observed = task["memory"]["architect"]["sources"]
    for path in sorted(working):
        text = _source(repo, task["head"], path)
        source_hash = digest(text.encode()) if text is not None else None
        spans = sorted(_locate(path, text, a["original"]) for a in anchors if a["path"] == path)
        if maximum is not None and text:
            lines = text.splitlines(keepends=True)
            writable = sum(len("".join(lines[a:b]).encode()) for a, b in spans)
            if len(text.encode()) - writable > maximum:
                raise Closed(f"Even unchanged lines exceed the {maximum}-byte commit budget: {path}",
                             code="EDIT_SIZE_LIMIT")
        previous = -1
        for start, end in spans:
            if start < previous or start == end == previous:
                raise Closed(f"Overlapping or duplicate planned anchors: {path}")
            if text is not None and not any(
                    "observed_sha256" in row and row.get("sha256") == source_hash and
                    (name == path or (row.get("excerpt") and name.rsplit("#L", 1)[0] == path
                     and row["excerpt"]["start"] <= start + 1 and end <= row["excerpt"]["end"]))
                    for name, row in observed.items()):
                raise Closed(f"Read the planned original lines before selecting them: {path}")
            if start == previous:
                regions[-1]["end"] = end
            else:
                regions.append(dict(path=path, start=start, end=end))
            previous = end
    return {"head": task["head"], "spans": regions}


def _inside(start, end, outer_start, outer_end):
    # A zero-length operation inserts at a boundary, including the end of a
    # selected region. It cannot consume either neighboring line.
    return outer_start <= start <= end <= outer_end


def _project(repo, task):
    """Only controller-applied operations move a boundary. Never guess from a diff."""
    plan = task.get("current_regions") or task.get("edit_regions")
    if not plan:
        raise Closed("No planned source regions. Replan before requesting edits.")
    if task["head"] != plan["head"]:
        # Independent tests may have advanced the head without touching production.
        for path in task["working_set"]:
            if repo.read(plan["head"], path) != repo.read(task["head"], path):
                raise RejectedEdit(path, "recorded source revision")
    return plan["spans"]


def moved_regions(spans, operations):
    """Apply exact line deltas in pre-edit coordinates, including deletions."""
    remaining = list(operations)
    delta = defaultdict(int)
    result = []
    for span in spans:
        path, start, end = span["path"], span["start"], span["end"]
        current = start + delta[path]
        for op in list(remaining):
            name, left, right, length = op
            if name == path and _inside(left, right, start, end):
                delta[path] += length - (right - left)
                remaining.remove(op)
        result.append(dict(path=path, start=current, end=end + delta[path]))
    if remaining:
        raise RejectedEdit(remaining[0][0], "planned source regions")
    return result


def active_regions(repo, task):
    planned = _project(repo, task)
    selected = task.get("revision_hunks")
    if not selected:
        return planned
    result = []
    for hunk in selected:
        path, start, end = hunk["path"], hunk["new_start"], hunk["new_end"]
        if not any(s["path"] == path and _inside(start, end, s["start"], s["end"]) for s in planned):
            raise RejectedEdit(path, "selected correction within the plan")
        result.append(dict(path=path, start=start, end=end))
    return result


def region_sources(spans):
    """Supply neighboring code once. Leave the normal explicit retrieval path open."""
    windows = []
    for row in spans:
        left, right = max(1, row["start"] - 10), row["end"] + 10
        path = row["path"]
        if right - left >= 400:
            continue
        if windows and windows[-1][0] == path and left <= windows[-1][2] + 1 and right - windows[-1][1] < 400:
            windows[-1][2] = max(right, windows[-1][2])
        else:
            windows.append([path, left, right])
    return [f"{path}#L{start}-L{end}" for path, start, end in windows]


def edit_context_for(engine, phase, retained, maximum):
    task = engine.task
    extra = {}
    if phase == "developer" and task.get("revision_hunks"):
        extra["owner_selected_hunks"] = task["revision_hunks"]
    if not scoped_provider(engine.policy):
        return extra, retained, maximum
    if phase in ("architect", "developer"):
        extra["edit_protocol"] = "regions/v1"
    if phase == "developer" or (phase == "test_design" and task.get("edit_regions")):
        spans = active_regions(engine.repo, task)
        if phase == "developer":
            regions = editable_regions(engine.repo, task, spans, maximum)
            extra["editable_regions"] = regions
            maximum -= sum(len(row["content"].encode()) for row in regions)
        # Additional explicit reads still take precedence over speculative excerpts.
        retained = region_sources(spans) + (retained if phase == "test_design" else [])
    return extra, retained, maximum


def editable_regions(repo, task, spans, maximum):
    rows = []
    size = 0
    for path in sorted({s["path"] for s in spans}):
        text = _source(repo, task["head"], path)
        lines = (text or "").splitlines(keepends=True)
        for span in spans:
            if span["path"] != path:
                continue
            start, end = span["start"], span["end"]
            content = "".join(lines[start:end])
            size += len(content.encode())
            if not 0 <= start <= end <= len(lines) or size > maximum:
                raise Closed("Editable source regions exceed the context or current line bounds.")
            key = fingerprint(["regions/v1", task["head"], path, start, end, content])[:16]
            rows.append(dict(id=key, path=path, first_line=start + 1, line_count=end - start,
                             content=content, new_file=text is None, whole_file=(start == 0 and end == len(lines))))
    if not rows or len({r["id"] for r in rows}) != len(rows):
        raise Closed("Expected distinct editable source regions.")
    return rows


def materialize(repo, task, replacements, limits):
    """Only controller-owned slices can change. Return native Git edits for the existing gate."""
    regions = editable_regions(repo, task, active_regions(repo, task), limits["context_bytes"])
    available = {r["id"]: r for r in regions}
    grouped = defaultdict(list)
    if not replacements or sum(len(r["content"].encode()) for r in replacements) > limits["edit_bytes"]:
        raise Closed("Submit at least one changed region within the edit budget.")
    for replacement in replacements:
        row = available.pop(replacement["id"], None)
        if row is None:
            raise Closed("Unknown, stale or repeated region ID. Use only the current editable_regions.")
        if replacement["delete_file"] and (replacement["content"] or not row["whole_file"] or row["new_file"]):
            raise Closed("File deletion requires an entire existing file in scope and empty content.")
        if not replacement["delete_file"] and not row["new_file"] and replacement["content"] == row["content"]:
            raise Closed("Omit unchanged regions from the proposal.")
        grouped[row["path"]].append((row, replacement))
    edits, operations = [], []
    for path, parts in sorted(grouped.items()):
        text = _source(repo, task["head"], path)
        lines = (text or "").splitlines(keepends=True)
        for row, replacement in sorted(parts, key=lambda pair: pair[0]["first_line"], reverse=True):
            start = row["first_line"] - 1
            end = start + row["line_count"]
            content = replacement["content"]
            if end < len(lines) and content and not content.endswith("\n"):
                raise Closed("Keep the newline before unchanged neighboring lines.")
            if start == end and content and start and not lines[start - 1].endswith(("\r", "\n")):
                raise Closed("Insertion would join a line outside the selected source region.")
            operations.append((path, start, end, len(content.splitlines())))
            lines[start:end] = [content]
        edits.append(dict(path=path, delete=any(r["delete_file"] for _, r in parts),
                          expected_sha256="" if text is None else digest(text.encode()), content="".join(lines)))
    return edits, operations


def check_revision(repo, task, edits):
    """Apply the same owner-selected boundaries to legacy whole-file adapters."""
    selected = task.get("revision_hunks")
    if not selected:
        return []
    operations = []
    for edit in edits:
        path = edit["path"]
        old = _source(repo, task["head"], path)
        new = None if edit["delete"] else edit["content"]
        for hunk in line_hunks(path, old, new):
            if not any(s["path"] == path and _inside(hunk.old_start, hunk.old_end, s["new_start"], s["new_end"])
                       for s in selected):
                raise RejectedEdit(path, "owner-selected correction")
            operations.append((path, hunk.old_start, hunk.old_end, hunk.new_end - hunk.new_start))
    return operations


def prepare_changes(repo, task, output, limits):
    """Map both the plan and an optional narrower owner grant before the commit effect."""
    plan = _project(repo, task) if "edit_regions" in task else None
    if "replacements" in output:
        edits, ops = materialize(repo, task, output["replacements"], limits)
    else:
        edits = output["edits"]
        if plan is not None:
            if not output.get("restored"):
                raise Closed("Planned edits must use region IDs.")
            ops = [(h["path"], h["new_start"], h["new_end"], h["old_end"] - h["old_start"])
                   for h in output["restored"]]
        else:
            ops = check_revision(repo, task, edits)
    updated = moved_regions(plan, ops) if plan is not None else None
    selected = task.get("revision_hunks")
    if selected:
        scope = [dict(path=h["path"], start=h["new_start"], end=h["new_end"]) for h in selected]
        selected = [dict(h, new_start=s["start"], new_end=s["end"])
                    for h, s in zip(selected, moved_regions(scope, ops))]
    return edits, updated, selected
