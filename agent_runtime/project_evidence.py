"""Measure sensitivity to isolated changes without changing the product or its Git history."""
from __future__ import annotations

from contextlib import contextmanager

from control_plane_core import fingerprint

from .io import Closed, digest
from .paths import edit_scope, may_write
from .project_mutations import select
from .project_probe_runner import PAIRED
from .project_repairs import autonomous, separate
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


def _guards(engine):
    task = engine.task
    scope = edit_scope(engine.policy, tester=False)
    paths = [path for path in task["working_set"] if may_write(path, **scope)]
    return select(engine.repo, task["base"], task["head"], paths, autonomous=autonomous(engine.policy))


def _location(row):
    return {key: row[key] for key in ("path", "line", "call_line") if key in row}


def targets(engine):
    """Direct the tester to changed branches without exposing reviews, receipts or source bytes."""
    locations = {}
    for guard in _guards(engine):
        target = _location(guard)
        locations.setdefault(target.pop("path"), []).append(target)
    return locations


def _request(task, guard):
    return dict(head=task["head"], base=task["base"], spec_hash=task["spec_hash"],
                tests=fingerprint(task["frozen_tests"]), candidate=fingerprint(task["candidate_evidence"]),
                guard={k: v for k, v in guard.items() if k != "content"})


def classify(task, result):
    """Only assertion failures of bound independent tests can demonstrate detection."""
    if result.get("verification_error"):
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
    if result["passed"] is False and exits == [1] and detected:
        return "detected", sorted(detected)
    return "inconclusive", []


def _row(task, guard, result, identity, policy):
    status, failures = classify(task, result)
    row = dict(_location(guard), status=status, failed=failures, receipt=identity)
    if autonomous(policy):
        row.update(original_sha256=guard["original_sha256"], mutated_sha256=guard["mutated_sha256"])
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
            return engine.verification.observe(trial, task["head"], task["base"], task["spec_hash"])
        except ObservationRejected as exc:
            return {"verification_error": exc.code or "JUNIT_INVALID"}

    result = engine.store.effect("guard-check", request, perform)
    rows.append(_row(task, guard, result, engine.store.last_effect_id, engine.policy))
    if len(rows) == len(guards):
        engine.advance()


def report(task):
    """Only facts are shared. Reviewers cannot see another role's dispositions here."""
    rows = []
    for index, row in enumerate(task.get("guard_checks", []), 1):
        rows.append(dict(id=f"G{index}", **_location(row),
                         status=row["status"], example_failures=row["failed"][:2]))
    return rows


def unresolved(task):
    return {row["id"]: row for row in report(task) if row["status"] != "detected"}


def probe_refs(frozen):
    """Short, proposal-local names in frozen order. Stored bindings use full identities."""
    return {f"P{i}": row["test_id"] for i, row in enumerate(frozen.get("checks", []), 1)}


def _resolved(row, tests, allow_gap):
    return bool(row["reason"].strip()) and (
        (allow_gap and row["status"] == "gap")
        or (row["status"] == "covered" and row["test_id"] in tests))


def _gap(guard, reason):
    call = f" at call line {guard['call_line']}" if "call_line" in guard else ""
    return dict(kind="testing", severity="medium", description=(
        f"{guard['path']}:{guard['line']} isolated guard check{call} {guard['status']}. " + reason))


def review(task, output, *, batch=False):
    """Route gaps through normal bounded coverage repair. Never infer equivalence from a pass."""
    if output["verdict"] == "blocked" and batch:
        # A partial assessment cannot clear a review. Route explicit gaps
        # to independent proof even when the reviewer also needs advice.
        pending = unresolved(task)
        gaps = [_gap(pending[row["id"]], row["reason"]) for row in output.get("guard_assessments", [])
                if row["status"] == "gap" and row["id"] in pending]
        return dict(output, findings=[*output["findings"], *gaps]) if gaps else output
    if output["verdict"] not in {"ready", "fix", "replan"}:
        return output
    refs = probe_refs(task["frozen_tests"])
    rows = [dict(row, test_id=refs.get(row["test_id"], row["test_id"]))
            for row in output.get("guard_assessments", [])]
    output = dict(output, checked_probes=[refs.get(key, key) for key in output["checked_probes"]])
    if rows:
        output["guard_assessments"] = rows
    pending = unresolved(task)
    gaps = []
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
            if len(matches) != 1 or not _resolved(matches[0], tests, allow_gap=True):
                gaps.append(_gap(guard, "Review did not establish coverage. Isolate this condition "
                                 "with a valid control, keeping all other checks satisfied."))
        if not gaps and output["verdict"] == "ready":
            validate_assessments(task, rows, allow_gap=True)
    for row in rows:
        guard = pending.get(row["id"])
        if guard and row["status"] == "gap":
            gaps.append(_gap(guard, row["reason"]))
    if gaps:
        return dict(output, findings=[*output["findings"], *gaps])
    return output


def validate_assessments(task, rows, *, allow_gap=False):
    pending = unresolved(task)
    if len(rows) != len(pending) or {row["id"] for row in rows} != set(pending):
        raise Closed("Review must resolve every surviving or inconclusive guard check once.")
    tests = {row["test_id"] for row in task["frozen_tests"]["bindings"]}
    for row in rows:
        if not _resolved(row, tests, allow_gap):
            raise Closed("A guard review needs a bound executed test and rationale or an explicit gap.")


def require(engine):
    """Rebuild the sample and check every consumed receipt before admitting this exact head."""
    if not separate(engine.policy):
        return
    task, state = engine.task, engine.state
    guards = _guards(engine)
    rows = task.get("guard_checks")
    if not isinstance(rows, list) or len(guards) != len(rows):
        raise Closed("Guard checks are missing for this candidate.")
    for guard, row in zip(guards, rows):
        identity = row["receipt"]
        entry = state["receipts"].get(identity, {})
        value = engine.store.read_receipt(identity)
        request = value["request"]
        if (entry.get("kind") != "guard-check" or request.get("kind") != "guard-check"
                or entry.get("output_hash") != value["output_hash"]
                or any(request.get(k) != state[k] for k in ("runtime_hash", "policy_hash"))
                or request.get("item") != task["id"] or request.get("attempt") != task["attempt"]
                or request["payload"] != _request(task, guard)
                or row != _row(task, guard, value["output"], identity, engine.policy)):
            raise Closed("Guard trial does not match the reviewed candidate.")
    from .change_review import REVIEW_ROLES
    for role, result in task["role_results"].items():
        if role in REVIEW_ROLES:
            validate_assessments(task, result.get("guard_assessments", []))
