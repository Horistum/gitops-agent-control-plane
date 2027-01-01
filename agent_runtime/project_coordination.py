"""Collect independent reviews of one candidate before requesting a correction.

An early architecture review is advisory. It never advances the workflow or
creates release evidence. Re-run every required review after a repair.
"""
from __future__ import annotations

from copy import copy, deepcopy

from control_plane_core import fingerprint

from . import project_checks, project_repairs
from .io import Closed
from .project_context import downstream_roles, reserve_request
from .reasoning import provider_request


def _blocking(result):
    return [f for f in result["findings"] if f["severity"] in {"medium", "high", "critical"}]


def _gaps(result):
    return [row for row in result["acceptance_evidence"] if row["status"] == "gap"]


def _proof_findings(result):
    """Bind the reviewer and its measured guard to one method, keeping both reasons."""
    repairs = {(row["target"], row["receipt"]) for row in result.get("guard_repairs", [])}
    findings = result["findings"]
    linked, reminders = {}, set()
    for link in result.get("guard_links", []):
        pair = link["target"], link["receipt"]
        report, reminder = link["finding"], link["reminder"]
        if (pair in repairs and 0 <= report < reminder < len(findings)
                and link["binding"] == fingerprint([*pair, findings[report], findings[reminder]])):
            linked[report] = findings[reminder]["description"]
            reminders.add(reminder)
    for index, finding in enumerate(findings):
        if index not in reminders and finding["severity"] in {"medium", "high", "critical"}:
            yield dict(finding, guard_evidence=linked[index]) if index in linked else finding


def _cases(results):
    """Deduplicate identical findings only. An AC number does not identify a defect."""
    seen, rows = set(), []
    for role, result in results:
        gaps = _gaps(result)
        affected = sorted({row["criterion_id"] for row in gaps})
        examples = list(_proof_findings(result))
        pairs = [(finding, affected) for finding in examples]
        for gap in gaps:
            evidence = gap.get("evidence") or result["summary"]
            # Keep the criterion-specific explanation even if a finding
            # already describes the same defect. Do not lose a second AC.
            if examples and len(affected) == 1:
                pairs = [(dict(f, gap_evidence=evidence), ids) for f, ids in pairs]
            else:
                pairs.append((dict(kind="evidence", severity="medium", description=evidence),
                              [gap["criterion_id"]]))
        for finding, ids in pairs:
            key = (finding["kind"], finding["severity"], " ".join(finding["description"].split()),
                   finding.get("guard_evidence"),
                   finding.get("gap_evidence"), tuple(ids))
            if key not in seen:
                seen.add(key)
                rows.append(dict(id=f"Q{len(rows)+1}", role=role, criteria=ids, **finding))
    return rows


def _checkpoint(engine):
    task = engine.task
    tests = task["frozen_tests"]
    return dict(head=task["head"], base=task["base"], spec_hash=task["spec_hash"],
                attempt=task["attempt"], reviewer_effect=engine.store.last_effect_id,
                tests=[e["path"] for e in tests["edits"]], edits_hash=fingerprint(tests["edits"]),
                frozen_hash=fingerprint(tests))


def preview_extension(state, task):
    """Price a pending correction without revealing findings to the other reviewer."""
    output = task["coverage_review"]["review"]
    projected = dict(task, memory={}, role_results={})
    affected = {r["criterion_id"] for r in _gaps(output)}
    if not affected:
        affected = {r["id"] for r in state["goal"]["items"][0]["acceptance"] if r["kind"] == "behavior"}
    project_checks.request_extension(state["policy"], projected, output["summary"], affected,
                                     guard_repairs=output.get("guard_repairs"))
    attach(projected["supplement"], obligations(output, "reviewer"))
    return projected


def _affordable(engine, batch):
    """Price a blind review plus the tester and all fresh reviews before diverting."""
    from .project_capacity import observed_cost
    task, limits = engine.task, engine.policy["limits"]
    trial = copy(engine)
    trial.store = copy(engine.store)
    trial.store.state = dict(engine.state, task=deepcopy(task))
    trial.task.update(coverage_review=batch, phase="architect_accept")
    roles = ["architect_accept", *downstream_roles(trial.state, "architect_accept")]
    if len(roles) + engine.state["model_calls"] > limits["model_calls"]:
        return False
    ledger = engine.store.token_budget
    if ledger is None:
        return True
    try:
        # Model payload construction includes bounded source packing and admission.
        envelope = trial.model_payload("architect_accept", trial.task, {})
    except Closed as exc:
        if exc.code in {"CONTEXT_LIMIT", "TOKEN_BUDGET_EXHAUSTED", "MODEL_BUDGET_EXHAUSTED"}:
            return False
        raise
    report = ledger.report()
    costs = {}
    for i, role in enumerate(roles):
        request = reserve_request(trial.state, role) if i else provider_request(dict(envelope, effect_id="0"*64))
        cost = observed_cost(role, ledger.estimate(request), report["by_role"])
        costs[role] = costs.get(role, 0) + cost
    return (sum(costs.values()) <= report["remaining"] and
            all(costs.get(role, 0) <= report["by_role"][role]["remaining"]
                for role in limits["tokens"]["limits"]))


def collect(engine, role, output):
    """On a repairable reviewer gap take one independent opinion at the same head."""
    task = engine.task
    if not project_repairs.coordinated(engine.policy) or role != "reviewer":
        return False
    task.pop("review_checkpoint", None)
    if output["verdict"] not in {"ready", "fix"} or task.get("revision_hunks"):
        return False
    findings = _blocking(output)
    if (not findings and output["verdict"] == "fix") or any(
            row["kind"] not in {"testing", "evidence"} for row in findings):
        return False
    task["review_checkpoint"] = _checkpoint(engine)
    if (not findings and not _gaps(output)) or not project_checks.can_extend(engine.policy, task):
        return False
    if (not project_repairs.available(engine.policy, task, "tester")
            or "architect_accept" not in downstream_roles(engine.state, role)
            or any(row["severity"] != "medium" for row in findings)):
        return False
    result = {key: output[key] for key in ("summary", "findings", "acceptance_evidence",
                                          "verdict", "guard_repairs", "guard_links") if key in output}
    batch = dict(checkpoint=task["review_checkpoint"], review=result,
                 binding=fingerprint([task["review_checkpoint"], result]))
    if not _affordable(engine, batch):
        return False
    # Deliberately do not advance or mark the reviewer complete.
    task.update(coverage_review=batch, phase="architect_accept")
    return True


def combine(task, role, output):
    """An agreeing second review never cancels a first review's blocking finding."""
    batch = task.get("coverage_review")
    if not batch:
        return output
    checkpoint, review = batch["checkpoint"], batch["review"]
    if (role != "architect_accept" or task.get("review_checkpoint") != checkpoint
            or any(task[key] != checkpoint[key] for key in ("head", "base", "attempt", "spec_hash"))
            or checkpoint["frozen_hash"] != fingerprint(task["frozen_tests"])
            or batch["binding"] != fingerprint([checkpoint, review])):
        raise Closed("Independent review inputs changed. A fresh review is required.")
    task.pop("coverage_review")
    # Keep both observations private, never as acceptance or as a prompt to the other reviewer.
    task["role_results"].pop(role, None)
    if output["verdict"] == "fix" and not _blocking(output):
        # A bare fix previously requested a production correction. Do
        # not let the other reviewer's proof requests downgrade that route.
        output = dict(output, findings=[*output["findings"], dict(
            kind="correctness", severity="medium", description=output["summary"])])
    merged = dict(output, findings=[*review["findings"], *output["findings"]],
                  summary=review["summary"][:900] + "\n" + output["summary"][:900],
                  coordinated_cases=_cases([("reviewer", review), (role, output)]))
    merged.pop("guard_links", None)  # Positions were local to each independent review.
    merged["acceptance_evidence"] = [*_gaps(review), *output["acceptance_evidence"]]
    guards = {r["target"]: r for result in (review, output) for r in result.get("guard_repairs", [])}
    if guards:
        merged["guard_repairs"] = list(guards.values())
    if not _blocking(merged) and not _gaps(merged):
        raise Closed("Lost independent coverage findings.")
    return merged


def obligations(output, role):
    rows = output.get("coordinated_cases") or _cases([(role, output)])
    if len(rows) > 24:
        raise Closed("Too many independent cases for one bounded review. Split the objective.")
    return rows


def attach(supplement, cases):
    if not cases:
        return
    selected = set(supplement["criteria"])
    if not selected:
        return
    rows = [dict(row, criteria=sorted(selected.intersection(row["criteria"]) or selected))
            for row in cases]
    # The controller generates one paired red method per affected criterion.
    # Group its production findings there. Additional proof-only cases must
    # have their own distinct, newly observed methods.
    # A compatibility proof can already pass before an unrelated production
    # correction. Without a narrower attribution keep all selected criteria.
    production = {key for row in rows if row["kind"] in {"correctness", "security"}
                  for key in row["criteria"]}
    if supplement.get("unfixed_head") and production and production < selected:
        supplement["reproduce_criteria"] = sorted(production)
    grouped = {}
    supplement["cases"] = []
    for row in rows:
        if row["kind"] in {"correctness", "security"} and supplement.get("unfixed_head"):
            key = row["criteria"][0] + "/revision"
            if key in grouped:
                grouped[key].setdefault("also_reproduce", []).append(row)
                continue
            row["required_test"] = key
            grouped[key] = row
        supplement["cases"].append(row)


def link_cases(task, output, checks, bindings):
    """Link every issue to a distinct new method, never to an old or unrelated assertion."""
    cases = (task.get("supplement") or {}).get("cases", [])
    if not cases:
        return []
    links = output.get("coverage_links", [])
    by_id = {r["id"]: r["test"] for r in links}
    if len(links) != len(cases) or set(by_id) != {row["id"] for row in cases}:
        raise Closed("Bind each requested coverage case exactly once.")
    aliases = {r["criterion_id"] + "/" + r["variant"]: r["test_id"] for r in checks}
    methods = {r["test_id"]: r["criterion_id"] for r in bindings}
    result = []
    used = set()
    for row in cases:
        name = by_id[row["id"]]
        identity = aliases.get(name, name)
        if row.get("required_test") and identity != aliases.get(row["required_test"]):
            raise Closed("Reproduce each production issue in its required paired revision test.")
        if identity in used or methods.get(identity) not in row["criteria"]:
            raise Closed("Each coverage case needs a distinct new test for an affected criterion.")
        used.add(identity)
        result.append(dict(case_hash=fingerprint(row), test_id=identity, criterion_id=methods[identity]))
    return result
