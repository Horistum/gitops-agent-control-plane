"""Validate direct Codex exec events without retaining tool names, arguments or output."""
from __future__ import annotations

from .io import Closed, InvalidJSON, loads
from .usage import codex_usage


_INERT = {"agent_message", "reasoning", "todo_list", "error"}
_EFFECTS = {"command_execution", "file_change", "mcp_tool_call", "web_search", "image_generation",
            "collab_tool_call", "sub_agent_activity", "hook_prompt"}
_ATTEMPT = "tool_attempt"
_CATEGORIES = _EFFECTS | {_ATTEMPT, "unknown_item", "unknown_event", "malformed_item",
                           "multiple_tool_attempts", "unverified_tool_call"}
_CORRECTION = ("Codex reported a tool attempt. The entire proposal was discarded. "
               "Use only the supplied data. For missing sources return need_context if allowed, "
               "otherwise report the exact blocker. Do not request tools.")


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
    if (in_turn and event["type"] == "item.completed" and set(event) == {"type", "item"}
            and set(item) == {"id", "type", "tool"}
            and all(isinstance(item[k], str) and 0 < len(item[k]) <= 256
                    and item[k].isprintable() and item[k].strip() for k in ("id", "tool"))):
        return _ATTEMPT
    return "unverified_tool_call"


def _violation(category, *, completed):
    return Closed(f"Unexpected effect/tool in data-only Codex session ({category})",
                  code="CODEX_DATA_ONLY_VIOLATION",
                  details={"codex_item": category, "turn_completed": completed})


def completed_turn(result, failure, *, project):
    """Observe the entire stream before accepting a result or settling a rejection."""
    started, complete, error = False, False, False
    usage, category = {}, None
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
        if issue and category in (None, _ATTEMPT):
            category = "multiple_tool_attempts" if category == issue else issue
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
    if category == _ATTEMPT and not project:
        category = "unverified_tool_call"
    reason = _CORRECTION if category == _ATTEMPT else str(_violation(category, completed=True))
    return usage, provider, {"protocol_error": reason, "codex_item": category,
                             "protocol_detail": {"codex_item": category, "turn_completed": True},
                             "usage": usage, "provider": provider}


def enforce_item_policy(result, task, phase, *, project):
    """Only one new, independently admitted correction per project role and attempt."""
    if "codex_item" not in result:
        return
    category = result["codex_item"]
    if not isinstance(category, str) or category not in _CATEGORIES:
        raise _violation("unknown_item", completed=True)
    usage = result.get("usage")
    if not (project and category == _ATTEMPT and result.get("protocol_error") == _CORRECTION
            and result.get("protocol_detail") == {"codex_item": _ATTEMPT, "turn_completed": True}
            and isinstance(usage, dict) and {"input_tokens", "output_tokens"} <= usage.keys()
            and "result" not in result):
        raise _violation(category, completed=True)
    if any(row.get("phase") == phase and row.get("kind") == "protocol" and row.get("detail") == _CORRECTION
           for row in task.get("feedback", [])):
        raise _violation("repeated_tool_attempt", completed=True)
