"""A single evidence referral before the first source proposal on a local project."""
from control_plane_core import fingerprint

from . import project_repairs
from .context import context_revision, observed_lines
from .contracts import normalize_role_output
from .io import Closed
from .project_windows import blank_extension, read_windows


def eligible(state):
    """Pure check for routing and forecasting. An actual dispatch also checks the receipt."""
    task, policy = state["task"], state["policy"]
    if (not project_repairs.autonomous(policy) or not project_repairs.available(policy, task, "developer")
            or task["attempt"] != 1 or task["risk"] not in {"low", "medium"}
            or task["head"] != task["base"] or task["base"] != state["base"]
            or not task.get("working_set") or not task.get("edit_regions")
            or task["edit_regions"]["head"] != task["head"]
            or any(state.get(key) for key in ("project_draft", "recovery_binding", "carried_tests"))
            or any(task.get(key) for key in ("critical", "candidate_critical_paths", "merge_sha", "revision_hunks",
                                            "proposal", "current_regions", "frozen_tests", "supplement",
                                            "test_repairs", "baseline_repairs", "consultations"))):
        return False

    # A rejected planning anchor cannot have changed a source. Its charge
    # stays spent. No other repair can enter through the first-edit route.
    feedback = task["feedback"]
    if len(feedback) != task["repairs"] or any(
            row.get("kind") != "anchor" or row.get("phase") != "architect"
            or row.get("repair_target") != "architect" or row.get("repair_counter") != "repairs"
            for row in feedback):
        return False
    roles = task["role_results"]
    for phase in ("architect", "test_design", "developer"):
        row = roles.get(phase, {})
        if (row.get("verdict") != ("blocked" if phase == "developer" else "ready")
                or any(row.get(k) != task[k] for k in ("head", "base", "spec_hash"))):
            return False
    findings = roles["developer"]["findings"]
    if not findings or any(f["kind"] != "evidence" or f["severity"] != "high" for f in findings):
        return False
    expected = dict(phase="developer", attempt=1, turn=task["turn"], head=task["head"],
                    kinds=["evidence"], severities=["high"], findings_hash=fingerprint(findings))
    memory = task.get("memory", {}).get("developer", {})
    return (state.get("approval_findings") == {task["id"]: [expected]}
            and memory.get("revision") == context_revision(task, state["policy_hash"])
            and memory.get("turn_id") == str(task["turn"]))


def check_receipt(engine, issue):
    """Bind the refusal to the consumed effect before paying for the chief."""
    task, state = engine.task, engine.state
    identity = issue.get("evidence_id")
    record = state["receipts"].get(identity, {})
    if record.get("kind") != "model" or not eligible(state):
        raise Closed("Developer evidence referral no longer matches the original attempt.")
    receipt = engine.store.read_receipt(identity)
    request = receipt["request"]
    payload = request["payload"]
    result = normalize_role_output(receipt["output"]["result"])
    original = task["role_results"]["developer"]
    if (record["output_hash"] != receipt["output_hash"] or request["kind"] != "model"
            or request["item"] != task["id"] or request["attempt"] != task["attempt"]
            or request["turn"] != task["turn"] - 1 or payload["phase"] != "developer"
            or any(request[k] != state[k] for k in ("runtime_hash", "policy_hash"))
            or any(payload["task"][k] != task[k] for k in ("base", "head", "spec_hash"))
            or result.get("edits") or result.get("replacements")
            or any(result[k] != original[k] for k in ("summary", "risk", "verdict", "findings", "acceptance_evidence"))):
        raise Closed("Developer evidence referral differs from its receipt.")


def new_evidence(engine, issue, reads):
    """Reject missing, omitted and already delivered reads, including equivalent selectors."""
    if not reads:
        return False
    task, limits = engine.task, engine.policy["limits"]
    seen = task["memory"]["developer"]["sources"]
    paths = list(dict.fromkeys(task.get("context", []) + reads))[:limits["context_files"]]
    remaining = limits["context_bytes"] - issue["retry_region_bytes"]
    sources, _ = read_windows(engine.repo, task["head"], paths, [], remaining)
    for query, row in sources.items():
        if not row.get("content", "").strip():
            continue
        part = row.get("excerpt")
        path = query.rsplit("#L", 1)[0] if part else query
        first, last = (part["start"], part["end"]) if part else (1, len(row["content"].splitlines()))
        if (not observed_lines(seen, path, row["sha256"], first, last)
                and not blank_extension(engine.repo, task["head"], query, row, seen)):
            return True
    return False
