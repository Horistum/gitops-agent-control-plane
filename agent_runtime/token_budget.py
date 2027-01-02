"""Single-writer token admission ledger for a run and its participating roles.

Hold the run's writer lock across reserve, dispatch and receipt handling. The
effect journal remains authoritative for whether a dispatch can be attempted.
A pending reservation survives interruption and consumes its estimated share
until a receipt or proof of non-dispatch arrives. Cached input is a subset of
input. These are admission estimates, not a provider quota or billing record.
"""
from __future__ import annotations

from pathlib import Path
import re

from control_plane_core import fingerprint

from .io import Closed, atomic_json, canonical, digest, read_json
from .usage import TOKEN_FIELDS, validate_usage

TOKEN_FILE = "token-budget.json"
INCREASE_ACTION = "increase-budget"


class BudgetExceeded(Closed):
    """The next request would exceed a role or run token limit."""


def _count(value, *, minimum=0):
    if type(value) is not int or not minimum <= value <= 10**12:
        raise Closed("Expected a bounded integer token budget")
    return value


def _run_limit(state, policy):
    """Replay only explicit owner grants. The original ledger policy never changes.

    Keeping the grant in the same commit as the owner's decision and any hold
    release avoids a window in which only one of two files has been updated.
    """
    limit, revision = policy["total"], 0
    actions = state.get("human_actions", [])
    if not isinstance(actions, list) or not all(isinstance(row, dict) for row in actions):
        raise Closed("Invalid owner action history", code="TOKEN_LEDGER_MISMATCH")
    for action in actions:
        if action.get("action") != INCREASE_ACTION and "token_budget" not in action:
            continue
        grant = action.get("token_budget")
        if (action.get("action") != INCREASE_ACTION or action.get("authority") != "local-owner"
                or not isinstance(grant, dict) or grant.get("run_id") != policy["scope"]
                or grant.get("policy_hash") != state["policy_hash"]
                or state["policy"]["publication"]["kind"] != "local" or state.get("external_budget")
                or type(grant.get("revision")) is not int or not revision < grant["revision"] < state["revision"]
                or type(grant.get("previous")) is not int or grant["previous"] != limit
                or type(grant.get("charged")) is not int or grant["charged"] < 0
                or action.get("binding") != fingerprint({k: v for k, v in action.items() if k != "binding"})):
            raise Closed("Invalid owner token budget increase", code="TOKEN_LEDGER_MISMATCH")
        revision = grant["revision"]
        limit = _count(grant.get("total"), minimum=max(limit, grant["charged"]) + 1)
    return limit


def _name(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 256 or not value.isprintable():
        raise Closed("Invalid token ledger identifier")
    return value


def _payload(request):
    if isinstance(request, bytes):
        return request
    if isinstance(request, str):
        return request.encode("utf-8")
    return canonical(request)


def _input_size(size):
    # A portable approximation for mixed code and JSON, rounded upwards.
    return max(1, (size + 2) // 3)


def admission_estimate(size, overhead, output_reserve):
    """Price a serialized request size in bytes, without opening a ledger."""
    return _input_size(size) + overhead + output_reserve


def _empty(limit):
    return dict(limit=limit, reserved=0, recorded=0, unknown=0, not_dispatched=0,
                calls_without_usage=0, estimated_tokens=0, charged=0,
                token_observations=dict.fromkeys(TOKEN_FIELDS, 0), **dict.fromkeys(TOKEN_FIELDS, 0))


def _add(row, entry, overhead):
    row["reserved"] += 1
    if entry["status"] == "not_dispatched":
        row["not_dispatched"] += 1
        return
    usage = entry["usage"]
    if entry["status"] == "pending":
        row["unknown"] += 1
    else:
        row["recorded"] += 1
        row["calls_without_usage"] += int(not usage)
    for counter, value in usage.items():
        row[counter] += value
        row["token_observations"][counter] += 1
    # Missing counters retain their allowance. An explicit zero releases it.
    if "input_tokens" not in usage:
        row["estimated_tokens"] += _input_size(entry["size"]) + overhead
    if "output_tokens" not in usage:
        row["estimated_tokens"] += entry["output_reserve"]


class TokenBudget:
    """Persist only request fingerprints, byte sizes, limits and usage counters.

    Use a distinct path per run and require_existing=True on resume. Set scope
    to the run identity. Roles without a cap share only the overall allowance.
    Inputs include the entire serialized provider request, including instructions.
    """

    @classmethod
    def for_run(cls, root, state, *, create=False):
        """Open an opted-in controller ledger. External ledgers belong to the caller."""
        limits = state.get("policy", {}).get("limits", {})
        if "tokens" not in limits:
            return None
        from control_plane_core.schema import validate_instance
        from .contracts import TOKEN_SCHEMA
        settings = limits["tokens"]
        validate_instance(settings, TOKEN_SCHEMA)
        ledger = cls(Path(root) / TOKEN_FILE, scope=state["run_id"], require_existing=not create, **settings)
        ledger._limit = _run_limit(state, ledger._policy)
        if create:
            ledger.check_run(state)
        return ledger

    def __init__(self, path, total, limits, *, output_reserve=1024, overhead=0,
                 scope="default", require_existing=False):
        self.path = Path(path)
        if not isinstance(limits, dict):
            raise Closed("Token limits must map role names to integers")
        self._policy = dict(total=_count(total), limits={_name(k): _count(v) for k, v in limits.items()},
                            output_reserve=_count(output_reserve, minimum=1),
                            overhead=_count(overhead), scope=_name(scope))
        self._limit = total
        if self.path.is_symlink():
            raise Closed("Expected a regular token ledger")
        if require_existing or self.path.exists():
            self._read()
        else:
            self._write({})

    def _write(self, entries):
        document = dict(schema=1, policy=self._policy, entries=entries)
        document["checksum"] = digest(canonical(document))
        if len(canonical(document)) + 1 > 8_000_000:
            raise Closed("Token ledger size limit reached")
        atomic_json(self.path, document)

    def _read(self):
        try:
            document = read_json(self.path)
        except (OSError, ValueError) as exc:
            raise Closed("Token ledger is missing or unreadable") from exc
        if not isinstance(document, dict) or set(document) != {"schema", "policy", "entries", "checksum"}:
            raise Closed("Invalid token ledger document")
        checksum = document.pop("checksum")
        entries = document["entries"]
        if (type(document["schema"]) is not int or document["schema"] != 1 or not isinstance(entries, dict)
                or canonical(document["policy"]) != canonical(self._policy)
                or checksum != digest(canonical(document))):
            raise Closed("Token budget policy or ledger changed")
        for key, entry in entries.items():
            _name(key)
            if (not isinstance(entry, dict)
                    or set(entry) != {"role", "request_hash", "size", "output_reserve", "status", "usage"}
                    or not isinstance(entry["request_hash"], str)
                    or not re.fullmatch(r"[a-f0-9]{64}", entry["request_hash"])
                    or entry["status"] not in ("pending", "recorded", "not_dispatched")
                    or (entry["status"] != "recorded" and entry["usage"])):
                raise Closed("Invalid token reservation")
            _name(entry["role"])
            _count(entry["size"])
            _count(entry["output_reserve"], minimum=1)
            validate_usage(entry["usage"])
        return entries

    def _overhead(self, entries):
        # Learn unreported request overhead (CLI setup and framing) from the
        # highest observed residual. A cheap later call cannot erase that risk.
        overhead = self._policy["overhead"]
        for entry in entries.values():
            if "input_tokens" in entry["usage"]:
                overhead = max(overhead, entry["usage"]["input_tokens"] - _input_size(entry["size"]))
        return overhead

    def _output(self, requested):
        return self._policy["output_reserve"] if requested is None else _count(requested, minimum=1)

    def estimate(self, request, *, output_reserve=None):
        """Return the prospective charge without reserving or dispatching."""
        return admission_estimate(len(_payload(request)), self._overhead(self._read()), self._output(output_reserve))

    def _report(self, entries):
        overhead = self._overhead(entries)
        total = _empty(self._limit)
        roles = {role: _empty(limit) for role, limit in self._policy["limits"].items()}
        for entry in entries.values():
            role = entry["role"]
            if role not in roles:
                roles[role] = _empty(total["limit"])
            _add(roles[role], entry, overhead)
            _add(total, entry, overhead)
        for row in [total, *roles.values()]:
            row["charged"] = row["input_tokens"] + row["output_tokens"] + row["estimated_tokens"]
            row["remaining"] = max(0, row["limit"] - row["charged"])
            row["overrun"] = max(0, row["charged"] - row["limit"])
        return dict(total, by_role=roles, calibrated_overhead=overhead)

    def report(self):
        return self._report(self._read())

    def check_run(self, state):
        """Under the writer lock, reject a lost, reset or unrelated local ledger."""
        entries = self._read()
        expected = {key: {"recorded"} for key, row in state.get("receipts", {}).items()
                    if row["kind"] == "model"}
        for intent in [*state.get("abandoned_effects", []), state.get("pending")]:
            if not intent or intent["kind"] != "model":
                continue
            # A crash can happen on either side of reservation, settlement
            # or a proven non-dispatch. Only not_started can lack a charge.
            expected[intent["id"]] = ({None, "pending", "not_dispatched"}
                                      if intent.get("dispatch_state") == "not_started"
                                      else {"pending", "recorded"})
        if (len(expected) != state["model_calls"] or entries.keys() - expected.keys()
                or any(entries.get(k, {}).get("status") not in allowed for k, allowed in expected.items())):
            raise Closed("Token ledger and model reservations differ", code="TOKEN_LEDGER_MISMATCH")
        # A long-lived controller may predate an owner decision between ticks.
        self._limit = _run_limit(state, self._policy)

    def observed(self, state, calls, uncertain, *, history=False):
        """Project the receipt snapshot without including concurrent later calls."""
        entries = self._read()
        consumed = state.get("receipts", {})
        visible = {}
        for call in calls:
            key = call["effect_id"]
            entry = entries.get(key)
            if (not entry or entry["role"] != call["phase"] or entry["status"] == "not_dispatched"
                    or (key in consumed and entry["status"] != "recorded")
                    or (entry["status"] == "recorded" and entry["usage"] != call["usage"])):
                raise Closed("Token ledger differs from the observed receipt", code="TOKEN_LEDGER_MISMATCH")
            # Store settles before consuming. Only an open intent's durable
            # receipt can legitimately precede its settlement.
            visible[key] = dict(entry, status="recorded", usage=call["usage"])
        for call in uncertain:
            key = call["effect_id"]
            if key not in entries or entries[key]["status"] == "not_dispatched":
                raise Closed("Missing uncertain token reservation", code="TOKEN_LEDGER_MISMATCH")
            visible[key] = dict(entries[key], status="pending", usage={})
        unattributed = 0
        for intent in [*state.get("abandoned_effects", []), state.get("pending")]:
            if not intent or intent["kind"] != "model":
                continue
            key = intent["id"]
            entry = entries.get(key)
            # Uncertain public rows deliberately omit role attribution. Bind
            # every supplied request to its reservation in the original snapshot.
            if (history and entry and "request" in intent
                    and entry["role"] != intent["request"]["payload"].get("phase")):
                raise Closed("Token reservation role differs", code="TOKEN_LEDGER_MISMATCH")
            if key in visible:
                continue
            if history and entry and entry["status"] == "recorded":
                raise Closed("Unsent reservation has a recorded charge", code="TOKEN_LEDGER_MISMATCH")
            if history and intent.get("dispatch_state") == "not_started" and "request" not in intent:
                if not entry:
                    # The intent predates admission. There is no role to infer
                    # and no token charge, only an unstarted reservation.
                    unattributed += 1
                    continue
                role = entry["role"]
            else:
                role = intent["request"]["payload"]["phase"]
            visible[key] = {"role": role, "status": "not_dispatched", "usage": {}}
        report = self._report(visible)
        report["reserved"] += unattributed
        report["not_dispatched"] += unattributed
        return report

    def pending(self, key):
        return self._read().get(_name(key), {}).get("status") == "pending"

    def recorded(self, key):
        return self._read().get(_name(key), {}).get("status") == "recorded"

    def check(self, key, role, request, *, output_reserve=None):
        """Check both caps before saving an intent. False means an existing key.

        A check alone never authorizes dispatch. Re-check the current cost of
        pending work in case another role consumed more than expected.
        """
        return self._admit(key, role, request, output_reserve, persist=False)

    def reserve(self, key, role, request, *, output_reserve=None):
        """Return True only for a newly admitted call. Never repeat a pending call."""
        return self._admit(key, role, request, output_reserve, persist=True)

    def _admit(self, key, role, request, output_reserve, *, persist):
        entries = self._read()
        data = _payload(request)
        entry = dict(role=_name(role), request_hash=digest(data), size=_count(len(data)),
                     output_reserve=self._output(output_reserve), status="pending", usage={})
        previous = entries.get(_name(key))
        pending = previous is not None and previous["status"] == "pending"
        if previous is not None:
            if dict(previous, status="pending", usage={}) != entry:
                raise Closed("Token reservation identity differs from original request")
            if previous["status"] == "recorded" or (persist and pending):
                return False
            if pending:
                # Remove the old charge in this read-only projection so the
                # prospective cost below counts the same reservation once.
                del entries[key]
        report = self._report(entries)
        needed = admission_estimate(entry["size"], report["calibrated_overhead"], entry["output_reserve"])
        # Report the immutable role cap first if both limits would be hit.
        # Uncapped roles only share the run total, including after an increase.
        role_budget = report["by_role"][role] if role in self._policy["limits"] else None
        for scope, row in (("role", role_budget), ("run", report)):
            if row is not None and needed > row["remaining"]:
                raise BudgetExceeded(
                    f"Token limit for {scope} would be exceeded by {role}. "
                    f"Estimated {needed}, remaining {row['remaining']}.",
                    code="TOKEN_BUDGET_EXHAUSTED",
                    details=dict(scope=scope, role=role, estimated=needed, remaining=row["remaining"]))
        if persist:
            entries[key] = entry
            self._write(entries)
        return not pending

    def record(self, key, usage):
        """Settle a durable response, including actual usage above the estimate.

        None denotes a response with no counters. Keep unknown dispatches pending.
        An overrun is always recorded and prevents further admission in that scope.
        """
        return self._settle(key, "recorded", validate_usage({} if usage is None else usage))

    def release(self, key):
        """Release only when the caller can prove that no dispatch occurred."""
        return self._settle(key, "not_dispatched", {})

    def _settle(self, key, status, usage):
        entries = self._read()
        entry = entries.get(_name(key))
        if entry is None:
            raise Closed("Missing token reservation")
        if entry["status"] == status and entry["usage"] == usage:
            return False
        if entry["status"] != "pending":
            raise Closed("Token settlement differs from the original outcome")
        entry.update(status=status, usage=usage)
        self._write(entries)
        return True
