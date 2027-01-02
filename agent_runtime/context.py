"""Bounded retrieval and independent role views, never execution authority."""
import copy
import re

from control_plane_core import fingerprint
from .contracts import normalize_role_output
from .git import EXCERPT_LINES
from .io import Closed, canonical


def context_revision(task, policy_hash):
    return fingerprint({key: task.get(key) for key in ("head", "base", "spec_hash", "goal_hash")} |
                       {"authority": policy_hash})


def observed_lines(sources, path, sha256, first, last):
    """Cover inclusive lines with a full observation or gap-free excerpts of the same blob."""
    intervals = []
    for query, row in sources.items():
        if not row.get("observed_sha256") or row.get("sha256") != sha256:
            continue
        part = row.get("excerpt")
        if not part and query == path:
            return True
        if part and query.rsplit("#L", 1)[0] == path:
            intervals.append((part["start"], part["end"]))
    for start, end in sorted(intervals):
        if start > first:
            break
        first = max(first, end + 1)
        if first > last:
            return True
    return False


def context_limit(task, limits, message):
    """Keep operator diagnostics independent of provider text and repository data."""
    activity = task.get("context_activity", [])
    details = {"rounds_used": task.get("context_rounds", 0), "round_limit": limits["context_rounds"],
               "repairs_used": task.get("repairs", 0), "repair_limit": limits["repairs"],
               "context_requests": sum(event["kind"] == "need_context" for event in activity),
               "invalid_requests": sum(event["kind"] == "context_protocol" for event in activity),
               "provider_protocol_errors": sum(event["kind"] == "protocol" for event in activity)}
    if "test_repairs" in task:
        shift = int(task.get("proof_reserve_used") is True)
        details.update(test_repairs_used=task["test_repairs"], test_repair_limit=limits["repairs"] + shift,
                       repair_limit=limits["repairs"] - shift)
    if "baseline_repairs" in task:
        details.update(baseline_repairs_used=task["baseline_repairs"], baseline_repair_limit=1)
    if activity:
        details["last_round"] = activity[-1]
    return Closed(message, code="CONTEXT_LIMIT", details=details)


def charge_round(task, kind, **counts):
    task["context_rounds"] = task.get("context_rounds", 0) + 1
    task.setdefault("context_activity", []).append({"kind": kind, **counts})


def requested_context(engine, task, phase, output, *, repeat_limit=2):
    """Charge one context round. Only the read-only retrieval can be retried."""
    files, searches, facts = (output[key] for key in ("requested_files", "requested_searches", "requested_facts"))
    reason = None
    if not (files or searches or facts):
        reason = "need_context requires files, literal searches or supported facts"
    elif facts and not engine.github:
        reason = "This run has no GitHub context provider. Use repository files or literal searches only."
    elif any(not re.fullmatch(r"pr:[1-9][0-9]{0,8}", fact) for fact in facts):
        reason = "Supported facts are pr:N in the configured GitHub repository"
    elif any("\n" in term or "\0" in term for term in searches):
        reason = "Search terms must be bounded literal single-line strings"
    charge_round(task, "context_protocol" if reason else "need_context",
                 files=len(files), searches=len(searches), facts=len(facts),
                 unsubmitted_edits=len(output.get("edits", [])))
    if task["memory"][phase]["repeats"] >= repeat_limit:
        raise context_limit(task, engine.policy["limits"], "Context request makes no progress")
    if reason:
        task.setdefault("feedback", []).append({"phase": phase, "kind": "context_protocol", "detail": reason})
        return
    task["context_retrieval"] = {"effect_id": engine.store.last_effect_id, "facts": {}}
    resolve_context(engine, task, phase)


def search_excerpts(results):
    """Only the first match of each literal search is scheduled for a read.

    The remaining locations are navigation hints. A role can still request
    one explicitly, in which case it must be delivered like any other file.
    """
    return [row["matches"][0]["excerpt"] for row in results.values() if row["matches"]]


def resolve_context(engine, task, phase):
    """Recover the request from its model receipt, including after a restart."""
    cursor = task["context_retrieval"]
    identity = cursor["effect_id"]
    receipt = engine.store.read_receipt(identity)
    request = receipt["request"]
    state = engine.state
    expected = {"kind": "model", "policy_hash": state["policy_hash"], "runtime_hash": state["runtime_hash"],
                "epoch": state["effect_epoch"], "item": task.get("id"), "attempt": task.get("attempt")}
    payload = request["payload"]
    original = payload["task"]
    output = normalize_role_output(receipt["output"]["result"])
    if (state["pending"] or receipt["output_hash"] != state["receipts"].get(identity, {}).get("output_hash")
            or any(request.get(key) != value for key, value in expected.items())
            or payload["phase"] != phase or output["verdict"] != "need_context"
            or original.get("turn", 0) + 1 != task["turn"]
            or original.get("context_rounds", 0) + 1 != task["context_rounds"]
            or context_revision(original, state["policy_hash"]) != context_revision(task, state["policy_hash"])):
        raise Closed("Context retrieval no longer matches the original model turn")

    # A transport failure leaves this cursor in the durable tick checkpoint.
    # An authorization failure is a real stop, never feedback for a paid retry.
    if "search_results" not in cursor:
        terms = output["requested_searches"]
        if terms and engine.policy.get("context_mode") == "indexed":
            from .source_index import SourceIndex
            cursor["search_results"] = SourceIndex(engine.repo, task["head"]).search(terms)
        else:
            cursor["search_results"] = engine.repo.search(task["head"], terms)
    observations = cursor["facts"]
    for fact in output["requested_facts"]:
        if fact in observations:
            continue
        if not engine.github:
            raise Closed("GitHub context provider unavailable")
        pull = engine.github.pull(int(fact.split(":")[1]))
        observations[fact] = {key: pull.get(key) for key in ("number", "state", "merged_at", "merge_commit_sha")}
        observations[fact].update(head=pull.get("head", {}).get("sha"), base=pull.get("base", {}).get("sha"),
                                  repository=engine.policy["publication"]["repository"])
    found = cursor["search_results"]
    excerpts = search_excerpts(found)
    requested = list(dict.fromkeys(output["requested_files"] + excerpts))
    from .project_context import is_project, requested_windows
    if requested and is_project(state):
        required = len(set(task.get("context", [])))
        slots = engine.policy["limits"]["context_files"] - required
        if phase == "developer" and state["policy"]["project_workflow"].get("coordinated_review") == "v1":
            # Searches append incidental matches after explicit requests. Use
            # the same spare slot count for splitting the explicit prefix.
            direct = list(dict.fromkeys(output["requested_files"]))
            prefix, _, _ = requested_windows(direct, slots - (len(requested) - len(direct)))
            task["context_activity"][-1]["direct_count"] = len(prefix)
        requested, split, rejected = requested_windows(requested, slots)
        if split or rejected:
            task["context_activity"][-1].update(split=split, rejected=rejected)
        if rejected:
            task["context_activity"][-1]["kind"] = "context_protocol"
            task.setdefault("feedback", []).append({
                "phase": phase, "kind": "context_protocol",
                "detail": f"Skipped {rejected} reversed or over-capacity ranges. Request smaller ordered "
                          f"file#L1-L100 excerpts of at most {EXCERPT_LINES} lines each."})
    task.update(search_results=found, external_facts=observations, requested_files=requested)
    task.pop("context_retrieval")


def _sample(rows, budget=4000, *, total=None):
    """Keep whole records in deterministic order and make omissions explicit."""
    result = []
    for row in rows:
        budget -= len(canonical(row)) + 1
        if budget < 0:
            break
        result.append(row)
    count = len(rows) if total is None else total
    return {"sample": result, "total": count, "omitted": count - len(result)}


def _observation(receipt, *, mismatch=None):
    junit = receipt.get("junit", {})
    summary = {k: receipt.get(k) for k in ("head", "base", "spec_hash", "passed")}
    summary["observation_hash"] = fingerprint(receipt)
    summary["junit"] = {"executed": len(junit.get("executed_identities", []))}
    focus = None
    if mismatch:
        # A missing feature often fails every probe on the base. Expected
        # assertion traces must not push the actual harness errors out of view.
        focus = set(junit.get("error_identities", []))
        focus.update(test for group in mismatch.values() for test in group["sample"])

    for key in ("failed_identities", "error_identities", "skipped_identities"):
        rows = junit.get(key, [])
        names = rows if focus is None else [name for name in rows if name in focus]
        summary["junit"][key] = _sample(names, 1200, total=len(rows))
    details = junit.get("details", {})
    selected = sorted(details if focus is None else details.keys() & focus)
    summary["junit"]["details"] = _sample(
        [{"id": name, "detail": details[name][-500:]} for name in selected], 2400, total=len(details))
    commands = receipt.get("commands", [])
    summary["exit_codes"] = [c["exit_code"] for c in commands]
    summary["command_failures"] = _sample([
        {"index": i, "stdout": c.get("diagnostic", "")[-300:], "stderr": c.get("stderr_diagnostic", "")[-300:]}
        for i, c in enumerate(commands) if c["exit_code"]], 2400)
    cli = receipt.get("cli", {})
    summary["cli_failures"] = _sample(sorted(k for k, v in cli.items() if not v["passed"]), 1000)
    return summary


def summarize_mismatch(groups):
    """Keep only bounded, deterministic samples of failed negative control checks."""
    return {name: _sample(sorted(values), 1200) for name, values in groups.items()}


def _feedback(row, phase, *, correcting=False):
    out = {k: row[k] for k in ("phase", "kind", "head", "selected_item", "verdict") if k in row}
    if row.get("kind") == "previous_edit_rejected":
        out["path"] = row["path"]
    for key in ("summary", "detail", "reason"):
        if row.get(key):
            out[key] = row[key][:1200]
    if "observation" in row:
        mismatch = (row["test_mismatch"] if phase == "tester" and row.get("kind") == "baseline_mismatch"
                    and (correcting or row.get("repair_counter") == "baseline_repairs") else None)
        out["observation"] = _observation(row["observation"], mismatch=mismatch)
    if phase == "tester" and "test_mismatch" in row:
        out["test_mismatch"] = row["test_mismatch"]
    if "findings" in row:
        out["findings"] = _sample([{**v, "description": v["description"][:800]} for v in row["findings"]])
    if "checks" in row:
        out["checks"] = _sample(row["checks"].get("repair_checks", []))
    if "obligations" in row:
        out["obligations"] = _sample([r for r in row["obligations"]["rows"] if r["status"] == "failed"])
    return out


def role_view(task, phase):
    """Project only role data. Full records remain authoritative in private state."""
    if phase == "chief_plan" and task.get("consultation"):
        # No cross-review conclusions or private proposal bodies in the referral.
        keys = ("id", "attempt", "turn", "phase", "head", "base", "spec_hash", "risk", "repairs",
                "test_repairs", "proof_reserve_used", "baseline_repairs", "resume_phase", "hold_kind", "approvable", "retryable")
        result = {key: task[key] for key in keys if key in task}
        result["plan"] = _sample(task.get("plan", []), 2500)
        result["working_set"] = _sample(task.get("working_set", []), 2500)
        return result
    fields = ("id", "goal_id", "goal_hash", "phase", "base", "head", "spec_hash", "risk", "context",
              "attempt", "repairs", "test_repairs", "proof_reserve_used", "baseline_repairs", "turn", "context_rounds",
              "working_set", "critical", "completed_phases",
              "requested_files", "search_results", "external_facts", "production_head", "candidate_critical_paths",
              "resume_phase", "hold_kind", "approvable", "retryable", "last_result")
    if phase != "challenge_review":
        fields += ("plan", "test_design")
    value = {key: task[key] for key in fields if key in task}
    for key in ("baseline", "independent_baseline", "candidate_evidence", "integration_evidence"):
        if task.get(key):
            value[key] = _observation(task[key])
    for key in ("acceptance", "obligations"):
        if task.get(key):
            evidence = task[key]
            value[key] = {k: v for k, v in evidence.items() if k != "rows"}
            value[key].update(evidence_hash=fingerprint(evidence), rows=_sample(evidence["rows"], 8000))
    if task.get("proposed_tests"):
        tests = task["proposed_tests"]
        value["proposed_tests"] = {"proposal_hash": fingerprint(tests),
                                   "paths": _sample([e["path"] for e in tests["edits"]]),
                                   "bindings": _sample(tests["bindings"])}
    feedback = task.get("feedback", [])
    # A resolved check must never displace a later review or owner correction.
    feedback = [row for row in feedback if row.get("kind") != "production_checks"
                or (phase == "developer" and row.get("head") == task.get("head"))]
    if phase == "architect_accept" and (task.get("coverage_review") or task.get("review_checkpoint")):
        feedback = [row for row in feedback if row.get("phase") == phase and row.get("kind") == "context_protocol"]
    if phase in {"reviewer", "challenge_review", "tester"}:
        visible = {"tester", "independent_baseline"} if phase == "tester" else {phase}
        feedback = [row for row in feedback if row.get("phase") in visible]
    if feedback:
        value.update(feedback_hash=fingerprint(feedback), earlier_feedback_count=max(0, len(feedback) - 3))
    recent = feedback[-3:]
    correcting = phase == "tester" and bool(task.get("test_correction"))
    if correcting:
        index = task["test_correction"].get("feedback_index")
        mismatch = (task["feedback"][index] if type(index) is int and 0 <= index < len(task["feedback"])
                    else next((r for r in reversed(feedback) if "test_mismatch" in r), None))
        if mismatch and mismatch in feedback and mismatch not in recent:
            recent = [mismatch, *recent[-2:]]
    if phase == "developer" and len(feedback) > 3:
        # Further protocol or retrieval rounds must not evict the correction.
        correction = next((row for row in reversed(feedback) if row.get("phase") == "owner"
                           or row.get("kind") == "production_checks"), None)
        if correction and correction not in recent:
            recent = [correction, *recent[-2:]]
    if phase == "developer" and (task.get("supplement") or {}).get("cases"):
        from .project_coordination import developer_feedback
        recent = [developer_feedback(row, task["supplement"]) for row in recent]
    value["feedback"] = [_feedback(row, phase, correcting=correcting) for row in recent]
    return copy.deepcopy(value)
