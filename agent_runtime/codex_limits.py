"""Opt-in account observation. No thread, turn, receipt or controller writes."""
from __future__ import annotations

import math
import os
from pathlib import Path
import signal
import stat
import tempfile
import time
import tomllib

from agent_worker.protocol import WorkerError
from agent_worker.transport import _Connection

from .io import isolated_environment


_BOUNDS = {"timeout_seconds": 10, "max_frame_bytes": 128_000, "max_output_bytes": 256_000}
_REACHED = frozenset({
    "rate_limit_reached", "workspace_owner_credits_depleted", "workspace_member_credits_depleted",
    "workspace_owner_usage_limit_reached", "workspace_member_usage_limit_reached",
})


def _empty(status):
    return {"status": status, "windows": [], "ordinary_usage_allowed": None, "reached": None}


def restricted(limits):
    """Only explicit account signals can report a restriction. No positive grant."""
    return (limits["status"] == "available"
            and (limits["ordinary_usage_allowed"] is False or limits["reached"] is not None))


def recheck_delay(limits, now):
    """One nearby reset can guide another observation, never authorize a call."""
    if restricted(limits):
        resets = [w["resets_at"] for w in limits["windows"]
                  if w["used_percent"] == 100 and w["resets_at"] is not None and w["resets_at"] > now]
        if resets:
            delay = math.ceil(min(resets) - now)
            if delay <= 300:
                return delay
    return None


def _safe_home(home):
    # Both app-server versions lack exec's --ignore-user-config. Permit settings
    # commonly saved by the TUI, never arbitrary providers, hooks or commands.
    if not home.is_absolute() or home.resolve() != home:
        return False
    info = home.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        return False
    if any(os.path.lexists(home / name) for name in ("hooks.json", "requirements.toml", "config.d")):
        return False
    path = home / "config.toml"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return True
    if (not stat.S_ISREG(info.st_mode) or info.st_size > 64_000
            or info.st_uid != os.getuid() or info.st_mode & 0o022):
        return False
    with path.open("rb") as stream:
        config = tomllib.load(stream)
    if config.keys() - {"projects", "tui", "notice", "model", "model_reasoning_effort", "personality"}:
        return False
    projects = config.get("projects", {})
    return isinstance(projects, dict) and all(
        isinstance(p, dict) and p.keys() == {"trust_level"} and p["trust_level"] in ("trusted", "untrusted")
        for p in projects.values()
    )


def _integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError("Invalid account limit")
    return value


def _snapshot(result):
    # Ignore all other metered buckets, account identifiers, credits and banners.
    buckets = result.get("rateLimitsByLimitId")
    if buckets is not None and not isinstance(buckets, dict):
        return _empty("invalid_response")
    bucket = (buckets or {}).get("codex", result.get("rateLimits", {}))
    if not isinstance(bucket, dict) or bucket.get("limitId") not in (None, "codex"):
        return _empty("invalid_response")
    allowed = result.get("ordinaryUsageAllowed")
    if allowed is not None and type(allowed) is not bool:
        return _empty("invalid_response")
    reached = bucket.get("rateLimitReachedType")
    reached = reached if isinstance(reached, str) and reached in _REACHED else None
    windows = []
    for name in ("primary", "secondary"):
        row = bucket.get(name)
        if row is None:
            continue
        if not isinstance(row, dict):
            return _empty("invalid_response")
        duration, reset = row.get("windowDurationMins"), row.get("resetsAt")
        windows.append({
            "name": name,
            "used_percent": _integer(row.get("usedPercent"), 0, 100),
            "window_minutes": None if duration is None else _integer(duration, 1, 525_600),
            "resets_at": None if reset is None else _integer(reset, 0, 253_402_214_399),
        })
    if not windows and allowed is None and not reached:
        return _empty("unavailable")
    return {"status": "available", "windows": windows, "ordinary_usage_allowed": allowed, "reached": reached}


def _response(connection, request_id):
    # Notifications can precede either reply. They cannot answer the request,
    # even if a notification carries its own account usage snapshot.
    for _ in range(64):
        frame = connection.message()
        if "id" not in frame and isinstance(frame.get("method"), str):
            continue
        if (type(frame.get("id")) is not int or frame["id"] != request_id or "method" in frame
                or frame.get("jsonrpc", "2.0") != "2.0" or ("result" in frame) == ("error" in frame)):
            raise ValueError("Invalid account response")
        return frame
    raise ValueError("Too many notifications")


def _query(connection):
    connection.send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "agentctl", "version": "1"}}})
    if not isinstance(_response(connection, 1).get("result"), dict):
        return _empty("unavailable")
    connection.send({"method": "initialized", "params": {}})
    # 0.153.4 requires omitted/null params. Both CLIs support this request.
    connection.send({"id": 2, "method": "account/rateLimits/read"})
    reply = _response(connection, 2)
    if "error" in reply:
        error = reply["error"]
        if isinstance(error, dict) and error.get("code") == -32600 and error.get("message") == (
                "codex account authentication required to read rate limits"):
            return _empty("login_required")
        return _empty("unavailable")
    result = reply["result"]
    return _snapshot(result) if isinstance(result, dict) else _empty("invalid_response")


def read_limits(reasoning):
    """Use only the official PATH command. Never run a policy-supplied adapter."""
    if (not isinstance(reasoning, dict) or reasoning.get("kind") != "codex" or reasoning.get("worker") is not None
            or reasoning.get("argv") != ["codex"]):
        return _empty("unsupported")
    try:
        home = Path(reasoning.get("codex_home", ""))
        if not _safe_home(home):
            return _empty("unsafe_home")
    except (OSError, ValueError, TypeError, RecursionError, RuntimeError):
        return _empty("unsafe_home")
    argv = ["codex", "app-server", "--strict-config", "--stdio", "-c", 'forced_login_method="chatgpt"',
            "-c", 'model_provider="openai"', "-c", "features.hooks=false", "-c", "features.plugins=false",
            "-c", "mcp_servers={}"]
    try:
        with tempfile.TemporaryDirectory(prefix="agent-limits-") as directory:
            env = isolated_environment(directory)
            env["CODEX_HOME"] = str(home)
            env["PATH"] = os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p))
            connection = _Connection(argv, directory, env, _BOUNDS)
            try:
                return _query(connection)
            except WorkerError:
                # The child may be blocked on a full pipe. Stop the entire
                # isolated process group before waiting for a graceful close.
                try:
                    os.killpg(connection.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                return _empty("timeout" if time.monotonic() >= connection.deadline else "unavailable")
            finally:
                connection.close()
    except (OSError, WorkerError):
        return _empty("unavailable")
    except (ValueError, RecursionError):
        return _empty("invalid_response")
