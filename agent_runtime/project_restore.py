"""Owner-selectable, exact line changes between immutable production snapshots."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher

from control_plane_core import fingerprint

from .git import GitRepository
from .io import Closed, digest
from .paths import edit_scope


@dataclass(frozen=True)
class Hunk:
    """Zero-based half-open spans. Empty spans denote insertion boundaries."""
    id: str
    path: str
    old_start: int
    old_end: int
    new_start: int
    new_end: int
    before: str
    after: str

    def scope(self):
        return {key: getattr(self, key) for key in
                ("id", "path", "old_start", "old_end", "new_start", "new_end")}


def line_hunks(path, old, new, *, base="", head="", offsets=(0, 0)):
    """Use literal source lines. Never interpret patch headers, offsets or paths from text."""
    if old == new:
        return []
    a, b = (s or "" for s in (old, new))
    if "\0" in a or "\0" in b:
        raise Closed("Hunk selection requires UTF-8 text without NUL bytes.")
    left, right = a.splitlines(keepends=True), b.splitlines(keepends=True)
    identity = [base, head, path, digest(a.encode()) if old is not None else None,
                digest(b.encode()) if new is not None else None]
    start = 0
    if old is None or new is None:  # Include creation or removal of an empty file.
        changes = [("replace", 0, len(left), 0, len(right))]
    else:
        # Restrict the matcher to the changed middle. Refuse pathological
        # repeated blocks rather than widening a selection to a whole file.
        l_end, r_end = len(left), len(right)
        while start < min(l_end, r_end) and left[start] == right[start]:
            start += 1
        while start < min(l_end, r_end) and left[l_end - 1] == right[r_end - 1]:
            l_end -= 1
            r_end -= 1
        left, right = left[start:l_end], right[start:r_end]
        counts = Counter(left)
        if sum(counts[line] for line in right) > 5_000_000:
            raise Closed("Too many repeated lines for reliable hunk selection.")
        changes = SequenceMatcher(None, left, right, autojunk=False).get_opcodes()
    a_start, b_start = offsets[0] + start, offsets[1] + start
    return [Hunk(fingerprint([identity, a_start + i, a_start + j, b_start + k, b_start + end])[:16],
                 path, a_start + i, a_start + j, b_start + k, b_start + end,
                 "".join(left[i:j]), "".join(right[k:end]))
            for tag, i, j, k, end in changes if tag != "equal"]


def _read(repo, revision, path):
    data = repo.read(revision, path)
    if data is None:
        return None
    try:
        return data.decode()
    except UnicodeDecodeError:
        raise Closed("Hunk selection requires UTF-8 source files.") from None


def source_hunks(repo, task):
    if not task or not task.get("working_set"):
        return []
    base, head = task["base"], task["head"]
    paths = set(task["working_set"]).intersection(repo.changed(base, head))
    plan = task.get("edit_regions", {})
    current = task.get("current_regions", {})
    result = []
    for path in sorted(paths):
        old, new = _read(repo, base, path), _read(repo, head, path)
        if old is None or new is None or plan.get("head") != base or not current:
            result.extend(line_hunks(path, old, new, base=base, head=head))
            continue
        # Match inside original regions. Identical neighboring lines must not
        # shift a selectable change into a previously untouched part of the file.
        left, right = old.splitlines(True), new.splitlines(True)
        i = j = 0
        for a, b in zip(plan["spans"], current["spans"], strict=True):
            if a["path"] != path:
                continue
            if b["path"] != path or left[i:a["start"]] != right[j:b["start"]]:
                raise Closed("Unexplained change outside planned source regions.")
            i, j = a["end"], b["end"]
            result.extend(line_hunks(path, "".join(left[a["start"]:i]), "".join(right[b["start"]:j]),
                                     base=base, head=head, offsets=(a["start"], b["start"])))
        if left[i:] != right[j:]:
            raise Closed("Unexplained change outside planned source regions.")
    return result


def _display(hunks, *, full):
    from .terminal_review import _escape
    for hunk in hunks:
        print(hunk.id, _escape(hunk.path),
              f"base {hunk.old_start + 1},{hunk.old_end - hunk.old_start}",
              f"candidate {hunk.new_start + 1},{hunk.new_end - hunk.new_start}")
        if full:
            for label, content in (("candidate", hunk.after), ("base", hunk.before)):
                print("  |", label, _escape(content))


def show_hunks(repo, task):
    hunks = source_hunks(repo, task)
    if hunks:
        print("Source hunks | first line,count | agentctl restore --hunk ID")
        _display(hunks, full=False)
    else:
        print("No selectable source changes.")


def select(repo, state, ids, *, restoring):
    """Derive both preview and locked intent from the same immutable Git inputs."""
    task = state["task"]
    if (not isinstance(ids, (list, tuple)) or not 1 <= len(ids) <= 128
            or not all(isinstance(key, str) for key in ids) or len(set(ids)) != len(ids)):
        raise Closed("Select 1 to 128 distinct source hunk IDs.")
    available = source_hunks(repo, task)
    keys = set(ids)
    selected = [h for h in available if h.id in keys]
    if len(selected) != len(keys) or {h.id for h in selected} != keys:
        raise Closed("Unknown, stale or ambiguous hunk. List current IDs with agentctl restore.")
    if not restoring:
        return selected, []
    if len(selected) == len(available):
        raise Closed("This removes all source changes. Use agentctl revise, replan or cancel instead.")
    base, head = task["base"], task["head"]
    modes = repo.tree(base)
    edits = []
    for path in sorted({h.path for h in selected}):
        current = _read(repo, head, path)
        if current is None and modes[path][0] != "100644":
            raise Closed("Cannot restore a removed executable without changing its mode.")
        lines = (current or "").splitlines(keepends=True)
        for hunk in reversed(selected):
            if hunk.path == path:
                lines[hunk.new_start:hunk.new_end] = [hunk.before]
        edits.append({"path": path, "delete": path not in modes, "content": "".join(lines),
                      "expected_sha256": digest(current.encode()) if current is not None else ""})
    policy = state["policy"]
    repo.validate_edits(head, edits, **edit_scope(policy, tester=False),
                        working_set=task["working_set"], maximum=policy["limits"]["edit_bytes"])
    return selected, edits


def restore(root, ids=None):
    """List current changes or ask for one deterministic correction."""
    from .project_revision import _request
    from .service import RunService
    from .terminal_review import _snapshot

    if not ids:
        store, _ = _snapshot(RunService(root))
        show_hunks(GitRepository(store.root / "product.git", store.state["policy"]["base_branch"]),
                   store.state.get("task"))
        return 0
    return _request(root, "Restore selected source changes to their base contents.", ids, restoring=True)
