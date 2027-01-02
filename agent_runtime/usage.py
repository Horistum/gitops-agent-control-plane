"""Receipt-derived operational accounting, deliberately not an invoice ledger."""
from __future__ import annotations

from collections import Counter
import re

from control_plane_core import CoreError, TOKEN_FIELDS, fingerprint, validate_usage as _validate_usage

from .io import Closed, canonical

__all__ = ["TOKEN_FIELDS", "validate_usage", "usage_report"]

# codex exec --json reports these in addition to the portable counters.
# Neither is an additional charge to add to the input/output totals.
CODEX_DETAILS = ("cache_write_input_tokens", "reasoning_output_tokens")


def validate_usage(value):
    """Agent-runtime boundary: the shared core rule, reported as this module's ``Closed``."""
    try:
        return _validate_usage(value)
    except CoreError as exc:
        raise Closed(str(exc)) from exc


def codex_usage(value, provider):
    """Split CLI-only detail from portable usage without mutating a receipt."""
    if not isinstance(value, dict) or not isinstance(provider, dict):
        raise Closed("Malformed Codex usage or provider metadata")
    counters = dict(value)
    details = {name: counters.pop(name) for name in CODEX_DETAILS if name in counters}
    usage = validate_usage(counters)
    saved = provider.get("codex_usage_details", {})
    for fields in (details, saved):
        if (not isinstance(fields, dict) or fields.keys() - CODEX_DETAILS or (fields and not usage)
                or any(type(n) is not int or not 0 <= n <= 10**12 for n in fields.values())):
            raise Closed("Invalid Codex token detail counters")
    if details:
        if any(details[k] != saved[k] for k in details.keys() & saved.keys()):
            raise Closed("Conflicting Codex token detail counters")
        provider = {**provider, "codex_usage_details": {**saved, **details}}
    return usage, provider


def receipt_usage(result, reasoning):
    """Project historical detail counters only after checking the original receipt."""
    if (not isinstance(result, dict) or not isinstance(result.get("provider", {}), dict)
            or ("protocol_error" in result and not isinstance(result["protocol_error"], str))):
        raise Closed("Invalid model receipt metadata")
    usage = result.get("usage", {})
    provider = result.get("provider", {})
    if reasoning.get("kind") == "codex" and reasoning.get("worker") is None:
        return codex_usage(usage, provider)
    return validate_usage(usage), provider


def _is_count(value):
    return type(value) is int and value >= 0


def _validate_request(request):
    payload = request.get("payload")
    if (not isinstance(payload, dict)
            or (payload.get("phase") is not None and not isinstance(payload["phase"], str))
            or (request.get("item") is not None and not isinstance(request["item"], str))
            or (request.get("attempt") is not None and not _is_count(request["attempt"]))):
        raise Closed("Invalid model request metadata")


def model_observations(store):
    """Yield each reachable model reservation once, for both usage and context.

    A pending receipt may become durable while reading. It can replace that
    snapshot's unknown reservation, never add a later operation to the report.
    """
    state = store.state
    consumed = state.get("receipts", {})
    abandoned = state.get("abandoned_effects", [])
    pending = state.get("pending")
    if (not isinstance(state.get("run_id"), str) or not state["run_id"]
            or not _is_count(state.get("model_calls")) or not _is_count(state.get("revision", 0))
            or not isinstance(consumed, dict) or not isinstance(abandoned, list)):
        raise Closed("Invalid model accounting snapshot")
    directory = store.root / "receipts"
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise Closed("Invalid receipt directory")

    for identity, entry in consumed.items():
        receipt = store.read_receipt(identity)
        request = receipt["request"]
        if (not isinstance(entry, dict) or not isinstance(entry.get("kind"), str) or not entry["kind"]
                or entry["kind"] != request.get("kind") or entry.get("output_hash") != receipt["output_hash"]):
            raise Closed("Consumed receipt differs from the recorded state")
        if entry["kind"] == "model":
            _validate_request(request)
            yield identity, request, receipt.get("output"), "recorded"

    seen = set()
    intents = abandoned if pending is None else [*abandoned, pending]
    for intent in intents:
        if (not isinstance(intent, dict) or not isinstance(intent.get("kind"), str) or not intent["kind"]
                or not isinstance(intent.get("id"), str) or not re.fullmatch(r"[a-f0-9]{64}", intent["id"])
                or intent["id"] in consumed or intent["id"] in seen):
            raise Closed("Invalid or duplicate effect reservation")
        key, kind = intent["id"], intent["kind"]
        seen.add(key)
        # Older accounting snapshots can lack a request body. Never synthesize one.
        request = intent.get("request")
        if "request" in intent and (not isinstance(request, dict) or request.get("kind") != kind
                or request.get("run_id") != state["run_id"] or fingerprint(request) != key):
            raise Closed("Invalid effect reservation request")
        # A historical "started" is also uncertain. Only "not_started" proves non-dispatch.
        dispatch = intent.get("dispatch_state", "legacy_unknown")
        if kind == "model" and dispatch not in ("not_started", "dispatched", "started", "legacy_unknown"):
            raise Closed("Invalid model dispatch state")
        path = directory / (key + ".json")
        if path.is_symlink() or path.exists():
            receipt = store.read_receipt(key)
            request = receipt["request"]
            if request.get("kind") != kind:
                raise Closed("Saved receipt differs from the reservation")
            if kind == "model":
                _validate_request(request)
                yield key, request, receipt.get("output"), "saved"
        elif kind == "model":
            if request is not None:
                _validate_request(request)
            status = "pending_unknown" if intent is pending else "abandoned_unknown"
            yield key, request, None, "not_dispatched" if dispatch == "not_started" else status


def usage_report(store, *, history=False):
    """Read operational accounting from a single snapshot without rewriting evidence."""
    state = store.state
    policy = state.get("policy", {})
    actions = state.get("human_actions", [])
    if (not isinstance(policy, dict) or not isinstance(policy.get("reasoning", {}), dict)
            or not isinstance(policy.get("limits", {}), dict) or not _is_count(state.get("ci_wait_seconds", 0))
            or not isinstance(state.get("completed", []), list) or not isinstance(actions, list)
            or any(not isinstance(a, dict) or not isinstance(a.get("action"), str) for a in actions)):
        raise Closed("Invalid usage metadata")
    reasoning = policy.get("reasoning", {})
    budgeted = "tokens" in policy.get("limits", {})
    calls, uncertain, unstarted = [], [], []
    totals = {name: 0 for name in TOKEN_FIELDS}
    observations = {name: 0 for name in TOKEN_FIELDS}
    for identity, request, result, status in model_observations(store):
        if status == "not_dispatched":
            # Only aggregate history can count a legacy intent without attributing
            # a role. A supplied request still needs its budgeted phase.
            legacy_unsent = history and request is None
            if budgeted and not legacy_unsent and (request is None or not request["payload"].get("phase")):
                raise Closed("Missing token reservation role")
            unstarted.append({"effect_id": identity, "status": status})
            continue
        if status in ("pending_unknown", "abandoned_unknown"):
            uncertain.append({"effect_id": identity, "status": "unknown_outcome",
                              "abandoned": status == "abandoned_unknown"})
            continue
        usage, provider = receipt_usage(result, reasoning)
        for name, number in usage.items():
            totals[name] += number
            observations[name] += 1
        calls.append({"effect_id": identity, "item": request.get("item"),
            "attempt": request.get("attempt"), "phase": request["payload"].get("phase"),
            "status": "protocol_error" if result.get("protocol_error") else "recorded",
            "input_bytes": len(canonical(request["payload"])),
            "usage": usage, "provider": provider})
    calls.sort(key=lambda row: row["effect_id"])
    reserved = state["model_calls"]
    if len(calls) + len(uncertain) + len(unstarted) != reserved:
        raise Closed("Model reservations and durable receipt/intent accounting differ")
    extra = {}
    if budgeted:
        from .token_budget import TokenBudget
        ledger = TokenBudget.for_run(store.root, state)
        extra["token_budget"] = ledger.observed(state, calls, uncertain, history=history)
    return {"schema": 1, "run_id": state["run_id"], "revision": state.get("revision", 0), "reserved_calls": reserved,
        "completed_items": len(state.get("completed", [])),
        "owner_actions": dict(Counter(entry["action"] for entry in actions)),
        "ci_wait_seconds": state.get("ci_wait_seconds", 0),
        "recorded_input_bytes": sum(row["input_bytes"] for row in calls),
        "largest_input_bytes": max((row["input_bytes"] for row in calls), default=0),
        "recorded_calls": len(calls), "unknown_outcomes": len(uncertain),
        "not_dispatched": len(unstarted), "not_dispatched_calls": unstarted,
        "protocol_errors": sum(row["status"] == "protocol_error" for row in calls),
        "reported_tokens": totals, "token_observations": observations,
        "calls_without_usage": sum(not row["usage"] for row in calls),
        "provider_reported": True, "billing_ready": False,
        "calls": calls, "uncertain_calls": uncertain, **extra}
