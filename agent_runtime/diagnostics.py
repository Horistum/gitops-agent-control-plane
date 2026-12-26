"""Bounded, non-authoritative failure reports shared by logs, CLI and review UI.

Unknown exceptions keep their type, causal chain and stack locations. Never
capture locals, source lines, request bodies or authentication headers.
"""
from __future__ import annotations

from datetime import datetime, timezone
import os
import math
from pathlib import Path
import re
import stat
import uuid

from control_plane_core import CoreError, fingerprint
from .io import Closed, ExternalPending, Unavailable, canonical, loads, locked

LOG_NAME = "diagnostics.jsonl"
LOG_LIMIT = 1_000_000
_SECRET_NAME = re.compile(r"key|token|secret|password|credential|authorization", re.I)
_ENV_SECRET_NAME = re.compile(r"(?:^|_)(?:key|token|secret|password|passwd|credentials?|authorization)$", re.I)


def secret_values(environment=None):
    return [value for name, value in (os.environ if environment is None else environment).items()
            if _ENV_SECRET_NAME.search(name) and isinstance(value, str) and value]


def safe_text(value, *, secrets=(), limit=2000):
    text = str(value)
    explicit = {secret for secret in secrets if isinstance(secret, str) and secret}
    values = explicit | set(secret_values())
    patterns = []
    for secret in sorted(values, key=lambda value: (-len(value), value)):
        literal = re.escape(secret)
        # Environment names are a heuristic, not proof of credential identity.
        # Short inferred values must not corrupt a run ID, SHA or ordinary word.
        # Resolved/explicit credentials retain exact substring masking at any size.
        patterns.append(literal if secret in explicit or len(secret) >= 8 else
                        r"(?<!\w)" + literal + r"(?!\w)")
    if patterns:
        # One pass prevents one secret from rewriting another's redaction marker.
        text = re.sub("|".join(patterns) + r"|\[redacted\]",
                      lambda match: "[redacted]", text)
    # Redact complete known values before cutting a window, then bound regex
    # work even for a subprocess emitting megabytes of unbroken text.
    truncated = len(text) > max(8192, limit * 2)
    text = text[:max(8192, limit * 2)]
    text = re.sub(r"(?i)\bBearer\s+[^\s\"',;]+", "Bearer [redacted]", text)
    text = re.sub(r"(?i)\b((?:[\w-]*(?:api[_-]?key|token|secret|password|credential|authorization))[\"']?\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)",
                  r"\1[redacted]", text)
    text = re.sub(r"\b(?:sk-[\w-]{8,}|gh[pousr]_[\w]+|github_pat_[\w]+)\b", "[redacted]", text)
    text = re.sub(r"(https?://)[^/\s@]+@", r"\1[redacted]@", text)
    text = re.sub(r"(https?://[^\s?#]+)\?[^\s]+", r"\1?[redacted]", text)
    text = "".join(c if c in "\n\t" or ord(c) >= 32 and ord(c) != 127 else "?" for c in text)
    return text[:limit] + (" …[truncated]" if truncated or len(text) > limit else "")


def safe_data(value, *, secrets=(), depth=0):
    if depth > 5:
        return "[truncated]"
    if isinstance(value, dict):
        return {safe_text(k, secrets=secrets, limit=100):
                ("[redacted]" if _SECRET_NAME.search(str(k)) else safe_data(v, secrets=secrets, depth=depth + 1))
                for k, v in list(value.items())[:30]}
    if isinstance(value, (list, tuple)):
        return [safe_data(v, secrets=secrets, depth=depth + 1) for v in value[:20]]
    if type(value) is float and not math.isfinite(value):
        return str(value)
    if value is None or type(value) in (bool, int, float):
        return value
    return safe_text(value, secrets=secrets)


_REFUSED_WRITE = "GitHub refused this write. After HTTP 401, 403 or 404 check the token and its permissions; after another status look at the pull request and the rules of the repository. The next steps look again a bounded number of times."
_NEW_TOKEN = "A running serve or resume keeps the environment it was started with: start it again after replacing a token there."
_AGAIN = "A run in progress asks again with its next steps, a bounded number of times and never before a displayed next attempt time. Repeat a failed doctor or start yourself."
_HINTS = {
    "REASONING_EXECUTABLE_UNAVAILABLE": "Restore the executable named by the saved reasoning argv and check its path and execute permission; then run one tick.",
    "CREDENTIALS_UNAVAILABLE": "Restore the configured credential source or broker and run doctor. Nothing was sent without the credential. " + _AGAIN + " " + _NEW_TOKEN,
    "PROCESS_FAILED": "A command on this machine failed. The failure details show its exit code and the start of its error output. Correct the cause. A run that waits repeats the command with its next steps, a bounded number of times. A held run needs one of the offered commands.",
    "GITHUB_REFUSED": "Check the GitHub token, its permissions, the repository name and the rules of the base branch. " + _AGAIN + " " + _NEW_TOKEN,
    "GIT_REMOTE_UNAVAILABLE": "Check the network, Git's own credentials for origin and the answer of Git in the reason or in the failure details. " + _AGAIN,
    "GIT_PUSH_REFUSED": "The reason quotes the remote: somebody else changed this branch, a rule forbids the push, or the credential lacks a permission.",
    "PULL_REQUEST_CHANGED": "Somebody else changed, closed or merged the pull request, and the run leaves it as it is. Cancel ends the run. Replan starts a new attempt once the pull request is closed without a merge on GitHub or with Git.",
    "GOAL_NOT_CONFIRMED": "Every step looks at the tip of the base branch and at its trusted checks again, but it does not repeat a failed verification of the same commit. After correcting an external cause repeat a failed check on GitHub, or use reverify where it is offered. Otherwise correct the base branch with a newer commit, or cancel.",
    "PUBLICATION_NOT_CONFIRMED": _REFUSED_WRITE,
    "MERGE_NOT_CONFIRMED": _REFUSED_WRITE,
    "CLOSE_NOT_CONFIRMED": "GitHub shows the pull request still open. After HTTP 401, 403 or 404 check the token and its permissions, or close the pull request by hand. The next steps look again a bounded number of times.",
    "MODEL_BUDGET_EXHAUSTED": "The owner must decide whether to authorize further work. Replan does not reset this run's lifetime budget.",
    "DISCOVERY_NOT_SELECTED": "Inspect discovery feedback, eligible IDs and source context. Correct the cause, then replan if the remaining budget permits it.",
    "CONTEXT_LIMIT": "Inspect context/protocol feedback and omitted files. Remove the cause of repeated requests before a permitted replan.",
    "RECEIPT_MISSING": "Restore the original receipt from a verified backup; do not invent a result or repeat a recorded effect.",
    "APPROVAL_REQUIRED": "Review the exact candidate and evidence, then approve its binding or choose a permitted replan/cancel action.",
    "VERIFICATION_FAILED": "Inspect the failed verification evidence. Use an offered bound reverify after fixing its external cause, or a permitted replan for product changes.",
    "UNEXPECTED_ERROR": "Use the diagnostic ID, exception chain and stack locations to investigate the controller failure before resuming.",
    "EXTERNAL_PENDING": "The next steps ask again; serve, or resume with --poll-seconds, repeats the steps. A check that was cancelled, was skipped or never started has to be started again on GitHub.",
    "EXTERNAL_UNAVAILABLE": "Restore the unavailable dependency, unless the provider only asked for a pause. " + _AGAIN,
}


def recovery_steps(code, state):
    pending = state.get("pending") or {}
    if code == "APPROVAL_REQUIRED" and (state.get("task") or {}).get("approval_purpose") == "work-plan":
        return ["Review the accepted plan, test scenarios and working files; use approve-work for this exact work binding. Merge approval remains a separate decision."]
    if code == "AUTHORITY_CHANGED":
        return ["Restore the exact authorized policy and goal snapshot, or prepare a separately authorized run. Do not rewrite its hash."]
    if code == "RUNTIME_CHANGED":
        steps = ["Pause this run with the installed controller; pause does not accept the new runtime."] if not state.get("paused") else []
        return steps + ["Resolve pending effects using the original runtime, if present. Then use upgrade at a quiescent boundary.",
                        "Upgrade requires no active task, or --suspend for an eligible unchanged held attempt. Continue only after the upgrade succeeds."]
    leaving = []
    if state.get("owner_intent") == "cancel" or state.get("stop_after_merge"):
        leaving = ["The run ends as soon as its pull request or merge is settled. Repeat cancel to end it now; the reason then names what stays open or unverified."]
    elif state.get("owner_intent"):
        leaving = ["The replan is saved. The next steps close the pull request and start another attempt, or go on with a merge that already took place."]
    if code == "TECHNICAL_RETRY_EXHAUSTED":
        return ["Correct the technical failure, then use explicit continue to renew this exact exhausted retry episode. Pending effects and lifetime budgets are preserved."] + leaving
    if pending.get("kind") == "model" and pending.get("dispatch_state") == "not_started":
        return ["This reserved model call was not dispatched. Restore the dependency and retry after the persisted technical deadline; keep the existing reservation."]
    if pending.get("kind") == "model":
        return ["The previous model call may have executed. Inspect its exact pending effect and receipt before continuing.",
                "Use reconcile-effect with a restored valid receipt. Without a receipt, retry-effect explicitly authorizes another potentially charged call."]
    if pending or leaving:
        again = ["Reconcile looks at the pending effect again." + (
            "" if leaving else " Cancel, and replan where it is offered, leave it. An upgrade needs it settled first.")] if pending else []
        return ([_HINTS[code]] if code in _HINTS else []) + again + leaving
    if code == "RETAINED_EVIDENCE_CHANGED":
        if (state.get("task") or {}).get("merge_sha") or (not state.get("task") and state.get("completed")):
            return ["A prior obligation is no longer proven on the merged revision. Inspect the affected tests and prepare a separately authorized corrective change. Repeating the same merge cannot restore the evidence."]
        return ["Check the current base against earlier completed items. Restore the required assertions and ensure every retained test executes and passes before replanning."]
    if code in {"JUNIT_INVALID", "JUNIT_ID_MISSING", "JUNIT_ID_DUPLICATE"}:
        return ["Check the JUnit file selectors. Require a nonempty classname and name, unique together across all selected reports. Disambiguate parameterized cases and exclude duplicate shards.",
                "Use the offered reverify only after correcting an external cause. Start a new authorized run for a changed policy."]
    if code in {"PROCESS_OUTPUT_LIMIT", "PROCESS_TIMEOUT", "VERIFICATION_RESULT_TOO_LARGE"}:
        return ["Inspect the verifier limits and reduce output or split the suite. A rejected observation cannot prove success. Reverify only when offered and the external cause has been resolved."]
    return [_HINTS.get(code, "Inspect the message, exception details and current decision. Correct the cause before choosing an allowed recovery action.")]


def failure_code(exc, kind=None):
    if getattr(exc, "code", None):
        return exc.code
    if isinstance(exc, Unavailable):
        return "EXTERNAL_PENDING" if isinstance(exc, ExternalPending) else "EXTERNAL_UNAVAILABLE"
    if isinstance(exc, (Closed, CoreError)):
        return "POLICY_BLOCKED"
    if exc is not None:
        return "UNEXPECTED_ERROR"
    return {"NEEDS_DECISION": "APPROVAL_REQUIRED", "FAILED": "VERIFICATION_FAILED"}.get(kind, "POLICY_BLOCKED")


def describe(state=None, *, exc=None, message=None, operation="tick", phase=None, kind=None, secrets=()):
    state = state if isinstance(state, dict) else {}
    task = state.get("task") if isinstance(state.get("task"), dict) else {}
    code = failure_code(exc, kind)
    chain, seen = [], set()
    current = exc
    while current is not None and id(current) not in seen and len(chain) < 5:
        seen.add(id(current))
        frames, tb = [], current.__traceback__
        while tb is not None:
            frame = tb.tb_frame
            frames.append({"file": "/".join(Path(frame.f_code.co_filename).parts[-2:]),
                           "line": tb.tb_lineno, "function": frame.f_code.co_name})
            tb = tb.tb_next
        chain.append({"type": type(current).__name__, "message": safe_text(current, secrets=secrets), "frames": frames[-12:]})
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    pending = state.get("pending") if isinstance(state.get("pending"), dict) else {}
    discovery = state.get("discovery") if isinstance(state.get("discovery"), dict) else {}
    return {"schema": 1, "id": uuid.uuid4().hex, "at": datetime.now(timezone.utc).isoformat(),
            "code": code, "message": safe_text(message if message is not None else exc, secrets=secrets) or type(exc).__name__,
            "operation": safe_text(operation, secrets=secrets, limit=200),
            "phase": safe_data(phase or task.get("phase", state.get("phase")), secrets=secrets),
            "run_id": safe_data(state.get("run_id"), secrets=secrets), "revision": safe_data(state.get("revision")),
            "item": safe_data(task.get("id"), secrets=secrets),
            "head": safe_data(task.get("head", discovery.get("head", state.get("base"))), secrets=secrets),
            "pending_effect": safe_data({"id": pending.get("id"), "kind": pending.get("kind")}, secrets=secrets) if pending else None,
            "exception": chain, "details": safe_data(getattr(exc, "details", {}), secrets=secrets),
            "next_steps": recovery_steps(code, {**state, "pending": pending})}


def append_event(root, diagnostic):
    """Best-effort private log. A logging failure never replaces the real error."""
    root = Path(root)
    try:
        if not root.is_dir():
            return False
        with locked(root / "diagnostic-log"):
            path = root / LOG_NAME
            if path.exists():
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode):
                    return False
                if info.st_size >= LOG_LIMIT:
                    os.replace(path, root / (LOG_NAME + ".1"))
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    return False
                os.fchmod(fd, 0o600)
                data = canonical(diagnostic) + b"\n"
                with os.fdopen(fd, "ab", closefd=False) as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
            finally:
                os.close(fd)
        return True
    except (OSError, ValueError, Closed):
        return False


def record(root, state, previous=None, **kwargs):
    value = describe(state, **kwargs)
    same = ("code", "message", "operation", "phase", "item", "head", "pending_effect", "details", "next_steps")
    if previous and all(previous.get(key) == value[key] for key in same):
        return previous  # The same wait goes on. Its report and the displayed decision stay valid.
    value["log_written"] = True
    value["log_written"] = append_event(root, value)
    return value


def current_diagnostic(state):
    """Read-only observation, including drift before Controller can be built."""
    from .store import runtime_fingerprint
    if state.get("policy_hash") != fingerprint({"policy": state.get("policy"), "goal": state.get("goal")}):
        exc = Closed("Saved authority snapshot changed", code="AUTHORITY_CHANGED")
    elif state.get("runtime_hash") != runtime_fingerprint():
        exc = Closed("Runtime changed; pause, then use the explicit quiescent upgrade command", code="RUNTIME_CHANGED",
                     details={"saved_runtime_hash": state.get("runtime_hash"), "current_runtime_hash": runtime_fingerprint()})
    else:
        return state.get("diagnostic")
    value = describe(state, exc=exc, operation="observe")
    # Reads must not create new events or invalidate the same displayed decision.
    value["id"] = fingerprint({"run_id": state.get("run_id"), "code": exc.code, "details": exc.details})[:32]
    value["at"] = None
    return value


def recent_events(root, limit=20):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise Closed("Diagnostic limit must be between 1 and 100")
    events = []
    for suffix in (".1", ""):
        path = Path(root) / (LOG_NAME + suffix)
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_size > LOG_LIMIT + 100_000:
            raise Closed("Expected a bounded regular diagnostic log")
        for line in path.read_bytes().splitlines():
            try:
                value = loads(line)
            except (ValueError, Closed):
                continue  # A partial final write must not hide earlier diagnostics.
            if isinstance(value, dict) and value.get("schema") == 1:
                events.append(value)
        events = events[-limit:]
    return {"events": events, "log": LOG_NAME}


def error_response(root, exc, *, operation, secrets=()):
    from .store import Store
    try:
        state = Store(root).state if root is not None else {}
        if not isinstance(state, dict):
            state = {}
    except Exception:
        state = {}
    value = describe(state, exc=exc, operation=operation, secrets=secrets)
    value["log_written"] = True
    value["log_written"] = append_event(root, value) if root is not None else False
    return {"status": "BLOCKED", "reason": value["message"], "diagnostic": value}


def provider_error(exc, *, provider, key=""):
    """Opt-in adapter stderr protocol; bounded selected fields, never headers."""
    from urllib.error import HTTPError, URLError
    details = {"provider": provider, "exception_type": type(exc).__name__}
    code, message = "PROVIDER_ERROR", safe_text(exc, secrets=(key,))
    if isinstance(exc, HTTPError):
        code, message = "PROVIDER_HTTP_ERROR", f"{provider} returned HTTP {exc.code}"
        details["http_status"] = exc.code
        if exc.headers:
            details["request_id"] = safe_text(exc.headers.get("request-id") or exc.headers.get("x-request-id") or "", secrets=(key,), limit=200)
        try:
            body = exc.read(32_001)
            value = loads(body) if len(body) <= 32_000 else {}
            problem = value.get("error") if isinstance(value, dict) else None
            if isinstance(problem, dict):
                details["provider_error_type"] = safe_text(problem.get("type", ""), secrets=(key,), limit=200)
                detail = problem.get("message")
                if isinstance(detail, str):
                    message += ": " + safe_text(detail, secrets=(key,))
        except Exception:
            pass  # HTTP status remains useful when the body is not readable JSON.
    elif isinstance(exc, URLError):
        code = "PROVIDER_TRANSPORT_ERROR"
    return {"schema": "provider-error/v1", "code": code, "message": message,
            "details": safe_data(details, secrets=(key,))}


def command_failure(result, *, executable, secrets=()):
    """Treat subprocess diagnostics as untrusted explanation, never authority."""
    details = {"executable": Path(executable).name, "exit_code": result.returncode}
    excerpt = safe_text(result.stderr.decode("utf-8", "replace"), secrets=secrets)
    message, code = f"Reasoning command {Path(executable).name} exited {result.returncode}", "PROVIDER_COMMAND_FAILED"
    try:
        value = loads(result.stderr) if len(result.stderr) <= 32_000 else None
    except (ValueError, Closed):
        value = None
    if isinstance(value, dict) and value.get("schema") == "provider-error/v1" and isinstance(value.get("message"), str):
        message += ": " + safe_text(value["message"], secrets=secrets)
        details["provider_error"] = safe_data(value, secrets=secrets)
    elif excerpt:
        details["stderr_excerpt"] = excerpt
    return Unavailable(message, code=code, details=details)
