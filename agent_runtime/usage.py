"""Receipt-derived operational accounting, deliberately not an invoice ledger."""
from __future__ import annotations

from collections import Counter

from control_plane_core import CoreError, TOKEN_FIELDS, validate_usage as _validate_usage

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
    if details:
        if not usage or any(type(n) is not int or not 0 <= n <= 10**12 for n in details.values()):
            raise Closed("Invalid Codex token detail counters")
        provider = {**provider, "codex_usage_details": details}
    return usage, provider


def usage_report(store):
    """Read only receipt identities reachable from one atomic state snapshot.

    A pending receipt may become durable while reading. It can replace that
    snapshot's unknown reservation, never add a later operation to the report.
    """
    state = store.state
    reasoning = state.get("policy", {}).get("reasoning", {})
    direct_codex = reasoning.get("kind") == "codex" and reasoning.get("worker") is None
    calls = []
    totals = {name: 0 for name in TOKEN_FIELDS}
    observations = {name: 0 for name in TOKEN_FIELDS}
    identities = set(state.get("receipts", {}))
    for intent in [*state.get("abandoned_effects", []), state.get("pending")]:
        if intent and (store.root / "receipts" / (intent["id"] + ".json")).exists():
            identities.add(intent["id"])
    for identity in sorted(identities):
        path = store.root / "receipts" / (identity + ".json")
        receipt = store.read_receipt(path.stem)
        request = receipt["request"]
        if identity in state.get("receipts", {}):
            consumed = state["receipts"][identity]
            if (not isinstance(consumed, dict) or consumed.get("kind") != request.get("kind")
                    or consumed.get("output_hash") != receipt["output_hash"]):
                raise Closed("Consumed receipt differs from the recorded state")
        if request.get("kind") != "model":
            continue
        result = receipt["output"]
        if not isinstance(result, dict):
            raise Closed("Model receipt output must be an object")
        provider = result.get("provider", {})
        if direct_codex:
            # Older CLI receipts stored the entire turn.completed usage object.
            # Only project it after Store has verified the original bytes.
            usage, provider = codex_usage(result.get("usage", {}), provider)
        else:
            usage = validate_usage(result.get("usage", {}))
        for name, number in usage.items():
            totals[name] += number
            observations[name] += 1
        calls.append({"effect_id": path.stem, "item": request.get("item"),
            "attempt": request.get("attempt"), "phase": request["payload"].get("phase"),
            "status": "protocol_error" if result.get("protocol_error") else "recorded",
            "input_bytes": len(canonical(request["payload"])),
            "usage": usage, "provider": provider})
    recorded = {row["effect_id"] for row in calls}
    uncertain, unstarted = [], []
    for intent in [*state.get("abandoned_effects", []), state.get("pending")]:
        if intent and intent["kind"] == "model" and intent["id"] not in recorded:
            if intent.get("dispatch_state") == "not_started":
                unstarted.append({"effect_id": intent["id"], "status": "not_dispatched"})
                continue
            uncertain.append({"effect_id": intent["id"], "status": "unknown_outcome",
                              "abandoned": intent is not state.get("pending")})
    reserved = state["model_calls"]
    if len(calls) + len(uncertain) + len(unstarted) != reserved:
        raise Closed("Model reservations and durable receipt/intent accounting differ")
    extra = {}
    if "tokens" in state.get("policy", {}).get("limits", {}):
        from .token_budget import TokenBudget
        ledger = TokenBudget.for_run(store.root, state)
        extra["token_budget"] = ledger.observed(state, calls, uncertain)
    return {"schema": 1, "run_id": state["run_id"], "revision": state.get("revision", 0), "reserved_calls": reserved,
        "completed_items": len(state.get("completed", [])),
        "owner_actions": dict(Counter(entry["action"] for entry in state.get("human_actions", []))),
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
