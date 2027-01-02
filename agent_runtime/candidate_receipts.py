"""Reopen the exact consumed observations required for a new release decision."""
from control_plane_core import fingerprint, required_reviews

from . import project_checks, project_evidence, project_repairs
from .io import Closed
from .workflow import snapshot


def remember(engine, phase):
    """Persist only an index. The receipt and the consumed output hash remain authoritative."""
    engine.task.setdefault("proof_receipts", {})[phase] = engine.store.last_effect_id


def _consumed(engine, phase, kind, *, proof=None):
    state, task = engine.state, engine.task
    identity = (proof.get("effect_id") if proof is not None
                else task.get("proof_receipts", {}).get(phase))
    attempt = proof.get("attempt") if proof is not None else task["attempt"]
    if not isinstance(identity, str):
        raise Closed(f"Missing {phase} evidence binding. Restore the original checkpoint.")
    receipt = engine.store.read_receipt(identity)
    request = receipt["request"]
    entry = state["receipts"].get(identity)
    if (not isinstance(entry, dict) or entry.get("kind") != kind or request.get("kind") != kind
            or entry.get("output_hash") != receipt["output_hash"] or "oversized_output_hash" in receipt
            or any(request.get(k) != state[k] for k in ("runtime_hash", "policy_hash"))
            or request.get("item") != task["id"] or type(request.get("attempt")) is not int
            or type(attempt) is not int or not 1 <= attempt <= task["attempt"] or request["attempt"] != attempt
            or not isinstance(request.get("payload"), dict) or request["payload"].get("phase") != phase
            or not isinstance(receipt.get("output"), dict)):
        raise Closed(f"Consumed {phase} evidence does not match the current run and attempt.")
    return request["payload"], receipt["output"]


def _verify(engine, phase, head, expected=None):
    task = engine.task
    payload, report = _consumed(engine, phase, "verify")
    revision = dict(head=head, base=task["base"], spec_hash=task["spec_hash"])
    if (any(payload.get(k) != v or report.get(k) != v for k, v in revision.items())
            or payload.get("external") is not (phase in {"independent_verify", "integration"})
            or (phase != "independent_baseline" and report.get("passed") is not True)
            or (expected is not None and fingerprint(report) != fingerprint(expected))):
        raise Closed(f"Recorded {phase} verification differs from the candidate evidence.")
    if phase == "verify":
        profile = engine.policy["project_workflow"]["production_checks"]
        if payload.get("production_checks") != profile or report.get("production_failures") != []:
            raise Closed("Production receipt does not attest the configured checks.")


def _reproduction(engine, proof):
    # A frozen regression can outlive its attempt. It proves failure on
    # the original unfixed parent, never approval of the current revision.
    payload, report = _consumed(engine, "revision_control", "verify", proof=proof)
    if (fingerprint(report) != proof["receipt"] or report.get("passed") is not False
            or payload.get("spec_hash") != engine.task["spec_hash"]
            or any(payload.get(k) != report.get(k) for k in ("head", "base", "spec_hash"))
            or payload.get("external") is not False
            or sorted(report["junit"]["failed_identities"]) != proof["failed"]
            or engine.repo.parents(report["head"]) != [proof["unfixed_head"]]):
        raise Closed("Recorded reproduction differs from the original correction.")


def _review(engine, role):
    task = engine.task
    payload, response = _consumed(engine, role, "model")
    review = task["role_results"][role]
    original = payload["task"]
    result = response["result"]
    if (response.get("protocol_error") or result.get("verdict") != "ready"
            or any(original.get(k) != task[k] for k in ("head", "base", "spec_hash"))):
        raise Closed(f"Recorded {role} decision is not ready for this candidate.")
    # Resolve compact probe references exactly as for the original decision.
    if project_repairs.separate(engine.policy):
        result = project_evidence.review(task, result, batch=project_repairs.autonomous(engine.policy))
    keys = ["summary", "verdict", "risk", "findings", "acceptance_evidence"]
    if project_checks.enabled(engine.policy):
        keys.extend(("checked_probes", "guard_assessments"))
    if fingerprint([result.get(k) for k in keys]) != fingerprint([review.get(k) for k in keys]):
        raise Closed(f"Recorded {role} result differs from the reviewed decision.")


def require(engine):
    """Validate original records without provider, verifier, or effect replay."""
    task = engine.task
    _verify(engine, "baseline", task["base"], task["baseline"])
    _verify(engine, "independent_baseline", task["independent_baseline"]["head"], task["independent_baseline"])
    _verify(engine, "independent_verify", task["head"], task["candidate_evidence"])
    if engine.policy.get("project_workflow", {}).get("production_checks"):
        _verify(engine, "verify", task["production_checks"][-1]["head"])
    if task.get("integration_evidence"):
        report = task["integration_evidence"]
        _verify(engine, "integration", report["head"], report)
    proofs = task["frozen_tests"].get("repair_proofs", [])
    if not proofs and task.get("repair_proof"):
        proofs = [task["repair_proof"]]
    for proof in proofs:
        _reproduction(engine, proof)
    for role in required_reviews(snapshot(engine)):
        _review(engine, role)
