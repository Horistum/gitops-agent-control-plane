"""Rate-limit recovery and the read-to-write boundary during a GitHub merge."""
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from agent_runtime.actions import action
from agent_runtime.controller import Controller
from agent_runtime.decisions import owner_actions
from agent_runtime.git import GitRepository
from agent_runtime.github import GitHub
from agent_runtime.io import Closed, Unavailable, digest, run
from github_double import GitHubDouble
from runtime_support import InProcessProvider, build_product, goal, policy


PUBLICATION = {"repository": "owner/product", "token_env": "UNUSED",
               "required_checks": [{"name": "tests", "app_id": 15368}]}


class RateLimitTests(unittest.TestCase):
    def request(self, status, headers, body=b""):
        client = GitHub(PUBLICATION, "main", credentials=Mock(resolve=Mock(return_value="local")))
        failure = HTTPError("mock", status, "", headers, BytesIO(body))
        with patch.object(client.opener, "open", side_effect=failure), patch("agent_runtime.github.time.time", return_value=1000):
            client.pull(1)

    def test_primary_secondary_and_transport_delays(self):
        primary = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1190"}
        secondary = b'{"message":"You have exceeded a secondary rate limit. Please wait."}'
        for status, headers, body, delay in [
                (403, primary, b"", 190),
                (403, {**primary, "Retry-After": "100"}, b"", 190),
                (429, {**primary, "retry-after": "230"}, b"", 230),
                (403, {"retry-after": "90"}, b"", 90),
                (403, {"x-ratelimit-remaining": "0"}, b"", 60),
                (403, {}, secondary, 60), (429, {}, b"", 60),
                (403, {}, secondary.replace(b". Please wait.", b" and have been temporarily blocked."), 60),
                (429, {"Retry-After": "7200"}, b"", 7200),
                (503, {"Retry-After": "11"}, b"", 11), (503, {}, b"", 0)]:
            with self.subTest(status=status, headers=headers):
                with self.assertRaises(Unavailable) as caught:
                    self.request(status, headers, body)
                self.assertEqual(caught.exception.retry_after, delay)

    def test_permission_denials_stay_closed(self):
        for status, headers, body in [
                (403, {}, b'{"message":"Access denied"}'),
                (403, {"X-RateLimit-Remaining": "29", "X-RateLimit-Reset": "1010"}, b""),
                (403, {"Retry-After": "bad"}, b"incomplete"),
                (401, {"Retry-After": "10"}, b"")]:
            with self.subTest(status=status, headers=headers), self.assertRaises(Closed):
                self.request(status, headers, body)


class MergeReadinessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        product, remote = root / "product", root / "remote.git"
        build_product(product)
        run(["git", "clone", "--bare", str(product), str(remote)])
        self.peer = GitHubDouble(GitRepository(remote, "main"))
        self.github = GitHub(PUBLICATION, "main", transport=self.peer)
        self.run_dir = root / "run"
        engine = Controller.start(self.run_dir, policy(product), goal(approval=True), trusted_local=True)
        engine.repo.text("remote", "set-url", "origin", str(remote))
        self.now = 100
        self.restart()
        self.first = self.approval()
        action(self.run_dir, "approve", self.first)

    def restart(self):
        self.engine = Controller(self.run_dir, github=self.github, reasoning=InProcessProvider(), clock=lambda: self.now)

    def approval(self):
        for _ in range(35):
            step = self.engine.tick()
            if step["status"] != "RUNNING":
                self.assertEqual(step["status"], "NEEDS_DECISION", step)
                self.assertEqual(step["approval_purpose"], "candidate-merge")
                return step["approval"]
        self.fail("No approval request")

    def move_base(self):
        remote = self.peer.remote
        base = remote.resolve("main")
        update = {"path": "README.md", "expected_sha256": digest(remote.read(base, "README.md")),
                  "delete": False, "content": "Updated by another contributor\n"}
        new = remote.commit(base, [update], "concurrent-change", allowed=["README.md"], protected=[])
        remote.text("update-ref", "refs/heads/main", new, base)
        return new

    def test_waiting_for_review_allows_refresh_and_revokes_old_approval(self):
        self.peer.review_missing = True
        self.assertEqual(self.engine.tick()["status"], "WAITING_EXTERNAL")
        self.restart()
        self.assertIsNone(self.engine.state["pending"])
        self.assertIn("cancel", owner_actions(self.engine.state))
        new = self.move_base()
        self.assertEqual(self.engine.tick()["phase"], "baseline")
        self.assertEqual(self.engine.task["base"], new)
        self.assertNotIn("approval", self.engine.task)
        self.peer.review_missing = False
        second = self.approval()
        self.assertNotEqual(second, self.first)
        with self.assertRaises(Closed):
            action(self.run_dir, "approve", self.first)
        self.assertEqual(self.peer.merges, 0)
        action(self.run_dir, "approve", second)
        self.assertEqual(self.engine.tick()["phase"], "postmerge")
        self.assertEqual(self.peer.merges, 1)

    def test_move_between_candidate_gate_and_readiness_has_no_pending_write(self):
        original_pull, reads = self.github.pull, []

        def move_before_readiness(number):
            reads.append(number)
            if len(reads) == 2:  # The first read has asked whether the candidate is merged.
                self.move_base()
            return original_pull(number)

        with patch.object(self.github, "pull", side_effect=move_before_readiness):
            self.assert_no_write_for_a_moved_base()

    def test_move_during_the_readiness_check_has_no_pending_write(self):
        with patch.object(self.github, "governance", side_effect=self.move_base):
            self.assert_no_write_for_a_moved_base()

    def assert_no_write_for_a_moved_base(self):
        self.assertEqual(self.engine.tick()["status"], "WAITING_EXTERNAL")
        self.assertIsNone(self.engine.state["pending"])
        self.assertEqual(self.engine.tick()["phase"], "baseline")
        self.assertEqual(self.peer.merges, 0)

    def test_conflicting_checks_prevent_a_merge_that_github_would_accept(self):
        observed = self.github.checks
        with patch.object(self.github, "checks", side_effect=lambda head: {**observed(head), "status": "conflict", "passed": False}):
            step = self.engine.tick()
        self.assertEqual((step["status"], step["reason"]),
                         ("WAITING_EXTERNAL", "Exact candidate checks are not successful (conflict)"))
        self.assertIsNone(self.engine.state["pending"])
        self.assertEqual(self.peer.merges, 0)

    def test_wrong_pr_identity_stops_before_writing_an_intent(self):
        self.peer.pr["number"] += 1
        self.assertEqual(self.engine.tick()["status"], "BLOCKED_POLICY")
        self.assertIsNone(self.engine.state["pending"])
        self.assertEqual(self.peer.merges, 0)

    def test_read_failure_honors_delay_without_a_write_reservation(self):
        with patch.object(self.github, "pull", side_effect=Unavailable("rate limited", retry_after=90)):
            self.assertEqual(self.engine.tick()["status"], "WAITING_EXTERNAL")
        self.restart()
        self.assertIsNone(self.engine.state["pending"])
        self.assertEqual(self.engine.state["technical_recovery"]["next_attempt"], 190)
        self.now = 189
        self.assertEqual(self.engine.tick()["status"], "WAITING_EXTERNAL")
        self.assertEqual(self.peer.merges, 0)
        self.now = 190
        self.assertEqual(self.engine.tick()["phase"], "postmerge")
        self.assertEqual(self.peer.merges, 1)

    def test_a_delay_of_hours_is_kept_for_a_read_and_for_the_merge(self):
        def limited(method):
            def transport(path, asked, body):
                if asked == method:
                    raise Unavailable("rate limited", retry_after=7200)
                return self.peer(path, asked, body)
            return patch.object(self.github, "transport", side_effect=transport)

        for method, start in (("GET", 100), ("PUT", 7300)):
            with self.subTest(method=method):
                self.now = start
                with limited(method):
                    self.assertEqual(self.engine.tick()["status"], "WAITING_EXTERNAL")
                self.restart()
                self.assertEqual(self.engine.state["technical_recovery"]["next_attempt"], start + 7200)
                self.now = start + 7199
                with patch.object(self.github, "api", side_effect=AssertionError("asked before the deadline")):
                    self.assertEqual(self.engine.tick()["status"], "WAITING_EXTERNAL")
        self.now = 14500
        self.assertEqual(self.engine.tick()["phase"], "postmerge")
        self.assertEqual(self.peer.merges, 1)

    def test_durable_receipt_replays_without_another_readiness_check(self):
        self.engine.store.after_receipt = Mock(side_effect=Unavailable("interrupted"))
        self.assertEqual(self.engine.tick()["status"], "WAITING_EXTERNAL")
        self.assertEqual(self.engine.state["pending"]["kind"], "merge")
        self.assertEqual(self.peer.merges, 1)
        self.now = self.engine.state["technical_recovery"]["next_attempt"]
        self.restart()
        with patch.object(self.github, "api", side_effect=AssertionError("unexpected GitHub API call")):
            self.assertEqual(self.engine.tick()["phase"], "postmerge")
        self.assertEqual(self.peer.merges, 1)

    def test_uncertain_write_is_settled_by_the_pull_request_before_a_changed_base_counts(self):
        def disconnected(path, method, body):
            if method == "PUT":
                raise Unavailable("lost connection")
            return self.peer(path, method, body)

        with patch.object(self.github, "transport", side_effect=disconnected):
            self.assertEqual(self.engine.tick()["status"], "WAITING_EXTERNAL")
        pending = self.engine.state["pending"]
        self.assertEqual(pending["kind"], "merge")
        self.assertIn("cancel", owner_actions(self.engine.state))
        self.now = self.engine.state["technical_recovery"]["next_attempt"]
        self.move_base()
        self.restart()
        self.assertEqual(self.engine.tick()["phase"], "baseline")
        self.assertIsNone(self.engine.state["pending"])
        self.assertEqual(self.engine.state["abandoned_effects"],
                         [{**pending, "released": "the pull request is not merged"}])
        self.assertNotIn("approval", self.engine.task)
        self.assertEqual(self.peer.merges, 0)
