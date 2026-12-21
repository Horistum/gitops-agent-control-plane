"""Append completed attempts before publishing the state snapshot that names them."""
from __future__ import annotations

import re
import stat

from .io import Closed, atomic_json, canonical, digest, loads


MAX_ATTEMPT_BYTES = 64_000_000
MAX_ARCHIVE_BYTES = 512_000_000
MAX_ATTEMPTS = 1024
INDEX = "archive_v1"


class _StoredAttempt(dict):
    """The committed bytes are authoritative for a previously archived item.

    Carry its reference with the decoded view, so ordinary checkpoints never
    re-encode or re-read the full history. Only newly appended items are written.
    """

    def __init__(self, value, identity, run_id, ordinal, info):
        super().__init__(value)
        self.identity = identity
        self.position = (run_id, ordinal)
        self.info = info


def _identity(run_id, ordinal, data):
    # A blob from another run or position cannot substitute for this attempt.
    return digest(canonical([run_id, ordinal]) + b"\n" + data)


def _path(root, identity):
    directory = root / "archive"
    if directory.is_symlink() or not isinstance(identity, str) or not re.fullmatch("[0-9a-f]{64}", identity):
        raise Closed("Invalid archive location or attempt identity")
    return directory / (identity + ".json")


def _verified(path, run_id, ordinal, remaining, *, cached=None):
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > min(MAX_ATTEMPT_BYTES, remaining):
            raise Closed("Expected a bounded regular archive record")
        if cached and (info.st_ino, info.st_size, info.st_ctime_ns) == (
                cached.st_ino, cached.st_size, cached.st_ctime_ns):
            return None, info
        data = path.read_bytes()
    except FileNotFoundError:
        raise Closed("Missing archived attempt; restore evidence before continuing") from None
    if _identity(run_id, ordinal, data) != path.stem:
        raise Closed("Archived attempt provenance or content differs")
    return data, info


def hydrate(root, state):
    """Retain the original in-memory list API and accept legacy inline archives."""
    if INDEX not in state:
        return
    refs = state.pop(INDEX)
    if "archive" in state or not isinstance(refs, list) or len(refs) > MAX_ATTEMPTS:
        raise Closed("Malformed attempt index")
    remaining = MAX_ARCHIVE_BYTES
    archive = []
    for ordinal, identity in enumerate(refs):
        data, info = _verified(_path(root, identity), state.get("run_id"), ordinal, remaining)
        item = loads(data)
        if not isinstance(item, dict):
            raise Closed("Archived attempt must be a JSON object")
        archive.append(_StoredAttempt(item, identity, state.get("run_id"), ordinal, info))
        remaining -= len(data)
    state["archive"] = archive


def externalize(root, snapshot, *, reserve_attempt=False):
    """Called under the run writer lock. A crash can only leave unreferenced blobs."""
    if "archive" not in snapshot or snapshot["archive"] == []:
        return
    archive = snapshot.pop("archive")
    if not isinstance(archive, list) or len(archive) > MAX_ATTEMPTS:
        raise Closed("Invalid or oversized attempt archive")
    remaining = MAX_ARCHIVE_BYTES
    run_id = snapshot.get("run_id")
    refs = []
    for ordinal, item in enumerate(archive):
        if not isinstance(item, dict):
            raise Closed("Archived attempt must be a JSON object")
        if isinstance(item, _StoredAttempt):
            path = _path(root, item.identity)
            if item.position != (run_id, ordinal):
                raise Closed("Archived attempts cannot be reordered or transferred")
            _, info = _verified(path, run_id, ordinal, remaining, cached=item.info)
            refs.append(item.identity)
            remaining -= info.st_size
            continue
        data = canonical(item) + b"\n"
        if len(data) > min(MAX_ATTEMPT_BYTES, remaining):
            raise Closed("Attempt archive exceeds byte limit", code="ARCHIVE_LIMIT")
        identity = _identity(run_id, ordinal, data)
        path = _path(root, identity)
        if path.exists() or path.is_symlink():
            _verified(path, run_id, ordinal, remaining)
        else:
            atomic_json(path, item)
        refs.append(identity)
        remaining -= len(data)
    if reserve_attempt and (len(refs) >= MAX_ATTEMPTS or remaining < MAX_ATTEMPT_BYTES):
        raise Closed("Insufficient archive headroom for another attempt", code="ARCHIVE_LIMIT")
    snapshot[INDEX] = refs
