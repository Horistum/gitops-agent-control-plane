"""One disposable checkout, one explicitly authorized private merge, no publication."""
from dataclasses import dataclass
from pathlib import Path

from agent_runtime.git import GitRepository, sha
from agent_runtime.io import Closed
from agent_runtime.project import Project
from agent_runtime.verification import Verification
from scripts.history_trials.history_checks import DIAGNOSTICS


def require(condition, message):
    if not condition:
        raise Closed(message)


def external_checks(repo, revision, execution, *, problems=None, only=None, script=None):
    """Run the controller's trusted checks in a fresh container on the exact Git tree."""
    expected = b"HISTORY_CHECKS_PASSED\n"
    args = ["--identify"]
    allowed = DIAGNOSTICS.keys()
    if only is not None:
        require(isinstance(only, (list, tuple, set, frozenset)) and only
                and all(isinstance(name, str) and name in allowed for name in only)
                and len(set(only)) == len(only), "Invalid targeted history checks.")
        allowed = sorted(only)
        args.extend(["--only", *allowed])
        expected = ("HISTORY_SUBSET_PASSED " + " ".join(allowed) + "\n").encode("ascii")
    require(execution["kind"] == "podman", "Independent checks require Podman.")
    verifier = Verification(execution)
    ready = verifier.preflight()
    require(ready.get("kind") == "podman" and ready.get("rootless") is True
            and ready.get("resource_limits") == "delegated", "Rootless verification unavailable.")
    if script is None:
        script = Path(__file__).with_name("history_checks.py").read_text(encoding="utf-8")
    require(isinstance(script, str) and script.strip(), "Missing history check driver.")
    with repo.snapshot(sha(revision)) as directory:
        # Isolate the trusted test harness from imports in the product checkout.
        result = verifier.command(["python3", "-IBS", "-c", script, *args], directory)
    if result.stderr:
        return False
    if result.returncode == 0:
        return result.stdout == expected
    if result.returncode == 1 and problems is not None and result.stdout.endswith(b"\n"):
        # A diagnostic, partial report, or unrecognized method must never be
        # forwarded as a prompt or authorize another trial.
        names = result.stdout[:-1].split(b"\n")
        if len(set(names)) == len(names) and set(names) <= {name.encode("ascii") for name in allowed}:
            problems.extend(name.decode("ascii") for name in names)
    return False


def _green(receipt, decision, head):
    require(receipt["passed"] is True and receipt["head"] == head and receipt["base"] == decision["base"]
            and receipt["spec_hash"] == decision["spec_hash"], "Missing verification on the exact revision.")
    junit = receipt["junit"]
    require(not junit["failed_identities"] and not junit["error_identities"] and not junit["skipped_identities"],
            "Trial verification requires passing tests without skips.")
    return set(junit["executed_identities"])


@dataclass(frozen=True)
class Grant:
    root: Path
    product: Path
    base: str
    policy_hash: str
    runtime_hash: str
    sources: frozenset
    tests: frozenset
    minimum: int
    allow_private_merge: bool

    def _read(self, service):
        project = Project(self.product)
        require(service.root == self.root == project.root(), "The active trial run changed.")
        checkout, original = project.checkout()
        status = service.status()
        decision = service.decision()
        product = status["product"]
        require(original == self.base == decision["base"] and product["publication"] == "local"
                and product["inspection_error"] is None and product["source_checkout"] == str(self.product)
                and product["base_ref"] == "refs/heads/" + checkout.branch
                and product["repository"] == str(self.root / "product.git")
                and decision["pull_request"] is None, "Trial checkout or publication changed.")
        require(decision["policy_hash"] == self.policy_hash and decision["runtime_hash"] == self.runtime_hash
                and status["run_id"] == decision["run_id"] == self.root.name
                and status["item"] == decision["item"]["id"] == "TASK-1"
                and decision["risk"] in {"low", "medium"}
                and not decision["approval_findings"] and not decision["work_plan"]["critical_paths"]
                and not any(row["pending_effect"] or row["paused"] for row in (decision, status)),
                "Trial identity, authority or safety conditions changed.")
        return status, decision

    def candidate(self, service):
        status, decision = self._read(service)
        diagnostic = decision["diagnostic"] or {}
        require(decision["status"] == status["status"] == "NEEDS_DECISION"
                and decision["phase"] == status["phase"] == "await_human"
                and diagnostic.get("code") == "APPROVAL_REQUIRED" and diagnostic.get("phase") == "merge"
                and decision["approvable"] is True and decision["approval_purpose"] == "candidate-merge"
                and decision["approval_action"] == "approve" and decision["binding"] == status["approval"]
                and decision["binding"] and not decision["archived"] and not decision["merge_sha"]
                and status["product"]["base_ref_sha"] == self.base and not status["completed"]
                and not any(r["action"] == "approve" for r in decision["recent_actions"]),
                "Expected a first, exact, local candidate approval.")
        head = sha(decision["head"])
        diff = service.diff(decision["decision_hash"], include_paths=True)
        changed = set(diff["paths"])
        require(diff["head"] == status["head"] == head and diff["base"] == self.base
                and self.sources < changed <= self.sources | self.tests, "Unexpected trial changes.")
        repo = GitRepository(self.root / "product.git", status["product"]["base_ref"].removeprefix("refs/heads/"))
        before, after = repo.tree(self.base), repo.tree(head)
        require(all(p in before and p in after and before[p][0] == after[p][0] for p in self.sources)
                and all(p not in before and p in after and after[p][0] == "100644" for p in changed - self.sources),
                "Expected preserved source files and new independent tests.")
        for role in ("reviewer", "architect_accept"):
            review = decision["reviews"].get(role, {})
            require(review.get("verdict") == "ready" and all(review.get(k) == decision[k]
                    for k in ("base", "head", "spec_hash")), "Missing independent final review.")
        evidence = decision["evidence"]
        original = _green(evidence["baseline"], decision, self.base)
        candidate = _green(evidence["candidate_evidence"], decision, head)
        red = evidence["independent_baseline"]
        failed = set(red["junit"]["failed_identities"])
        require(len(original) >= self.minimum and original < candidate and red["passed"] is False
                and red["base"] == self.base and red["spec_hash"] == decision["spec_hash"]
                and failed and failed <= candidate - original and not red["junit"]["error_identities"]
                and evidence["acceptance"]["passed"] and evidence["integration_obligations"]["passed"],
                "Missing independent negative control or preserved acceptance checks.")
        return decision

    def approve(self, service, candidate):
        require(self.allow_private_merge is True, "Private merge was not authorized.")
        require(self.candidate(service) == candidate, "The tested candidate changed.")
        service.act("approve", candidate["decision_hash"], binding=candidate["binding"],
                    reason="Explicit --allow-private-merge for this disposable local trial only.")

    def completed(self, service, repo, approved):
        status, decision = self._read(service)
        require(self.allow_private_merge is True and approved and status["status"] == decision["status"] == "COMPLETED"
                and status["phase"] == decision["phase"] == "done" and status["completed"] == ["TASK-1"]
                and decision["archived"] and decision["binding"] is None and not decision["approvable"]
                and all(decision[k] == approved[k] for k in ("run_id", "head", "base", "spec_hash"))
                and [(r["decision_hash"], r["binding"]) for r in decision["recent_actions"] if r["action"] == "approve"]
                == [(approved["decision_hash"], approved["binding"])], "No uniquely approved trial completion.")
        merge = sha(decision["merge_sha"])
        require(repo.directory == self.root / "product.git"
                and status["product"]["base_ref_sha"] == status["merge_sha"] == status["head"] == merge
                and repo.parents(merge) == [self.base, approved["head"]]
                and repo.tree(merge) == repo.tree(approved["head"]), "Unexpected private merge or tree.")
        evidence = decision["evidence"]
        executed = _green(evidence["postmerge_evidence"], decision, merge)
        require(executed == _green(approved["evidence"]["candidate_evidence"], approved, approved["head"])
                and evidence["obligations"]["complete"] and evidence["goal_evidence"]["passed"],
                "Missing postmerge acceptance evidence.")
        return merge
