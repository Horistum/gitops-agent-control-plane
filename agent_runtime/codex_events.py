"""Validate direct Codex exec events without retaining tool names, arguments or output."""
from __future__ import annotations

import re

from .io import Closed, InvalidJSON, loads
from .usage import codex_usage


_INERT = {"agent_message", "reasoning", "todo_list", "error"}
_EFFECTS = {"command_execution", "file_change", "mcp_tool_call", "web_search", "image_generation",
            "collab_tool_call", "sub_agent_activity", "hook_prompt"}
_ATTEMPT = "tool_attempt"
_UNVERIFIED = "unverified_tool_call"
_REASONS = {"unexpected_shape", "unmatched_start", "outside_turn", "update", "non_project"}
_CATEGORIES = _EFFECTS | {_ATTEMPT, "unknown_item", "unknown_event", "malformed_item",
                           "multiple_tool_attempts", "unverified_tool_call"}
_CORRECTION = ("Codex reported a tool attempt. The entire proposal was discarded. "
               "Use only the supplied data. For missing sources return need_context if allowed, "
               "otherwise report the exact blocker. Do not request tools.")


def _label(value):
    return isinstance(value, str) and 0 < len(value) <= 256 and value.isprintable() and bool(value.strip())


def _minimal_call(event):
    item = event["item"]
    return (set(event) == {"type", "item"} and set(item) == {"id", "type", "tool"}
            and _label(item["id"]) and _label(item["tool"]))


def _message_id(event):
    """Accept only the two assistant envelopes observed with the pinned CLI."""
    item = event.get("item")
    if (set(event) == {"type", "item"} and isinstance(item, dict)
            and set(item) in ({"id", "type", "text"}, {"id", "type", "text", "phase"})
            and item["type"] == "agent_message" and _label(item["id"])
            and isinstance(item["text"], str) and item["text"].strip()
            and item.get("phase", "final_answer") in ("commentary", "final_answer")):
        return item["id"]
    return None


def _item_category(event, *, in_turn):
    """The CLI's generic tool_call is an attempt, never proof that a tool ran."""
    item = event.get("item")
    if not isinstance(item, dict) or not isinstance(item.get("type"), str):
        return "malformed_item"
    kind = item["type"]
    if kind in _EFFECTS:
        return kind
    if kind in _INERT:
        return None
    if kind != "tool_call":
        return "unknown_item"
    # The pinned 0.180.0 CLI emits this minimal completed shape for an
    # unavailable tool. Any execution field or other shape requires review.
    if in_turn and event["type"] == "item.completed" and _minimal_call(event):
        return _ATTEMPT
    return _UNVERIFIED


def _violation(category, *, completed, reason=None):
    details = {"codex_item": category, "turn_completed": completed}
    label = category
    if category == _UNVERIFIED and isinstance(reason, str) and reason in _REASONS:
        details["tool_event"] = reason
        label += ", " + reason
    return Closed(f"Unexpected effect/tool in data-only Codex session ({label})",
                  code="CODEX_DATA_ONLY_VIOLATION", details=details)


# Codex 0.180.0 reports a function-shaped tool search as an aborted
# dispatch. It emits item.started without item.completed for this case.
# Only this read-only lookup and both exact pre-execution failures qualify.
_TIMESTAMP = rb"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z ERROR codex_core::"
_ABORT = rb"Fatal error: tool_search handler received unsupported payload"
_REJECTION = re.compile(_TIMESTAMP + rb"tools::router: error=" + _ABORT + rb"\n"
                        + _TIMESTAMP + rb"util: in-flight tool future failed during drain: " + _ABORT + rb"\n?")


def _aborted_search(result, pinned):
    if result.returncode or pinned is None:
        return False
    # Compare in memory only. Do not copy stderr to feedback or receipts.
    stderr = result.stderr.removeprefix(
        b"Warning: -c/--config for web_search is deprecated. Use --web-search <MODE>.\n")
    return bool(_REJECTION.fullmatch(stderr)) and pinned()


def completed_turn(result, failure, *, project, pinned=None):
    """Observe the entire stream before accepting a result or settling a rejection."""
    started, complete, error = False, False, False
    usage, category = {}, None
    reason = None
    previous_message = None
    search_start = terminal_search = False
    for line in result.stdout.splitlines():
        try:
            event = loads(line)
        except (InvalidJSON, ValueError, RecursionError):
            raise _violation("invalid_jsonl", completed=False) from None
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            raise _violation("malformed_event", completed=False)
        kind = event["type"]
        if complete:
            raise _violation("event_after_completion", completed=False)
        if started and kind in {"thread.started", "turn.started"}:
            raise _violation("restarted_turn", completed=False)
        if kind == "turn.started":
            started = True
        if kind == "turn.failed":
            raise failure(result)
        if kind in {"item.started", "item.updated", "item.completed"}:
            issue = _item_category(event, in_turn=started)
        elif "item" in event or kind not in {"thread.started", "turn.started", "turn.completed", "error"}:
            issue = "unknown_event"
        else:
            issue = None
        # Match only an isolated, rejected search after the assistant's
        # response, immediately followed by the terminal usage event.
        terminal_search = search_start and kind == "turn.completed" and set(event) == {"type", "usage"}
        search_start = (project and started and not error and previous_message is not None and category is None
                        and kind == "item.started" and issue == _UNVERIFIED
                        and event["item"].get("tool") == "tool_search"
                        and _minimal_call(event) and event["item"]["id"] != previous_message)
        previous_message = _message_id(event) if started and kind == "item.completed" else None
        if issue in _EFFECTS and category not in _EFFECTS:
            category = issue
        elif issue and category in (None, _ATTEMPT):
            category = "multiple_tool_attempts" if category == issue else issue
            if category == _UNVERIFIED:
                reason = "outside_turn" if not started else {
                    "item.updated": "update", "item.started": "unmatched_start"
                }.get(kind, "unexpected_shape")
        if kind == "error":
            error = True
        if kind == "turn.completed":
            complete, usage = True, event.get("usage", {})
            error = False  # A reconnect can precede a successful turn.
    if error:
        raise failure(result)
    if not complete:
        if category:
            raise _violation(category, completed=False)
        raise Closed("Codex produced no completed structured turn")
    try:
        usage, provider = codex_usage(usage, {})
    except Closed:
        if not category:
            return {}, {}, {"protocol_error": "Codex usage violates the token contract"}
        # Invalid usage cannot clear a data-only violation or authorise a retry.
        usage, provider = {}, {}
    if not category:
        return usage, provider, None
    # The caller records a completed protocol rejection through the normal
    # receipt and ledger path. The output file must never be consumed here.
    if (terminal_search and category == _UNVERIFIED and {"input_tokens", "output_tokens"} <= usage.keys()
            and _aborted_search(result, pinned)):
        category, reason = _ATTEMPT, None
    if category == _ATTEMPT and not project:
        category, reason = _UNVERIFIED, "non_project"
    violation = _violation(category, completed=True, reason=reason)
    return usage, provider, {"protocol_error": _CORRECTION if category == _ATTEMPT else str(violation),
                             "codex_item": category, "protocol_detail": violation.details,
                             "usage": usage, "provider": provider}


def enforce_item_policy(result, task, phase, *, project):
    """Only one new, independently admitted correction per project role and attempt."""
    if "codex_item" not in result:
        return False
    category = result["codex_item"]
    if not isinstance(category, str) or category not in _CATEGORIES:
        raise _violation("unknown_item", completed=True)
    usage = result.get("usage")
    detail = result.get("protocol_detail")
    if not (project and category == _ATTEMPT and result.get("protocol_error") == _CORRECTION
            and isinstance(detail, dict) and detail.get("turn_completed") is True
            and detail == {"codex_item": _ATTEMPT, "turn_completed": True}
            and isinstance(usage, dict) and {"input_tokens", "output_tokens"} <= usage.keys()
            and "result" not in result):
        raise _violation(category, completed=True,
                         reason=detail.get("tool_event") if isinstance(detail, dict) else None)
    codex_usage(usage, result.get("provider", {}))
    if any(row.get("phase") == phase and row.get("kind") == "protocol" and row.get("detail") == _CORRECTION
           for row in task.get("feedback", [])):
        raise _violation("repeated_tool_attempt", completed=True)
    return True
