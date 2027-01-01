"""Private trial authorization with disposable Git products and offline peers."""
from contextlib import contextmanager, redirect_stdout
from copy import deepcopy
from dataclasses import replace
from io import StringIO
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent_runtime.git import GitRepository
from agent_runtime.io import Closed
from agent_runtime.service import RunService
import test_project_consult as fixtures
from scripts.history_trials import history_checks as driver
from scripts.history_trials.gates import DIAGNOSTICS, Grant, external_checks


class PrivateTrial(unittest.TestCase):
    def setUp(self):
        peer = self.peer = fixtures.Consultations()
        self.addCleanup(peer.doCleanups)
        peer.setUp()
        self.assertIn("NEEDS_DECISION", peer.start())
        project = peer.trial.project
        self.service = RunService(project.root())
        state = peer.trial.state()
        policy = state["policy"]
        self.repo = GitRepository(project.root() / "product.git", policy["base_branch"])
        self.grant = Grant(project.root(), project.product, state["base"], state["policy_hash"],
                           state["runtime_hash"], frozenset(policy["allowed_paths"]),
                           frozenset(policy["test_paths"]), policy["execution"]["min_tests"], True)

    def test_once_on_exact_candidate_through_postmerge(self):
        grant, service = self.grant, self.service
        candidate = grant.candidate(service)
        with self.assertRaises(Closed):
            replace(grant, allow_private_merge=False).approve(service, candidate)
        with self.assertRaises(Closed):
            grant.approve(service, dict(candidate, decision_hash="b" * 64))
        self.assertEqual(service.decision()["recent_actions"], [])
        grant.approve(service, candidate)
        with self.assertRaises(Closed):
            grant.approve(service, candidate)
        self.peer.call("resume")
        merge = grant.completed(service, self.repo, candidate)
        self.assertEqual(self.repo.parents(merge), [grant.base, candidate["head"]])
        self.assertEqual(self.peer.trial.case.git("rev-parse", "HEAD"), grant.base)
        self.assertEqual(self.peer.trial.case.git("status", "--porcelain"), "")
        approved, = service.decision()["recent_actions"]
        self.assertIn("--allow-private-merge", approved["reason"])
        self.assertEqual(approved["binding"], candidate["binding"])
        with self.assertRaises(Closed):
            grant.completed(service, self.repo, dict(candidate, head=grant.base))
        with self.assertRaises(Closed):
            grant.completed(service, self.repo, None)
        with patch.object(self.repo, "parents", return_value=[candidate["head"], grant.base]):
            with self.assertRaises(Closed):
                grant.completed(service, self.repo, candidate)
        post = service.decision()
        post["evidence"]["postmerge_evidence"]["passed"] = False
        with patch.object(service, "decision", return_value=post), self.assertRaises(Closed):
            grant.completed(service, self.repo, candidate)

    def test_no_extension_of_permissions_or_acceptance_of_missing_evidence(self):
        grant, service = self.grant, self.service
        candidate = grant.candidate(service)
        for settings in (dict(runtime_hash="a"*64), dict(policy_hash="b"*64), dict(base=candidate["head"]),
                         dict(sources=grant.sources | {"other.py"}), dict(tests=frozenset()), dict(minimum=999)):
            with self.subTest(settings=settings), self.assertRaises(Closed):
                replace(grant, **settings).candidate(service)
        for path, value in (
                (("approval_purpose",), "work-plan"), (("risk",), "high"), (("paused",), True),
                (("pending_effect",), "p"),
                (("pull_request",), {"number": 49}), (("approval_findings",), [{"severity": "high"}]),
                (("reviews", "architect_accept", "head"), grant.base),
                (("reviews", "reviewer", "verdict"), "fix"),
                (("evidence", "candidate_evidence", "passed"), False),
                (("evidence", "independent_baseline", "junit", "failed_identities"), [])):
            decision = deepcopy(candidate)
            target = decision
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            with self.subTest(path=path), patch.object(service, "decision", return_value=decision):
                with self.assertRaises(Closed):
                    grant.candidate(service)
        self.assertFalse(service.decision()["recent_actions"])


class IndependentChecks(unittest.TestCase):
    def test_exact_isolated_snapshot_and_success_marker(self):
        revision = "a"*40
        entered = []

        @contextmanager
        def snapshot(head):
            self.assertEqual(head, revision)
            with tempfile.TemporaryDirectory() as root:
                entered.append(Path(root))
                yield entered[-1]

        repo = SimpleNamespace(snapshot=snapshot)
        execution = {"kind": "podman"}
        passed = b"HISTORY_CHECKS_PASSED\n"
        with patch("scripts.history_trials.gates.Verification") as factory:
            verifier = factory.return_value
            with self.assertRaises(Closed):
                external_checks(repo, revision, dict(kind="trusted-local"))
            factory.assert_not_called()
            for flag in (False, True):
                verifier.preflight.return_value = dict(kind="podman", rootless=flag, resource_limits="unavailable")
                with self.assertRaises(Closed):
                    external_checks(repo, revision, execution)
            self.assertEqual(entered, [])
            verifier.preflight.return_value = dict(kind="podman", rootless=True, resource_limits="delegated")
            for code, out, err, accepted in ((0, passed, b"", True), (1, passed, b"", False),
                                              (0, passed, b"warning", False), (0, b"", b"", False),
                                              (0, b"noise\n" + passed, b"", False)):
                verifier.command.return_value = SimpleNamespace(returncode=code, stdout=out, stderr=err)
                self.assertIs(external_checks(repo, revision, execution), accepted)
                command, workdir = verifier.command.call_args.args
                self.assertEqual(workdir, entered[-1])
                self.assertFalse(workdir.exists())
                self.assertEqual(command[:3], ["python3", "-IBS", "-c"])
                self.assertIn("class HistoryChecks", command[3])
                self.assertEqual(command[4:], ["--identify"])

    def test_only_complete_known_failures_identify_a_repair(self):
        names = ["test_selected_receipts_and_binding", "test_partial", "test_selected_metadata",
                 "test_legacy_and_binding"]
        report = ("\n".join(names) + "\n").encode()
        with patch("scripts.history_trials.gates.Verification") as factory:
            verifier = factory.return_value
            verifier.preflight.return_value = dict(kind="podman", rootless=True, resource_limits="delegated")
            repo = SimpleNamespace(snapshot=lambda _: tempfile.TemporaryDirectory())
            for code, out, err, expected in (
                    (1, report, b"", names), (1, b"test_partial\n", b"", ["test_partial"]),
                    (0, report, b"", []), (1, report, b"private", []), (2, report, b"", []),
                    (1, report + b"PRIVATE\n", b"", []), (1, report[:-1], b"", []),
                    (1, report + report, b"", []), (1, b"\xff\n", b"", []), (1, b"\n", b"", [])):
                with self.subTest(code=code, out=out):
                    verifier.command.return_value = SimpleNamespace(returncode=code, stdout=out, stderr=err)
                    problems = []
                    self.assertFalse(external_checks(repo, "a"*40, {"kind": "podman"}, problems=problems))
                    self.assertEqual(problems, expected)

    def test_targeted_cases_cannot_certify_full_results_or_unrequested_repairs(self):
        repo = SimpleNamespace(snapshot=lambda _: tempfile.TemporaryDirectory())
        selection = {"test_not_started", "test_verify_payload"}
        ok = b"HISTORY_SUBSET_PASSED test_not_started test_verify_payload\n"
        with patch("scripts.history_trials.gates.Verification") as factory:
            for bad in (set(), "", "test_partial", ["test_partial"]*2, {"untrusted"}, [None]):
                with self.subTest(bad=bad), self.assertRaises(Closed):
                    external_checks(repo, "a"*40, {"kind": "podman"}, only=bad)
            factory.assert_not_called()
            verifier = factory.return_value
            verifier.preflight.return_value = dict(kind="podman", rootless=True, resource_limits="delegated")
            for code, out, passed, errors in (
                    (0, ok, True, []),
                    (0, b"HISTORY_CHECKS_PASSED\n", False, []),
                    (0, b"HISTORY_SUBSET_PASSED test_not_started\n", False, []),
                    (1, b"test_not_started\n", False, ["test_not_started"]),
                    (1, b"test_not_started\ntest_requestless\n", False, [])):
                verifier.command.return_value = SimpleNamespace(returncode=code, stdout=out, stderr=b"")
                problems = []
                with self.subTest(out=out):
                    self.assertIs(external_checks(repo, "a"*40, {"kind": "podman"},
                                                  problems=problems, only=selection), passed)
                    self.assertEqual(problems, errors)
                    self.assertEqual(verifier.command.call_args.args[0][4:], ["--identify", "--only", *sorted(selection)])
            verifier.command.return_value = SimpleNamespace(returncode=0, stdout=ok, stderr=b"")
            self.assertFalse(external_checks(repo, "a"*40, {"kind": "podman"}))

    def test_bound_driver_is_not_reread_from_disk(self):
        repo = SimpleNamespace(snapshot=lambda _: tempfile.TemporaryDirectory())
        with patch("scripts.history_trials.gates.Verification") as factory, \
                patch.object(Path, "read_text", side_effect=AssertionError("driver changed")):
            verifier = factory.return_value
            verifier.preflight.return_value = dict(kind="podman", rootless=True, resource_limits="delegated")
            verifier.command.return_value = SimpleNamespace(returncode=0, stdout=b"HISTORY_CHECKS_PASSED\n", stderr=b"")
            for bad in (b"bytes", "", "  "):
                with self.assertRaises(Closed):
                    external_checks(repo, "a"*40, {"kind": "podman"}, script=bad)
            verifier.command.assert_not_called()
            self.assertTrue(external_checks(repo, "a"*40, {"kind": "podman"}, script="bound driver"))
            self.assertEqual(verifier.command.call_args.args[0][3], "bound driver")


class CheckProtocol(unittest.TestCase):
    def report(self, *args):
        output = StringIO()
        with redirect_stdout(output):
            code = driver.main(["--identify", *args])
        return code, output.getvalue()

    def test_targeted_and_full_reports_are_distinct_and_exact(self):
        seen = []

        def good(case):
            seen.append(case.id().split(".")[-1])

        with patch.multiple(driver.HistoryChecks, **dict.fromkeys(DIAGNOSTICS, good)):
            self.assertEqual(self.report("--only", "test_requestless"), (0, "HISTORY_SUBSET_PASSED test_requestless\n"))
            self.assertEqual(seen, ["test_requestless"])
            seen.clear()
            self.assertEqual(self.report(), (0, "HISTORY_CHECKS_PASSED\n"))
            self.assertEqual(seen, sorted(DIAGNOSTICS))
        self.assertLessEqual(len(" ".join(DIAGNOSTICS.values())), 900)

    def test_no_diagnostics_for_incomplete_driver_or_infrastructure_failure(self):
        for args in (("--only",), ("--only", "bad"), ("--only", "test_partial", "test_partial"),
                     ("--only", "test_partial", "test_not_started"), ("--unknown",)):
            self.assertEqual(self.report(*args), (2, ""))
        with patch.object(driver.HistoryChecks, "test_requestless", None):
            self.assertEqual(self.report("--only", "test_partial"), (2, ""))
        for error in (unittest.SkipTest("private"), TimeoutError("private")):
            with patch.object(driver.HistoryChecks, "test_partial", side_effect=error):
                self.assertEqual(self.report("--only", "test_partial"), (2, ""))

    def test_d409_failures_are_distinguishable_without_forwarding_product_text(self):
        def assertion(case):
            case.fail("PRIVATE_CANARY")

        names = ["test_not_started", "test_requestless", "test_verify_payload"]
        replacements = dict.fromkeys(DIAGNOSTICS, lambda case: None)
        replacements.update(dict.fromkeys(names, assertion))
        with patch.multiple(driver.HistoryChecks, **replacements):
            self.assertEqual(self.report(), (1, "\n".join(names) + "\n"))
            self.assertEqual(self.report("--only", names[0]), (1, names[0] + "\n"))
