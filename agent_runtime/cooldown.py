"""Private, per-run Codex cooldown. Never retry or infer a dispatch outcome."""
from __future__ import annotations

import math
from pathlib import Path
import re
import time

from .io import Closed, atomic_json, loads, read_json


COOLDOWN_FILE = "codex-cooldown.json"
_MAX_WAIT = 3600
# Only values in these maps may be copied from an error into a diagnostic.
_CODES = {
    "insufficient_quota": "RATE_LIMIT", "usage_limit_reached": "RATE_LIMIT",
    "quota_exceeded": "RATE_LIMIT", "billing_hard_limit_reached": "RATE_LIMIT",
    "rate_limit_exceeded": "RATE_LIMIT", "rate_limit_reached": "RATE_LIMIT",
    "too_many_requests": "RATE_LIMIT", "rate_limited": "RATE_LIMIT",
    "invalid_api_key": "AUTH", "authentication_error": "AUTH", "unauthorized": "AUTH",
    "forbidden": "AUTH", "context_length_exceeded": "CONTEXT_LIMIT",
    "request_timeout": "TIMEOUT", "timeout": "TIMEOUT",
    "server_error": "SERVER", "internal_server_error": "SERVER",
}
_QUOTA_CODES = {"insufficient_quota", "usage_limit_reached", "quota_exceeded", "billing_hard_limit_reached"}
_STATUS = {401: "AUTH", 403: "AUTH", 408: "TIMEOUT", 429: "RATE_LIMIT",
           500: "SERVER", 502: "SERVER", 503: "SERVER", 504: "SERVER"}
# exec --json often supplies only a message, even inside turn.failed.
# Do not match incidental numbers, help text or a reminder to check limits.
_HTTP = re.compile(r"\b(?:HTTP(?:/\d(?:\.\d)?)?(?: error)?|(?:last |http )?status(?: code)?)"
                   r"\s*[:=]?\s*(\d{3})\b|\b(429)\s+(?:too many requests|rate[ _-]limit)\b", re.I)
_QUOTA = re.compile(r"\b(?:insufficient_quota|quota_exceeded|usage_limit_reached|"
                    r"(?:hit|reached|exceeded) (?:your |the )?(?:usage limit|quota)|"
                    r"(?:usage limit|quota) (?:reached|exceeded|exhausted))\b", re.I)
_RATE = re.compile(r"\b(?:too many requests|rate[ _-]?limit(?:ed|ing|[ _-](?:exceeded|reached|hit)))\b", re.I)
_SIGNALS = (
    ("AUTH", r"unauthorized|forbidden|authentication(?:_error)?|invalid_api_key|not logged in"),
    ("CONTEXT_LIMIT", r"context_length_exceeded|context (?:window|length) exceeded"),
    ("TIMEOUT", r"timeout|timed out|deadline exceeded"),
    ("NETWORK", r"connection (?:refused|reset|closed)|network is unreachable|dns error"),
    ("SERVER", r"service unavailable|internal server error"),
)
_PATTERNS = [(name, re.compile(r"\b(?:" + pattern + r")\b", re.I)) for name, pattern in _SIGNALS]
_RETRY = re.compile(r"""\bretry[-_]after["']?\s*[:=]\s*["']?([0-9]+)(?=["'\s,;}]|$)""", re.I)
_RETRY_IN = re.compile(
    r"\b(?:try again|retry) in ([0-9]{1,7})(?:\.([0-9]{1,3}))?\s*"
    r"(ms|milliseconds?|s|seconds?|m|minutes?)\b(?!\s*[0-9])", re.I)


def _delay(value, *, milliseconds=False):
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int((value.lstrip("0") or "0")[:8])
    if type(value) is not int or value < 0:
        return 0
    return min((value + 999) // 1000 if milliseconds else value, _MAX_WAIT)


def _retry_in(message):
    """Only explicit relative hints. Never guess a timezone, date or reset window."""
    for match in _RETRY_IN.finditer(message):
        thousandths = int(match[1]) * 1000 + int((match[2] or "").ljust(3, "0"))
        unit = match[3].lower()
        if unit == "ms" or unit.startswith("milli"):
            yield _delay((thousandths + 999) // 1000, milliseconds=True)
        else:
            yield _delay(thousandths * (60 if unit.startswith("m") else 1), milliseconds=True)


def _fields(error):
    """Inspect only the error chain. Ignore telemetry, IDs, URLs and tool output."""
    status = code = error_type = None
    delay = 0
    messages = []
    for _ in range(4):
        if isinstance(error, str):
            messages.append(error)
            break
        if not isinstance(error, dict):
            break
        for key in ("type", "code", "status", "status-code", "statusCode", "status_code",
                    "httpStatus", "http_status", "http_status_code"):
            value = error.get(key)
            if key in ("code", "type") and isinstance(value, str) and value.lower() in _CODES:
                if key == "code":
                    code = value.lower()
                else:
                    error_type = value.lower()
            elif key != "type" and type(value) in (str, int) and re.fullmatch("[45][0-9]{2}", str(value)):
                status = int(value)
        if isinstance(error.get("message"), str):
            messages.append(error["message"])
        headers = error.get("headers")
        for fields in (error, headers if isinstance(headers, dict) else {}):
            for key, value in fields.items():
                field = key.lower().replace("-", "_")
                if field in ("retry_after", "retry_after_seconds", "retryafterseconds"):
                    delay = max(delay, _delay(value))
                elif field in ("retry_after_ms", "retryafterms"):
                    delay = max(delay, _delay(value, milliseconds=True))
        error = error.get("error")

    message = "\n".join(messages)
    for match in _RETRY.finditer(message):
        delay = max(delay, _delay(match[1]))
    return status, code or error_type, delay, _RETRY.sub("", message)


def _classify(source, error):
    """Use machine fields first, then explicit HTTP text, then a qualified hint."""
    status, code, delay, message = _fields(error)
    detail = {"source": source, "evidence": "structured"}
    if status is not None:
        detail["http_status"] = status
    if code and (status not in _STATUS or _STATUS[status] == _CODES[code]):
        detail["provider_code"] = code
        category = _CODES[code]
    elif status is not None:
        category = _STATUS.get(status, "UNKNOWN")
    else:
        http = _HTTP.search(message)
        if http and 400 <= int(http[1] or http[2]) <= 599:
            status = int(http[1] or http[2])
            detail.update(http_status=status, evidence="http_message")
            category = _STATUS.get(status, "UNKNOWN")
        else:
            category = next((name for name, pattern in _PATTERNS if pattern.search(message)), "UNKNOWN")
            if category == "UNKNOWN" and (_QUOTA.search(message) or _RATE.search(message)):
                category = "RATE_LIMIT"
            detail["evidence"] = "inferred" if category != "UNKNOWN" else "none"
    if category == "RATE_LIMIT":
        # HTTP 429 by itself says nothing about weekly plan usage.
        kind = "unspecified"
        if detail.get("provider_code") in _QUOTA_CODES or (detail["evidence"] == "inferred" and _QUOTA.search(message)):
            kind = "quota"
        elif detail.get("provider_code") in ("rate_limit_exceeded", "rate_limit_reached", "rate_limited"):
            kind = "rate"
        detail["limit_kind"] = kind
        delay = max(delay, max(_retry_in(message), default=0))
    if delay:
        detail["retry_after"] = delay
    return dict(detail, category=category)


def codex_failure(stdout: bytes, stderr: bytes) -> dict:
    """Never use model content or a stale reconnect error as the final diagnosis."""
    terminal = last_error = None
    for line in stdout.splitlines():
        try:
            event = loads(line)
        except (ValueError, RecursionError, Closed):
            continue
        if isinstance(event, dict):
            if event.get("type") == "turn.failed":
                terminal = event
            elif event.get("type") == "error":
                last_error = event
            elif event.get("type") == "turn.completed":
                last_error = None
    event = terminal or last_error
    if event:
        return _classify(event["type"], event)
    return _classify("stderr" if stderr else "none", stderr.decode("utf-8", "replace"))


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
