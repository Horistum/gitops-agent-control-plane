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
TEST_ROLES = {"test_design", "tester"}


def is_project(state, *, allow_legacy=False):
    """Match the indexed single-goal profile used by agentctl init."""
    policy = state["policy"]
    return ((allow_legacy or "project_workflow" in policy)
            and policy.get("context_mode") == "indexed" and policy.get("path_syntax") == SEGMENTS
            and policy["publication"]["kind"] == "local" and policy["execution"]["kind"] == "podman"
            and policy["auto_merge_ceiling"] == "none" and len(state["goal"]["items"]) == 1
            and not state.get("external_budget"))


def _recent_reads(previous, exclude):
    """Reopen recent evidence from this role and revision, never old text or omissions."""
    seen = set(exclude)
    remaining = 40_000
    for entry in reversed(previous.get("entries", [])):
        for path in entry["source_paths"]:
            row = previous["sources"].get(path, {})
            size = row.get("observed_bytes", 0)
            if path in seen or not 0 < size <= remaining:
                continue
            seen.add(path)
            remaining -= size
            yield path


def project_seeds(policy, task, phase, previous, retained, *, repo=None, objective="", policy_hash=None):
    """Use literal owner choices first. Never expand a broad write grant into a source dump."""
    maximum = policy["limits"]["context_bytes"]
    if phase == "developer":
        # Legacy adapters need originals after a lookup. The scoped protocol
        # substitutes nearby excerpts before resolving this list.
        return task.get("working_set", []), maximum
    if phase in TEST_ROLES and repo is not None:
        from .project_test_sources import SEED_BYTES, test_sources
        # A Codex turn is ephemeral. Each must see the actual test conventions
        # and public implementation together, even following a narrow search.
        fixtures = test_sources(repo, policy, task, objective=objective, policy_hash=policy_hash)
        working = task.get("working_set", [])
        # The scoped design receives only region excerpts unless it explicitly
        # requested more. Keep those excerpts separate from test references.
        if phase == "test_design" and task.get("edit_regions"):
            working = []
        seeds = fixtures + working
        fresh = task.get("context", []) + task.get("requested_files", [])
        if phase == "test_design" and not previous and not fresh:
            return seeds, min(maximum, PLAN_SEED_BYTES + SEED_BYTES)
        return seeds + list(_recent_reads(previous, seeds + fresh)), maximum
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


def _known(query, row, seen):
    """A full read covers its excerpts. A partial read cannot cover the full file."""
    name = query.rsplit("#L", 1)[0] if "excerpt" in row else query
    if seen.get(name, {}).get("observed_sha256") == row["sha256"]:
        return True
    if "excerpt" not in row:
        return False
    part = row["excerpt"]
    return any(prior.get("observed_sha256") and prior.get("sha256") == row["sha256"]
               and "excerpt" in prior and other.rsplit("#L", 1)[0] == name
               and prior["excerpt"]["start"] <= part["start"] and prior["excerpt"]["end"] >= part["end"]
               for other, prior in seen.items())


def lookup_stalled(task, previous, sources):
    """Compare actual bytes across the role's window, not the wording/order of requests."""
    activity = task.get("context_activity", [])
    if not previous or not activity or activity[-1]["kind"] != "need_context":
        return False
    seen = previous["sources"]
    for query, row in sources.items():
        if row.get("content") and not _known(query, row, seen):
            return False
    # Give a search one chance to select a secondary hit. The same unopened
    # paths must not keep granting turns when only the search wording changes.
    if (not any(event.get("searches") for event in activity[:-1])
            and any(match["path"] not in seen and match["path"] not in sources
                    and match.get("excerpt") not in seen and match.get("excerpt") not in sources
                    for result in task.get("search_results", {}).values() for match in result["matches"])):
        return False
    # Give a first miss one chance to select another path or a smaller excerpt.
    # A repeated read of supplied text can go directly to the decision turn.
    requested = task.get("requested_files", [])
    return len(activity) > 1 or bool(requested and all(
        sources.get(q, {}).get("content") or
        ("#L" in q and sources.get(q.rsplit("#L", 1)[0], {}).get("content"))
        for q in requested))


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


def protect_delivery(engine, payload, previous):
    """Keep optional lookups from consuming the final verification and review calls."""
    state = engine.state
    retrieval = payload["retrieval"]
    key = "context_followups_remaining"
    phase = payload["phase"]

    def limit_followups(count):
        retrieval[key] = min(retrieval[key], max(0, count))
        if phase in TEST_ROLES:
            retrieval["final_test_turn"] = retrieval[key] == 0

    if phase in TEST_ROLES and lookup_stalled(engine.task, previous, payload["sources"]):
        retrieval["stalled"] = True
        limit_followups(0)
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
        saved = pending["request"]["payload"]["retrieval"][key]
        if type(saved) is not int or not 0 <= saved <= retrieval[key]:
            raise Closed("Invalid follow-up limit in the pending model request")
        limit_followups(saved)
        return
    limits = engine.policy["limits"]
    extra = payload["task"].get("context_rounds", 0) > 0
    reserved = len(downstream_roles(state, phase))
    spare = limits["model_calls"] - state["model_calls"] - 1 - reserved
    if spare < 0:
        raise Closed(f"Insufficient model calls for {phase} and the remaining route. "
                     f"Need {1 + reserved}, remaining {limits['model_calls'] - state['model_calls']}.",
                     code="MODEL_BUDGET_EXHAUSTED")
    limit_followups(spare)
    ledger = engine.store.token_budget
    if ledger is None:
        return
    report = ledger.report()
    remaining = report["remaining"]
    current = ledger.estimate(provider_request({**payload, "effect_id": "0" * 64}))
    reserve = reserve_tokens(ledger, state, phase)
    cap = report["by_role"][phase] if phase in limits["tokens"]["limits"] else None
    if cap is not None:
        limit_followups(cap["remaining"] // current - 1)
    limit_followups((remaining - reserve) // current - 1)
    if retrieval.get("final_test_turn"):
        # The final schema is narrower. Apply both guards to the actual request.
        current = ledger.estimate(provider_request({**payload, "effect_id": "0" * 64}))
    if cap is not None and current > cap["remaining"]:
        # The ledger reports the immutable role cap before the run cap.
        return
    needed = current + reserve
    if extra and needed > remaining:
        raise BudgetExceeded(
            f"Extra {phase} context would use the delivery reserve. Estimated {needed} including "
            f"{reserved} later roles, remaining {remaining}.",
            code="TOKEN_BUDGET_EXHAUSTED",
            details=dict(scope="run", role=phase, estimated=needed, remaining=remaining))
