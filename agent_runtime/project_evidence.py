"""Measure sensitivity to isolated changes without changing the product or its Git history."""
from __future__ import annotations

from contextlib import contextmanager
from copy import copy, deepcopy
from pathlib import PurePosixPath
import re

from control_plane_core import fingerprint

from .io import Closed, digest
from .paths import edit_scope, may_write
from .project_mutations import select
from .project_probe_runner import PAIRED
from .project_repairs import autonomous, coordinated, separate
from .verification import ObservationRejected


class _Trial:
    """Expose just one mutated materialization to the existing isolated test runner."""

    def __init__(self, repo, head, guard):
        self.repo, self.head, self.guard = repo, head, guard

    @contextmanager
    def snapshot(self, revision):
        if revision != self.head:
            raise Closed("Guard trial revision changed.")
        with self.repo.snapshot(revision) as root:
            target = root / self.guard["path"]
            if (target.resolve() != target or not target.is_file()
                    or digest(target.read_bytes()) != self.guard["original_sha256"]
                    or digest(self.guard["content"]) != self.guard["mutated_sha256"]):
                raise Closed("Guard trial differs from the selected snapshot.")
            target.write_bytes(self.guard["content"])
            yield root


def _guards(engine, navigation=None):
    task = engine.task
    scope = edit_scope(engine.policy, tester=False)
    paths = [path for path in task["working_set"] if may_write(path, **scope)]
    automatic = autonomous(engine.policy)
    pinned = [r["target"] for r in task.get("supplement", {}).get("guard_repairs", [])]
    pinned.extend(_repairs(task))
    return select(engine.repo, task["base"], task["head"], paths, autonomous=automatic,
                  tracked=pinned if automatic else None, isolate_fields=coordinated(engine.policy),
                  navigation=navigation)


def guard_location(row):
    return {key: row[key] for key in ("path", "line", "call_line", "last_or_line", "visibility_line")
            if key in row}


def _repairs(task):
    """Keep earlier disputed paths through later supplements, newest request first."""
    records = (task.get("frozen_tests") or {}).get("guard_repairs", [])
    targets = {}
    for row in reversed(records):
        targets.setdefault(row["target"], row)
    return targets


def retain(task, tests):
    """Keep requested sites with the frozen module that must demonstrate detection."""
    prior = task["frozen_tests"].get("guard_repairs", [])
    requested = task["supplement"].get("guard_repairs", [])
    if prior or requested:
        module = PurePosixPath(tests["edits"][-1]["path"]).stem
        tests["guard_repairs"] = [*prior, *(dict(row, module=module) for row in requested)]


def targets(engine, navigation=None):
    """Direct the tester to changed branches without exposing reviews, receipts or source bytes."""
    locations = {}
    for guard in _guards(engine, navigation):
        target = guard_location(guard)
        locations.setdefault(target.pop("path"), []).append(target)
    return locations


def _request(task, guard):
    request = dict(head=task["head"], base=task["base"], spec_hash=task["spec_hash"],
                   tests=fingerprint(task["frozen_tests"]), candidate=fingerprint(task["candidate_evidence"]),
                   guard={k: v for k, v in guard.items() if k != "content"})
    # Chain only the failed measurement. A task-wide retry counter would
    # invalidate earlier successful guards when require() rebuilds their keys.
    for record in task.get("verification_recovery_history", []):
        prior = record["observation"]
        if prior.get("guard_receipt") and prior.get("request") == request:
            request["reverification"] = prior["guard_receipt"]
    return request


def classify(task, result, *, module=None):
    """Only assertion failures of bound independent tests can demonstrate detection."""
    if result.get("verification_error") or result.get("protocol_error"):
        return "inconclusive", []
    reference = task["candidate_evidence"]
    junit = result["junit"]
    executed = junit["executed_identities"]
    expected = reference["junit"]["executed_identities"]
    failed = set(junit["failed_identities"])
    bound = {row["test_id"] for row in task["frozen_tests"]["bindings"]}
    if (any(result.get(k) != reference[k] for k in ("head", "base", "spec_hash"))
            or len(executed) != len(set(executed)) or sorted(expected) != sorted(executed)
            or sorted(reference["junit"].get("skipped_identities", [])) != sorted(junit.get("skipped_identities", []))
            or junit["error_identities"] or junit.get("errors") or not failed <= set(executed)):
        return "inconclusive", []
    exits = [c["exit_code"] for c in result["commands"]]
    if result["passed"] is True and not failed and exits == [0]:
        return "survived", []
    paired = {row["test_id"] for row in task["frozen_tests"].get("checks", [])
              if row["variant"] in PAIRED}
    detected = (failed & bound) - (paired - set(junit.get("paired_failures", [])))
    if module:
        # A previously frozen test turning red cannot prove a new regression.
        detected = {name for name in detected if name.partition(".")[0] == module}
    if result["passed"] is False and exits == [1] and detected:
        return "detected", sorted(detected)
    return "inconclusive", []


def _row(task, guard, result, identity, policy):
    if "witness_error" in result:
        raise Closed("Production witness unavailable. Check the local verifier.", code="CHECKS_UNAVAILABLE")
    prior = _repairs(task).get(guard.get("target"))
    status, failures = classify(task, result, module=prior and prior["module"])
    row = dict(guard_location(guard), status=status, failed=failures, receipt=identity)
    if autonomous(policy):
        row.update(original_sha256=guard["original_sha256"], mutated_sha256=guard["mutated_sha256"],
                   target=guard["target"])
    if "counterexamples" in result:
        examples = result["counterexamples"]
        if (status == "detected" or not coordinated(policy)
                or not policy["project_workflow"].get("production_checks")
                or not isinstance(examples, list) or not 1 <= len(examples) <= 4
                or not all(isinstance(s, str) and s and s.isprintable() for s in examples)
                or len(" ".join(examples)) > 900):
            raise Closed("Invalid guard counterexample.")
        row["counterexamples"] = examples
    return row


def start(engine):
    """Checkpoint a green suite before the first disposable verification."""
    if not separate(engine.policy):
        return False
    guards = _guards(engine)
    engine.task["guard_checks"] = []
    return bool(guards)


def step(engine):
    """One idempotent local effect per tick. The full candidate always stays green."""
    task = engine.task
    guards = _guards(engine)
    rows = task["guard_checks"]
    if (not separate(engine.policy) or engine.verification.config["kind"] != "podman"
            or len(rows) >= len(guards) or task["candidate_evidence"]["head"] != task["head"]):
        raise Closed("Invalid guard trial checkpoint.")
    guard = guards[len(rows)]
    request = _request(task, guard)

    def perform(_):
        trial = _Trial(engine.repo, task["head"], guard)
        try:
            result = engine.verification.observe(trial, task["head"], task["base"], task["spec_hash"])
        except ObservationRejected as exc:
            result = {"verification_error": exc.code or "JUNIT_INVALID"}
        # An error in a new regression test is not a detection. Recheck a
        # disputed mutation even when its supplemental suite was inconclusive.
        prior = _repairs(task).get(guard.get("target"))
        if coordinated(engine.policy) and engine.policy["project_workflow"].get("production_checks"):
            status, _ = classify(task, result, module=prior and prior["module"])
            if status == "detected" or (status == "inconclusive" and not prior):
                return result
            from .production_checks import require_driver
            driver = engine.production_checks
            require_driver(engine.policy, driver)
            try:
                examples = driver.counterexamples(engine.repo, trial, task["head"], engine.verification.config)
            except ObservationRejected as exc:
                # Settle a terminated check once. Unknown transport failures
                # still leave the original pending intent for reconciliation.
                return {"witness_error": exc.details.get("cause", "CHECKS_UNAVAILABLE")}
            if examples:
                result = dict(result, counterexamples=examples)
        return result

    result = engine.store.effect("guard-check", request, perform)
    if "witness_error" in result:
        raise ObservationRejected("Production witness unavailable. Check the local verifier.",
                                  code=result["witness_error"],
                                  details=dict(request=request, guard_receipt=engine.store.last_effect_id,
                                               passed=False, **result))
    rows.append(_row(task, guard, result, engine.store.last_effect_id, engine.policy))
    if len(rows) == len(guards) and not _retry_survivors(engine):
        engine.advance()


def _observations(task):
    """A missing or ambiguous site remains a review obligation, never a detection."""
    current = task.get("guard_checks", [])
    yield from current
    seen = {row.get("target") for row in current}
    for key, row in _repairs(task).items():
        if key not in seen:
            yield dict(row, prior_location=True, status="inconclusive", failed=[])


def report(task):
    """Only facts are shared. Reviewers cannot see another role's dispositions here."""
    rows = []
    repairs = _repairs(task)
    for index, row in enumerate(_observations(task), 1):
        rows.append(dict(id=f"G{index}", **guard_location(row),
                         status=row["status"], example_failures=row["failed"][:2]))
        if row.get("counterexamples"):
            rows[-1]["counterexamples"] = row["counterexamples"]
        if row.get("target") in repairs:
            rows[-1]["repair_module"] = repairs[row["target"]]["module"]
        if row.get("prior_location"):
            rows[-1]["prior_location"] = True
    return rows


def unresolved(task):
    return {row["id"]: row for row in report(task) if row["status"] != "detected"}


def probe_refs(frozen):
    """Short, proposal-local names in frozen order. Stored bindings use full identities."""
    return {f"P{i}": row["test_id"] for i, row in enumerate(frozen.get("checks", []), 1)}


def _resolved(guard, row, tests, allow_gap):
    if not row["reason"].strip():
        return False
    if allow_gap and row["status"] == "gap":
        return True
    if guard.get("counterexamples"):
        # A witnessed change in public behavior rules out equivalence, even
        # when both role responses cite a successful control.
        return False
    if row["test_id"] not in tests:
        return False
    if "repair_module" in guard:
        return (row["status"] == "equivalent"
                and row["test_id"].partition(".")[0] == guard["repair_module"])
    return row["status"] == "covered"


def _gap(guard, reason):
    call = f" at call line {guard['call_line']}" if "call_line" in guard else ""
    if "last_or_line" in guard:
        call = f" on the last OR operand at line {guard['last_or_line']}"
    site = "prior guard location" if guard.get("prior_location") else "isolated guard check"
    if guard.get("counterexamples"):
        reason = "Confirmed difference on mutation. " + " ".join(guard["counterexamples"]) + " " + reason
    return dict(kind="testing", severity="medium", description=(
        f"{guard['path']}:{guard['line']} {site}{call} {guard['status']}. " + reason))


def _target(row):
    return dict(guard_location(row), target=row["target"], receipt=row["receipt"])


def _affordable(engine):
    """Reserve nothing. A discretionary retry must leave room for every review."""
    from .project_capacity import observed_cost
    from .project_context import downstream_roles, reserve_request
    from .reasoning import provider_request
    state = engine.state
    limits = engine.policy["limits"]
    steps = ["tester", *downstream_roles(state, "tester")]
    if len(steps) + state["model_calls"] > limits["model_calls"]:
        return False
    # The tester has no prior context after requesting an extension. Price
    # its actual sources and patch, not just the mandatory frozen modules.
    try:
        payload = engine.model_payload("tester", engine.task, {})
    except Closed as exc:
        if exc.code in {"TOKEN_BUDGET_EXHAUSTED", "MODEL_BUDGET_EXHAUSTED", "CONTEXT_LIMIT"}:
            return False
        raise
    ledger = engine.store.token_budget
    if ledger is None:
        return True
    report = ledger.report()
    charges = {}
    for role in steps:
        request = (provider_request(dict(payload, effect_id="0" * 64)) if role == "tester"
                   else reserve_request(state, role))
        cost = ledger.estimate(request)
        charge = observed_cost(role, cost, report["by_role"])
        charges[role] = charges.get(role, 0) + charge
    return (sum(charges.values()) <= report["remaining"] and all(
        charges.get(role, 0) <= report["by_role"][role]["remaining"] for role in limits["tokens"]["limits"]))


def _retry_survivors(engine):
    """Give the tester one bounded return for a supplement that missed its targets."""
    from . import project_checks, project_repairs
    from .roles import repair
    task, policy = engine.task, engine.policy
    prior = _repairs(task)
    if (not prior or not autonomous(policy) or not project_repairs.available(policy, task, "tester")
            or task.get("revision_hunks") or not project_checks.can_extend(policy, task)):
        return False
    tests = task["frozen_tests"]
    module = PurePosixPath(tests["edits"][-1]["path"]).stem
    missed = [row for row in task["guard_checks"] if row["status"] == "survived"
              and prior.get(row["target"], {}).get("module") == module
              and not prior[row["target"]].get("retry")]
    if not missed:
        return False
    criteria = {row["criterion_id"] for row in tests["checks"] if row["kind"] == "revision"
                and row["test_id"].partition(".")[0] == module}
    if not criteria or len(tests["bindings"]) + 2 * len(criteria) > 256:
        return False
    findings = [_gap(row, "The added tests still passed without this rejection.") for row in missed]
    detail = ("Keep the existing suite. Use a valid control and change only this condition, "
              "so no other validation can reject the example.")
    reason = project_checks.repair_reason(findings, detail, policy=policy)
    # Apply the real transition on a private task projection. An unaffordable
    # return must leave the current evidence and test allowance intact.
    projected = copy(engine)
    projected.store = copy(engine.store)
    projected.store.state = dict(engine.state, task=deepcopy(task))
    project_checks.request_extension(policy, projected.task, reason, criteria,
                                     guard_repairs=[dict(_target(row), retry=True) for row in missed])
    repair(projected, "tester", dict(phase="independent_verify", kind="guard_survived",
                                     findings=findings, detail=detail))
    if not _affordable(projected):
        return False
    engine.state["task"] = projected.task
    return True


def _guard_links(task, findings, gaps):
    """Pair a controller-generated reminder with one explicit reviewer finding.

    Never match two model findings. A site shared by several mutations needs
    its exact guard ID. The fallback covers older reviewer wording, only on
    unambiguous whole-guard removals in this very review.
    """
    guards = list(_observations(task))
    links = []
    for offset, key in enumerate(gaps):
        guard = guards[int(key[1:]) - 1]
        if (guard["status"] != "survived" or not guard.get("target") or not guard.get("receipt")
                or guard.get("prior_location")):
            continue
        path, line = guard["path"], guard["line"]
        unique = (not ("call_line" in guard or "last_or_line" in guard)
                  and sum((row["path"], row["line"]) == (path, line) for row in guards) == 1)
        matches = []
        for i, finding in enumerate(findings):
            if (finding["kind"], finding["severity"]) != ("testing", "medium"):
                continue
            description = finding["description"]
            ids = re.findall(r"\[(G[0-9]+)\]", description)
            if ids == [key] and description.startswith(f"[{key}] "):
                matches.append(i)
            elif (unique and not ids and len(re.findall(r":\d+", description)) == 1
                  and re.search(r"(?<!\S)" + re.escape(f"{path}:{line} survived removal") + r"\b", description)):
                matches.append(i)
        if len(matches) == 1:
            evidence = [guard["target"], guard["receipt"], findings[matches[0]], gaps[key]]
            links.append(dict(finding=matches[0], reminder=len(findings) + offset,
                              target=guard["target"], receipt=guard["receipt"], binding=fingerprint(evidence)))
    return links


def review(task, output, *, batch=False):
    """Route gaps through normal bounded coverage repair. Never infer equivalence from a pass."""
    if output["verdict"] not in {"ready", "fix", "replan"} and not (batch and output["verdict"] == "blocked"):
        return output
    refs = probe_refs(task["frozen_tests"])
    rows = [dict(row, test_id=refs.get(row["test_id"], row["test_id"]))
            for row in output.get("guard_assessments", [])]
    output = dict(output, checked_probes=[refs.get(key, key) for key in output.get("checked_probes", [])])
    if rows:
        output["guard_assessments"] = rows
    pending = unresolved(task)
    gaps = {}
    # Include all unassessed paths in an existing correction. A bare fix
    # verdict must still request a production repair, never a tests-only one.
    correcting = batch and (any(row["severity"] != "low" for row in output["findings"])
                            or any(row["status"] == "gap" and row["id"] in pending for row in rows))
    if output["verdict"] == "ready" or correcting:
        # A schema-valid response can still omit or duplicate a disposition.
        # Keep the receipt unmodified and demand proof through the bounded
        # test path. Never synthesize a favourable assessment for a reviewer.
        tests = {row["test_id"] for row in task["frozen_tests"]["bindings"]}
        for key, guard in pending.items():
            matches = [row for row in rows if row["id"] == key]
            if len(matches) != 1 or not _resolved(guard, matches[0], tests, allow_gap=True):
                gaps[key] = _gap(guard, "Review did not establish coverage. Isolate this condition "
                                 "with a valid control, keeping all other checks satisfied.")
        if not gaps and output["verdict"] == "ready":
            validate_assessments(task, rows, allow_gap=True)
    for row in rows:
        guard = pending.get(row["id"])
        if guard and row["status"] == "gap":
            gaps[row["id"]] = _gap(guard, row["reason"])
    if gaps:
        if batch:
            repairs = [_target(row) for i, row in enumerate(_observations(task), 1)
                       if f"G{i}" in gaps and row.get("target")]
            if repairs:
                output["guard_repairs"] = repairs
                links = _guard_links(task, output["findings"], gaps)
                if links:
                    output["guard_links"] = links
                # Only a measured difference can identify the same obligation
                # across independent reviews. Neither G numbers nor line
                # numbers alone establish that two observations are identical.
                witnesses = []
                guards = list(_observations(task))
                for offset, (key, gap) in enumerate(gaps.items(), len(output["findings"])):
                    guard = guards[int(key[1:]) - 1]
                    if guard.get("counterexamples") and not guard.get("prior_location"):
                        pair = guard["target"], guard["receipt"]
                        witnesses.append(dict(target=pair[0], receipt=pair[1], reminder=offset,
                                              binding=fingerprint([*pair, gap])))
                if witnesses:
                    output["witness_links"] = witnesses
        return dict(output, findings=[*output["findings"], *gaps.values()])
    return output


def validate_assessments(task, rows, *, allow_gap=False):
    pending = unresolved(task)
    if len(rows) != len(pending) or {row["id"] for row in rows} != set(pending):
        raise Closed("Review must resolve every surviving or inconclusive guard check once.")
    tests = {row["test_id"] for row in task["frozen_tests"]["bindings"]}
    for row in rows:
        if not _resolved(pending[row["id"]], row, tests, allow_gap):
            raise Closed("A guard review needs a bound executed test and rationale or an explicit gap.")


def _receipt(engine, identity):
    state = engine.state
    entry = state["receipts"].get(identity, {})
    value = engine.store.read_receipt(identity)
    request = value["request"]
    if (entry.get("kind") != "guard-check" or request.get("kind") != "guard-check"
            or entry.get("output_hash") != value["output_hash"]
            or any(request.get(k) != state[k] for k in ("runtime_hash", "policy_hash"))
            or request.get("item") != engine.task["id"]):
        raise Closed("Guard trial authority or receipt changed.")
    return request, value["output"]


def require_failed_witness(engine, observation):
    """Only reopen the exact stopped guard, never a successful or pending one."""
    task = engine.task
    guards = _guards(engine)
    index = len(task["guard_checks"])
    request, output = _receipt(engine, observation["guard_receipt"])
    if (index >= len(guards) or request.get("attempt") != task["attempt"]
            or request["payload"] != _request(task, guards[index])
            or request["payload"] != observation["request"]
            or output != {"witness_error": observation["witness_error"]}):
        raise Closed("Production witness recovery differs from the stopped guard.")


def require(engine):
    """Rebuild the sample and check every consumed receipt before admitting this exact head."""
    if not separate(engine.policy):
        return
    task = engine.task
    guards = _guards(engine)
    rows = task.get("guard_checks")
    if not isinstance(rows, list) or len(guards) != len(rows):
        raise Closed("Guard checks are missing for this candidate.")
    if any(row.get("counterexamples") for row in rows):
        raise Closed("Independent tests missed a verified counterexample.")
    # A previous attempt can contribute an obligation, never positive proof.
    # Reconstruct the prior location even when no current site matches.
    modules = {PurePosixPath(e["path"]).stem for e in task["frozen_tests"].get("edits", [])[1:]}
    for prior in _repairs(task).values():
        request, _ = _receipt(engine, prior["receipt"])
        original = request["payload"]["guard"]
        if (prior["module"] not in modules or original.get("target") != prior["target"]
                or request["payload"]["spec_hash"] != task["spec_hash"] or guard_location(prior) != guard_location(original)):
            raise Closed("Prior guard trial does not match the disputed site.")
    for guard, row in zip(guards, rows):
        identity = row["receipt"]
        request, result = _receipt(engine, identity)
        if (request.get("attempt") != task["attempt"]
                or request["payload"] != _request(task, guard)
                or row != _row(task, guard, result, identity, engine.policy)):
            raise Closed("Guard trial does not match the reviewed candidate.")
    from .change_review import REVIEW_ROLES
    for role, result in task["role_results"].items():
        if role in REVIEW_ROLES:
            validate_assessments(task, result.get("guard_assessments", []))
