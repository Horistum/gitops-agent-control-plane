"""Owner-supplied checks on a production revision, before independent test generation.

The policy pins a trusted driver and its vocabulary. Neither the state nor the
product chooses executable code. A check can request a repair, never approval.
"""
from dataclasses import dataclass
import re
from types import MappingProxyType
from typing import Callable, Mapping

from control_plane_core import fingerprint
from .git import sha
from .io import Closed, Unavailable
from .verification import ObservationRejected


@dataclass(frozen=True)
class ProductionChecks:
    script: str
    diagnostics: Mapping[str, str]
    execute: Callable
    adapter_digest: str
    witnesses: tuple[str, ...] = ()

    def __post_init__(self):
        labels = dict(self.diagnostics)
        if (not self.script or not callable(self.execute) or not re.fullmatch("[a-f0-9]{64}", self.adapter_digest)
                or not 1 <= len(labels) <= 64
                or any(not re.fullmatch("[a-z][a-z0-9_]{0,79}", name) or not message or not message.isprintable()
                       for name, message in labels.items()) or len(" ".join(labels.values())) > 900):
            raise Closed("Invalid production check contract.")
        object.__setattr__(self, "diagnostics", MappingProxyType(labels))
        if (not isinstance(self.witnesses, tuple) or len(self.witnesses) > 4
                or not all(isinstance(name, str) and name in labels for name in self.witnesses)
                or len(set(self.witnesses)) != len(self.witnesses)):
            raise Closed("Invalid production witness selection.")

    @property
    def identity(self):
        contract = ["production-checks/v1", self.adapter_digest, self.script, dict(self.diagnostics)]
        if self.witnesses:
            contract.append(list(self.witnesses))
        return fingerprint(contract)

    def observe(self, repo, head, execution, priority):
        """Check repaired cases first. Each case runs once per production observation."""
        names = set(self.diagnostics)
        first = set(priority)
        if not first <= names or execution.get("kind") != "podman":
            return None
        batches = [first, names - first] if first and first != names else [names]
        return self._run(repo, head, execution, batches)

    def counterexamples(self, repo, trial, head, execution):
        """Only an isolated difference can disprove a coverage claim.

        A green mutation alone says nothing about equivalence. Run the pinned
        subset against the mutation, then confirm failures on the exact clean
        candidate, including the current test additions. No successful outcome
        here can take the place of a bound independent assertion.
        """
        if not self.witnesses:
            return []
        if execution.get("kind") != "podman":
            raise Closed("Production witnesses require Podman.")
        batches = [set(self.witnesses)]
        failed = self._run(trial, head, execution, batches)
        if failed is None or (failed and self._run(repo, head, execution, batches) != []):
            raise ObservationRejected("Cannot establish a production witness on this candidate.",
                                      code="CHECKS_UNAVAILABLE")
        return [self.diagnostics[name] for name in failed]

    def _run(self, repo, head, execution, batches):
        failures = []
        for batch in batches:
            problems = []
            try:
                passed = self.execute(repo, head, execution, script=self.script, problems=problems,
                                      only=sorted(batch) if batch != self.diagnostics.keys() else None)
            except ObservationRejected as exc:
                # The verifier positively terminated. Preserve bound re-verification.
                cause = exc.code if exc.code in ("PROCESS_TIMEOUT", "PROCESS_OUTPUT_LIMIT") else "CHECKS_UNAVAILABLE"
                raise ObservationRejected("Production verifier stopped.", code="CHECKS_UNAVAILABLE",
                                          details={"cause": cause}) from None
            except (Unavailable, OSError):
                # A transport of unknown outcome must retain the pending effect.
                raise Closed("Production verifier interrupted.", code="CHECKS_UNAVAILABLE") from None
            except Closed:
                return None
            if (type(passed) is not bool or passed == bool(problems)
                    or any(type(p) is not str or p not in batch for p in problems)
                    or len(problems) != len(set(problems))):
                return None
            failures.extend(problems)
        return sorted(failures)


def require_driver(policy, driver):
    expected = policy.get("project_workflow", {}).get("production_checks")
    if expected is not None and (driver is None or driver.identity != expected):
        raise Closed("Resume with the original production check driver.", code="CHECK_DRIVER_CHANGED")
    return expected is not None


def assess(engine, receipt):
    """Consume only a durable, complete report for this exact verification."""
    from .roles import repair

    task, driver = engine.task, engine.production_checks
    failed = receipt.get("production_failures")
    if (not isinstance(failed, list) or any(type(name) is not str or name not in driver.diagnostics for name in failed)
            or failed != sorted(set(failed)) or receipt.get("passed") is not (not failed)
            or receipt.get("head") != task["head"]
            or receipt.get("base") != task["base"] or receipt.get("spec_hash") != task["spec_hash"]):
        raise Closed("Production checks unavailable. Inspect the local verifier.", code="CHECKS_UNAVAILABLE")
    history = task.setdefault("production_checks", [])
    tree = engine.repo.text("rev-parse", sha(task["head"]) + "^{tree}")
    repeated = any(row["tree"] == tree and row["failed"] == failed for row in history)
    history.append({"head": task["head"], "tree": tree, "failed": failed})
    if not failed:
        return True
    if repeated:
        raise Closed("Same production tree failed the same checks again.", code="CHECKS_STALLED")
    detail = "Correct these observed behaviors together. " + " ".join(driver.diagnostics[name] for name in failed)
    repair(engine, "developer", dict(phase="verify", kind="production_checks", head=task["head"], detail=detail))
    return False


def require_checked_sources(engine, frozen_paths):
    """Only independent test additions may separate the check from the reviewed head."""
    task = engine.task
    history = task.get("production_checks", [])
    if (not history or history[-1].get("failed") != []
            or set(engine.repo.changed(sha(history[-1]["head"]), task["head"])) - frozen_paths):
        raise Closed("Candidate lacks passing production checks for its sources.", code="CHECKS_REQUIRED")
