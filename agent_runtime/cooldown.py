"""Private, per-run Codex cooldown. Never retry or infer a dispatch outcome."""
from __future__ import annotations

import math
from pathlib import Path
import re
import time

from .io import Closed, atomic_json, loads, read_json


COOLDOWN_FILE = "codex-cooldown.json"
_MAX_WAIT = 3600
# Match error diagnostics only. A model can write arbitrary text in its reply.
_SIGNALS = (
    ("RATE_LIMIT", r"429|too many requests|(?:rate|usage)[ _-]?limits?(?:[ _-]?(?:exceeded|reached|hit|ed|ing))?|insufficient_quota"),
    ("AUTH", r"401|403|unauthorized|forbidden|authentication(?:_error)?|invalid_api_key|not logged in"),
    ("CONTEXT_LIMIT", r"context_length_exceeded|context (?:window|length) exceeded"),
    ("TIMEOUT", r"timeout|timed out|deadline exceeded"),
    ("NETWORK", r"connection (?:refused|reset|closed)|network is unreachable|dns error"),
    ("SERVER", r"50[0234]|service unavailable|internal server error"),
)
_PATTERNS = [(name, re.compile(r"\b(?:" + pattern + r")\b", re.I)) for name, pattern in _SIGNALS]
_RETRY = re.compile(r"""\bretry[-_]after["']?\s*[:=]\s*["']?([0-9]+)(?=["'\s,;}]|$)""", re.I)


def _delay(value):
    if type(value) is int and value >= 0:
        return min(value, _MAX_WAIT)
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return min(int((value.lstrip("0") or "0")[:5]), _MAX_WAIT)
    return 0


def _error_fields(error, depth=0):
    """Support flat error events and nested turn.failed errors and headers."""
    if isinstance(error, str):
        yield error
    elif isinstance(error, dict) and depth < 4:
        for key, value in error.items():
            name = key.lower().replace("-", "_")
            if name in {"error", "headers"}:
                yield from _error_fields(value, depth + 1)
            elif name in {"message", "code", "status", "status_code", "type"} and type(value) in (str, int):
                yield str(value)
            elif name == "retry_after":
                yield f"retry-after: {_delay(value)}"


def codex_failure(stdout: bytes, stderr: bytes) -> dict:
    """Reduce bounded CLI output to a fixed category and optional delay in seconds."""
    messages = [stderr.decode("utf-8", "replace")]
    for line in stdout.splitlines():
        try:
            event = loads(line)
        except (ValueError, RecursionError, Closed):
            continue
        if isinstance(event, dict) and event.get("type") in ("error", "turn.failed"):
            messages.extend(_error_fields(event))
    text = "\n".join(messages)
    # A numeric Retry-After (for example 429 seconds after HTTP 503) is
    # independent of the status. Classify the error without header values.
    message = _RETRY.sub("", text)
    category = next((name for name, pattern in _PATTERNS if pattern.search(message)), "UNKNOWN")
    delay = max((_delay(match[1]) for match in _RETRY.finditer(text)), default=0)
    return {"category": category, **({"retry_after": delay} if delay else {})}


class CooldownActive(Closed):
    """Preparation can resume later. No provider request has been sent."""


class Cooldown:
    """Use one private JSON file under the caller's run lock, across restarts.

    An elapsed deadline permits an explicit attempt. Only a successful call
    clears the strike count. No sleeping, dispatching or changes to receipts.
    """

    def __init__(self, path, clock=time.time):
        self.path = Path(path)
        self.clock = clock

    def _read(self):
        try:
            state = read_json(self.path, maximum=512)
            if (isinstance(state, dict) and set(state) == {"strikes", "retry_at"}
                    and type(state["strikes"]) is int and 1 <= state["strikes"] <= 7
                    and type(state["retry_at"]) in (int, float) and 0 <= state["retry_at"] < 2**53):
                return state["strikes"], state["retry_at"]
        except FileNotFoundError:
            return 0, 0
        except (OSError, ValueError, RecursionError, Closed):
            pass
        raise Closed("Invalid or unreadable Codex cooldown", code="CODEX_COOLDOWN_INVALID")

    def active(self):
        """Observe a timer without changing the saved deadline or dispatch state."""
        _, deadline = self._read()
        remaining = math.ceil(deadline - self.clock())
        if remaining > 0:
            return {"category": "RATE_LIMIT", "retry_after": remaining, "retry_at": math.ceil(deadline)}
        return None

    def check(self):
        timer = self.active()
        if timer:
            raise CooldownActive(f"Codex rate limit cooldown active for {timer['retry_after']} more seconds",
                                 code="CODEX_COOLDOWN", details=timer)

    def failed(self, diagnostic: dict) -> int:
        """Extend a rate-limit hold and return seconds until the next eligible attempt."""
        if diagnostic.get("category") != "RATE_LIMIT":
            return 0
        strikes, previous = self._read()
        now = self.clock()
        delay = max(min(60 * 2**strikes, _MAX_WAIT), _delay(diagnostic.get("retry_after")))
        deadline = max(previous, now + delay)
        atomic_json(self.path, {"strikes": min(strikes + 1, 7), "retry_at": deadline})
        return math.ceil(deadline - now)

    def success(self):
        self.path.unlink(missing_ok=True)
