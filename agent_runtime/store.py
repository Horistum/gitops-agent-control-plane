"""Single-writer state, immutable effect receipts and explicit uncertain calls."""
from __future__ import annotations

import copy
from datetime import datetime, timezone
from pathlib import Path
import re
import control_plane_core
import agent_worker
from control_plane_core import fingerprint, model_call_action
from .archive import externalize, hydrate
from .io import Closed, NotDispatched, atomic_json, canonical, digest, read_json


MAX_STATE_BYTES = 64_000_000
MAX_RECEIPT_BYTES = 8_000_000
# These write nothing outside the run directory. An interrupted or refused one is a note, not a lock.
LOCAL_EFFECTS = frozenset({"commit", "negative-control-commit", "refresh-base", "verify"})


def _size(value):
    # atomic_json writes a final newline, included by read_json's file limit.
    return len(canonical(value)) + 1


def _record_result(path, request, result):
    value = {"request": request, "output": result, "output_hash": fingerprint(result)}
    if _size(value) > MAX_RECEIPT_BYTES:
        # The call completed. Commit a bounded, replayable failure rather than
        # lose the outcome or publish an unreadable receipt after dispatch.
        if request["kind"] == "verify":
            output = {"verification_error": {"code": "VERIFICATION_RESULT_TOO_LARGE",
                      "message": "Verification result exceeds durable receipt limit"}}
        else:
            output = {"protocol_error": "Effect result exceeds durable receipt limit"}
        value = {"request": request, "output": output, "output_hash": fingerprint(output),
                 "oversized_output_hash": value["output_hash"]}
        if _size(value) > MAX_RECEIPT_BYTES:
            raise Closed("Effect request exceeds durable receipt limit", code="RECEIPT_LIMIT")
    atomic_json(path, value)
    return value


def runtime_fingerprint():
    roots = [Path(__file__).parent, Path(control_plane_core.__file__).parent, Path(agent_worker.__file__).parent]
    files = {root.name + "/" + path.relative_to(root).as_posix(): digest(path.read_bytes())
             for root in roots for path in sorted(root.rglob("*.py"))}
    return fingerprint(files)


def validate_authority(state):
    from .contracts import validate_configuration
    validate_configuration(state["policy"], state["goal"])
    if state["policy_hash"] != fingerprint({"policy": state["policy"], "goal": state["goal"]}):
        raise Closed("Saved authority snapshot changed", code="AUTHORITY_CHANGED")


class Store:
    def __init__(self, root, state=None):
        self.root = Path(root)
        self.path = self.root / "state.json"
        self.state = state if state is not None else read_json(self.path, maximum=MAX_STATE_BYTES)
        if not isinstance(self.state, dict):
            raise Closed("Run state must be a JSON object")
        if state is None:
            hydrate(self.root, self.state)
        self.last_effect_id = None
        self.after_receipt = lambda _: None  # Fault-injection seam; never policy input.

    def save(self, *, reserve=0):
        changes = {"revision": self.state.get("revision", 0) + 1,
                   "updated_at": datetime.now(timezone.utc).isoformat(),
                   "history": self.state.get("history", [])[-1000:]}
        if self.state.get("task"):
            changes["phase"] = self.state["task"]["phase"]
        snapshot = {**self.state, **changes}
        externalize(self.root, snapshot, reserve_attempt=reserve > 0)
        if _size(snapshot) + reserve > MAX_STATE_BYTES:
            raise Closed("Run state exceeds durable size budget", code="STATE_LIMIT")
        atomic_json(self.path, snapshot)
        self.state.update(changes)

    def read_receipt(self, identity):
        if not re.fullmatch(r"[0-9a-f]{64}", identity):
            raise Closed("Invalid effect identity")
        try:
            value = read_json(self.root / "receipts" / (identity + ".json"), maximum=MAX_RECEIPT_BYTES)
        except FileNotFoundError:
            raise Closed("Recorded effect receipt is missing; restore evidence before continuing", code="RECEIPT_MISSING") from None
        if not isinstance(value, dict):
            raise Closed("Effect receipt must be an object")
        request = value.get("request")
        if (not isinstance(request, dict) or fingerprint(request) != identity
                or request.get("run_id") != self.state["run_id"]
                or value.get("output_hash") != fingerprint(value.get("output"))):
            raise Closed("Effect receipt provenance or content differs")
        return value

    def recover_model_receipt(self, identity, recover):
        """Promote an exact completed worker journal without provider preparation."""
        pending = self.state.get("pending") or {}
        if pending.get("kind") != "model" or pending.get("id") != identity:
            raise Closed("Worker recovery must name the current pending model effect")
        request = pending.get("request")
        task = self.state.get("task") or {}
        expected = {"kind": "model", "policy_hash": self.state["policy_hash"],
                    "runtime_hash": self.state["runtime_hash"], "run_id": self.state["run_id"],
                    "epoch": self.state["effect_epoch"], "item": task.get("id"),
                    "attempt": task.get("attempt"), "turn": task.get("turn", 0)}
        if (not isinstance(request, dict) or fingerprint(request) != identity
                or any(request.get(key) != value for key, value in expected.items())):
            raise Closed("Worker recovery request authority or attempt differs")
        path = self.root / "receipts" / (identity + ".json")
        if path.exists():
            return self.read_receipt(identity)
        if identity in self.state.get("receipts", {}):
            raise Closed("Recorded effect receipt is missing; restore it instead of repeating the effect", code="RECEIPT_MISSING")
        if not callable(recover):
            return None
        result = recover({**request["payload"], "effect_id": identity})
        if result is None:
            return None
        if not isinstance(result, dict):
            raise Closed("Recovered worker receipt output must be an object")
        _record_result(path, request, result)
        return self.read_receipt(identity)

    def _request(self, kind, payload):
        task = self.state.get("task") or {}
        return {"kind": kind, "payload": payload, "policy_hash": self.state["policy_hash"],
                "runtime_hash": self.state["runtime_hash"], "run_id": self.state["run_id"],
                "epoch": self.state["effect_epoch"], "item": task.get("id"),
                "attempt": task.get("attempt"), "turn": task.get("turn", 0)}

    def recorded_output(self, kind, payload):
        """Read a consumed prerequisite without starting or replaying an effect."""
        request = self._request(kind, payload)
        identity = fingerprint(request)
        recorded = self.state.get("receipts", {}).get(identity)
        if not recorded or recorded.get("kind") != kind:
            raise Closed("Required prior effect has no recorded outcome")
        value = self.read_receipt(identity)
        if (value["request"] != request or value["output_hash"] != recorded["output_hash"]
                or "oversized_output_hash" in value):
            raise Closed("Prior effect receipt differs or cannot be reused")
        return copy.deepcopy(value["output"])

    def recorded(self, identity):
        return (self.root / "receipts" / (identity + ".json")).exists()

    def release(self, reason):
        """Drop an intent that nobody has to wait for any more. Its record stays."""
        pending = self.state["pending"]
        self.state.setdefault("abandoned_effects", []).append({**pending, "released": reason})
        self.state["pending"] = None
        if pending["kind"] not in LOCAL_EFFECTS:
            self.state["effect_epoch"] += 1  # The same write gets a new identity if it is decided again.

    def effect(self, kind, payload, perform, *, prepare=None, recover=None):
        request = self._request(kind, payload)
        identity = fingerprint(request)
        receipt = self.root / "receipts" / (identity + ".json")
        pending = self.state.get("pending")
        if pending and pending["id"] != identity:
            if pending["kind"] not in LOCAL_EFFECTS:
                raise Closed("A different effect remains pending; reconcile it first")
            self.release("superseded by " + kind)
            pending = None
        if kind == "model" and pending and not receipt.exists():
            self.recover_model_receipt(identity, recover)
        if receipt.exists():
            value = self.read_receipt(identity)
            if value.get("request") != request:
                raise Closed("Effect receipt provenance or content differs")
            result = value["output"]
        else:
            if identity in self.state.get("receipts", {}):
                raise Closed("Recorded effect receipt is missing; restore it instead of repeating the effect", code="RECEIPT_MISSING")
            if kind == "model" and model_call_action(receipt_available=False,
                    dispatch_state=pending.get("dispatch_state", "legacy_unknown") if pending else "not_started") == "hold":
                raise Closed("Indeterminate model call; explicit retry-effect must name " + identity, code="MODEL_OUTCOME_UNKNOWN")
            # Leave space for a bounded terminal receipt even on oversized
            # output. Reject before preparation, reservation or dispatch.
            if _size(request) + 512 > MAX_RECEIPT_BYTES:
                raise Closed("Effect request exceeds durable receipt limit", code="RECEIPT_LIMIT")
            if not pending:
                if kind == "model" and self.state["model_calls"] >= self.state["policy"]["limits"]["model_calls"]:
                    raise Closed("Model call budget exhausted", code="MODEL_BUDGET_EXHAUSTED")
                # No provider can be called during preparation. Resolve credentials
                # before reserving; a receipt replay never needs current credentials.
                if prepare is not None:
                    prepare()
                if kind == "model":
                    self.state["model_calls"] += 1
                self.state["pending"] = {"id": identity, "kind": kind, "request": request}
                if kind == "model":
                    self.state["pending"]["dispatch_state"] = "not_started"
                try:
                    # Reserve room for the result plus controller bookkeeping
                    # before an irreversible or chargeable action can start.
                    self.save(reserve=MAX_RECEIPT_BYTES + 64_000)
                except Closed:
                    self.state["pending"] = None
                    if kind == "model":
                        self.state["model_calls"] -= 1
                    raise
            elif kind == "model" and prepare is not None:
                prepare()
            if kind == "model":
                self.state["pending"]["dispatch_state"] = "dispatched"
                self.save()
            try:
                result = perform(identity)
            except NotDispatched:
                if kind == "model":
                    self.state["pending"]["dispatch_state"] = "not_started"
                    self.save()
                raise
            value = _record_result(receipt, request, result)
            result = value["output"]
            self.after_receipt(identity)
        if not pending or pending["id"] == identity:
            self.state["pending"] = None
        self.state.setdefault("receipts", {})[identity] = {"kind": kind, "output_hash": fingerprint(result)}
        # Receipt consumption and the resulting phase transition are persisted
        # together by the controller; a crash before save reuses this receipt.
        if "oversized_output_hash" in value and kind != "verify":
            raise Closed("Effect result exceeds durable receipt limit", code="RECEIPT_LIMIT")
        self.last_effect_id = identity
        return copy.deepcopy(result)
