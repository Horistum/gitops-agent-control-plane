"""Context for one local project goal. No source or spend authority lives here."""
from __future__ import annotations

from control_plane_core import risk_rank

from .contracts import ROLE_SCHEMAS
from .io import Closed
from .paths import SEGMENTS, edit_scope, may_write
from .planning import workflow_path
from .reasoning import provider_request
from .token_budget import BudgetExceeded

# Speculative reads are narrower than the normal window. An explicit request
# can still use the full owner-configured allowance on the next turn.
PLAN_SEED_FILES = 6
PLAN_SEED_BYTES = 48_000


def is_project(state, *, allow_legacy=False):
    """Match the indexed single-goal profile used by agentctl init."""
    policy = state["policy"]
    return ((allow_legacy or "project_workflow" in policy)
            and policy.get("context_mode") == "indexed" and policy.get("path_syntax") == SEGMENTS
            and policy["publication"]["kind"] == "local" and policy["execution"]["kind"] == "podman"
            and policy["auto_merge_ceiling"] == "none" and len(state["goal"]["items"]) == 1
            and not state.get("external_budget"))


def project_seeds(policy, task, phase, previous, retained):
    """Use literal owner choices first. Never expand a broad write grant into a source dump."""
    maximum = policy["limits"]["context_bytes"]
    if phase == "developer":
        # Legacy adapters need originals after a lookup. The scoped protocol
        # substitutes nearby excerpts before resolving this list.
        return task.get("working_set", []), maximum
    if (previous or task.get("context") or task.get("requested_files")
            or phase not in {"architect", "test_design", "chief_plan"}):
        return retained, maximum
    if phase == "architect":
        scope = edit_scope(policy, tester=False)
        candidates = [p for p in policy["allowed_paths"]
                      if not any(c in p for c in "*?[") and "#L" not in p and may_write(p, **scope)]
    else:
        candidates = task.get("working_set", [])
    return candidates[:PLAN_SEED_FILES], min(maximum, PLAN_SEED_BYTES)


def read_sources(repo, head, paths, omitted, maximum):
    """Do not spend a second slot or byte allowance on text already supplied in full."""
    sources = repo.context(head, paths, maximum)
    if omitted or any(row.get("omitted") for row in sources.values()):
        # Only repack under pressure. A range is a useful fallback when the
        # whole file did not fit. Preserve explicit order for remaining paths.
        duplicates = {q for q, row in sources.items() if row.get("excerpt")
                      and "content" in sources.get(q.rsplit("#L", 1)[0], {})}
        if duplicates:
            ordered = [q for q in paths if q not in duplicates] + omitted
            size = len(paths)
            sources = repo.context(head, ordered[:size], maximum)
            omitted = ordered[size:]
    return sources, omitted


def compact_memory(previous, sources):
    """Send notes and provenance, not duplicate file metadata. Keep the durable checkpoint intact."""
    if not previous:
        return previous
    visible = {k: v for k, v in previous["sources"].items() if "content" not in sources.get(k, {})}
    return {**previous, "sources": visible}


def downstream_roles(state, phase):
    """Count the next normal path with the same reducer as the controller."""
    policy = state["policy"]
    task = state.get("task") or {}
    item, = state["goal"]["items"]
    carried = state.get("carried_risks", {}).get(item["id"], "low")
    route = workflow_path(
        start="baseline" if phase == "discovery" else phase,
        risk=task.get("risk") or max((item["risk"], carried), key=risk_rank),
        adaptive=policy.get("adaptive_agent_graph", True), challenge=policy["challenge"],
        critical=task.get("critical", False), return_phase=task.get("risk_gate_return"))
    frozen = task.get("frozen_tests") or state.get("carried_tests", {}).get(item["id"])
    return [role for role in route[1:] if role in ROLE_SCHEMAS and not (role == "tester" and frozen)]


def reserve_tokens(ledger, state, phase):
    """Admission floor only. Future sources, responses, escalation and repairs can cost more."""
    from .project_edits import scoped_provider
    scoped = is_project(state) and scoped_provider(state["policy"])
    def request(role):
        payload = {"phase": role, "goal": state["goal"]}
        if scoped and role in {"architect", "developer"}:
            payload["retrieval"] = {"edit_protocol": "regions/v1"}
        return provider_request(payload)
    return sum(ledger.estimate(request(role)) for role in downstream_roles(state, phase))


def protect_delivery(engine, payload):
    """Keep optional lookups from consuming the final verification and review calls."""
    state = engine.state
    retrieval = payload["retrieval"]
    key = "context_followups_remaining"
    retrieval["guidance"] = (
        "Use supplied content first. Inventory, omissions and prior hashes are not file contents. "
        "Batch essential lookups in one request. Do not repeat unchanged requests or ask for test execution. "
        "If no follow-up remains, decide from available evidence or report a concrete blocker."
    )
    pending = state.get("pending")
    if pending and pending["kind"] == "model":
        # Replay recalculates the entire prompt against the saved revision.
        # Only the prior *estimate* must be frozen: the ledger and call count
        # now include this reservation. Store still verifies exact identity.
        previous = pending["request"]["payload"]["retrieval"][key]
        if type(previous) is not int or not 0 <= previous <= retrieval[key]:
            raise Closed("Invalid follow-up limit in the pending model request")
        retrieval[key] = previous
        return
    phase = payload["phase"]
    limits = engine.policy["limits"]
    extra = payload["task"].get("context_rounds", 0) > 0
    reserved = len(downstream_roles(state, phase))
    spare = limits["model_calls"] - state["model_calls"] - 1 - reserved
    if spare < 0:
        raise Closed(f"Insufficient model calls for {phase} and the remaining route. "
                     f"Need {1 + reserved}, remaining {limits['model_calls'] - state['model_calls']}.",
                     code="MODEL_BUDGET_EXHAUSTED")
    retrieval[key] = min(retrieval[key], max(0, spare))
    ledger = engine.store.token_budget
    if ledger is None:
        return
    remaining = ledger.report()["remaining"]
    current = ledger.estimate(provider_request({**payload, "effect_id": "0" * 64}))
    needed = current + reserve_tokens(ledger, state, phase)
    if extra and needed > remaining:
        raise BudgetExceeded(
            f"Extra {phase} context would use the delivery reserve. Estimated {needed} including "
            f"{reserved} later roles, remaining {remaining}.",
            code="TOKEN_BUDGET_EXHAUSTED",
            details=dict(scope="run", role=phase, estimated=needed, remaining=remaining))
    # An estimate, not a promise. Re-check the actual new payload before every dispatch.
    retrieval[key] = min(retrieval[key], max(0, (remaining - needed) // current))
