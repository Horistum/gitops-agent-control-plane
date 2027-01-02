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


def production_required(review):
    """Derive the return path from the same sealed review used for the correction."""
    return any(f["kind"] in {"correctness", "security"} for f in _blocking(review))


def _proof_findings(result):
    """Bind the reviewer and its measured guard to one method, keeping both reasons."""
    repairs = {(row["target"], row["receipt"]) for row in result.get("guard_repairs", [])}
    findings = result["findings"]
    linked, reminders, witnesses = {}, set(), {}
    for link in result.get("witness_links", []):
        pair = link["target"], link["receipt"]
        reminder = link["reminder"]
        if (pair in repairs and 0 <= reminder < len(findings)
                and link["binding"] == fingerprint([*pair, findings[reminder]])):
            witnesses[reminder] = pair
    for link in result.get("guard_links", []):
        pair = link["target"], link["receipt"]
        report, reminder = link["finding"], link["reminder"]
        if (pair in repairs and 0 <= report < reminder < len(findings)
                and link["binding"] == fingerprint([*pair, findings[report], findings[reminder]])):
            linked[report] = findings[reminder]["description"]
            reminders.add(reminder)
            if reminder in witnesses:
                witnesses[report] = witnesses[reminder]
    for index, finding in enumerate(findings):
        if index not in reminders and finding["severity"] in {"medium", "high", "critical"}:
            row = dict(finding)
            if index in linked:
                row["guard_evidence"] = linked[index]
            if index in witnesses:
                row["_witness"] = witnesses[index]
            yield row


def _cases(results, *, acceptance=()):
    """Keep distinct findings separate. One measured behavior can share one paired test."""
    seen, rows, measured = set(), [], {}
    behavior = sorted(r["id"] for r in acceptance if r["kind"] == "behavior")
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
            witness = finding.pop("_witness", None)
            if witness and not ids:
                # Match attach(): an optimistic opinion has no explicit gap.
                # A measured reminder belongs to the behavior criteria.
                ids = behavior
            # Whitespace can be the disputed input. Do not normalize examples.
            key = (witness, finding["kind"], finding["severity"], finding["description"],
                   finding.get("guard_evidence"),
                   finding.get("gap_evidence"), tuple(ids))
            if key not in seen:
                seen.add(key)
                if witness and (witness, tuple(ids)) in measured:
                    measured[witness, tuple(ids)].setdefault("also_cover", []).append(dict(role=role, **finding))
                    continue
                rows.append(dict(id=f"Q{len(rows)+1}", role=role, criteria=ids, **finding))
                if witness:
                    measured[witness, tuple(ids)] = rows[-1]
    return rows


def developer_feedback(row, supplement):
    """Keep defects ahead of proof reminders in the bounded developer sample."""
    if (row.get("kind") != "coverage" or row.get("repair_target") != "developer"
            or not row.get("head") or row["head"] != supplement.get("unfixed_head")):
        return row
    descriptions = [finding["description"] for finding in row["findings"]]
    standalone = {case["description"] for case in supplement["cases"]}
    linked = {case["guard_evidence"] for case in supplement["cases"]
              if "guard_evidence" in case and descriptions.count(case["description"]) == 1
              and descriptions.count(case["guard_evidence"]) == 1} - standalone
    findings = []
    for finding in row["findings"]:
        # A linked reminder stays in the test contract alongside the complete
        # finding and in the original review. Never remove an unpaired reminder.
        if (finding["kind"] == "testing" and finding["severity"] == "medium"
                and finding["description"] in linked):
            continue
        findings.append(finding)
    findings.sort(key=lambda f: f["kind"] in {"testing", "evidence"})
    return dict(row, findings=findings)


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
    reason = project_checks.repair_reason(_blocking(output), output["summary"], policy=state["policy"])
    project_checks.request_extension(state["policy"], projected, reason, affected,
                                     guard_repairs=output.get("guard_repairs"))
    if production_required(output):
        projected["supplement"]["unfixed_head"] = task["head"]
    attach(projected["supplement"], obligations(output, "reviewer"),
           acceptance=state["goal"]["items"][0]["acceptance"])
    return projected


def _developer_request(trial):
    """Quote the real edit regions and patch before spending on an optional opinion."""
    from .roles import repair

    projected = preview_extension(trial.state, trial.task)
    review = projected.pop("coverage_review")["review"]
    trial.state["task"] = projected
    repair(trial, "developer", dict(phase="reviewer", kind="coverage", head=projected["head"],
                                    summary=review["summary"], findings=review["findings"]))
    return trial.model_payload("developer", projected, {})


def _affordable(engine, batch):
    """Price a blind review plus the tester and all fresh reviews before diverting."""
    from .project_capacity import observed_cost
    limits = engine.policy["limits"]
    trial = copy(engine)
    trial.store = copy(engine.store)
    trial.store.state = deepcopy(engine.state)
    trial.policy, trial.goal = trial.state["policy"], trial.state["goal"]
    trial.task.update(coverage_review=batch, phase="architect_accept")
    if "checkpoint" in batch:
        trial.task["review_checkpoint"] = batch["checkpoint"]
    roles = ["architect_accept", *downstream_roles(trial.state, "architect_accept")]
    if len(roles) + engine.state["model_calls"] > limits["model_calls"]:
        return False
    ledger = engine.store.token_budget
    if ledger is None:
        return True
    try:
        # Model payload construction includes bounded source packing and admission.
        requests = [trial.model_payload("architect_accept", trial.task, {})]
        if production_required(batch["review"]):
            try:
                requests.append(_developer_request(trial))
            except Closed as exc:
                # Editable region and blob bounds can fail before the
                # context price is known. Only a live repair can decide.
                if exc.code in {None, "EDIT_SIZE_LIMIT"}:
                    return False
                raise
    except FileNotFoundError:
        # A missing input to the forecast cannot approve anything. Fall
        # back to the mandatory path, where all evidence checks run again.
        return False
    except Closed as exc:
        if exc.code in {"CONTEXT_LIMIT", "TOKEN_BUDGET_EXHAUSTED", "MODEL_BUDGET_EXHAUSTED"}:
            return False
        raise
    report = ledger.report()
    costs = {}
    for i, role in enumerate(roles):
        request = (provider_request(dict(requests[i], effect_id="0"*64)) if i < len(requests)
                   else reserve_request(trial.state, role))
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
    kinds = {row["kind"] for row in findings}
    proof = {"testing", "evidence"}
    mixed = production_required(output)
    if mixed:
        # A known source defect cannot be waived by the second reviewer.
        # Only collect advice when it can consolidate additional proof on
        # the same candidate without displacing the mandatory source repair.
        if (not kinds & proof or kinds - proof != {"correctness"}
                or not project_repairs.autonomous(engine.policy)
                or engine.policy["project_workflow"].get("architect_consultation") != "v1"
                or task.get("risk") not in {"low", "medium"} or task.get("critical")
                or task.get("candidate_critical_paths")):
            return False
    elif (not findings and output["verdict"] == "fix") or kinds - proof:
        return False
    if not mixed:
        task["review_checkpoint"] = _checkpoint(engine)
    if (not findings and not _gaps(output)) or not project_checks.can_extend(engine.policy, task):
        return False
    if (not project_repairs.available(engine.policy, task, "developer" if mixed else "tester")
            or "architect_accept" not in downstream_roles(engine.state, role)
            or any(row["severity"] != "medium" for row in findings)):
        return False
    result = {key: output[key] for key in ("summary", "findings", "acceptance_evidence",
                                          "verdict", "guard_repairs", "guard_links", "witness_links") if key in output}
    checkpoint = _checkpoint(engine) if mixed else task["review_checkpoint"]
    batch = dict(checkpoint=checkpoint, review=result, binding=fingerprint([checkpoint, result]))
    if not _affordable(engine, batch):
        return False
    # Deliberately do not advance or mark the reviewer complete.
    task.update(review_checkpoint=checkpoint, coverage_review=batch, phase="architect_accept")
    return True


def combine(task, role, output, *, acceptance=()):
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
                  coordinated_cases=_cases([("reviewer", review), (role, output)], acceptance=acceptance))
    if (production_required(review) and output["verdict"] in {"ready", "fix"}
            and all(f["kind"] in {"correctness", "testing", "evidence"} for f in _blocking(output))):
        merged["mixed_review"] = True
    merged.pop("guard_links", None)  # Positions were local to each independent review.
    merged.pop("witness_links", None)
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


def attach(supplement, cases, *, acceptance=()):
    if not cases:
        return
    selected = set(supplement["criteria"])
    if not selected:
        return
    # An unscoped opinion would use behavior criteria on its own. Preserve
    # that binding when the other reviewer only flagged compatibility.
    behavior = {r["id"] for r in acceptance if r["kind"] == "behavior"}
    rows = [dict(row, criteria=sorted(selected.intersection(row["criteria"]) or behavior or selected))
            for row in cases]
    selected.update(key for row in rows for key in row["criteria"])
    supplement["criteria"] = sorted(selected)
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
