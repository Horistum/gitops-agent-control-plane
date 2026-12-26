"""People act in the pull request, owners command the run, and GitHub shows changes late.

The run recognises what is not its own work, names it and never touches it. Its owner
can leave at every point, also while GitHub is unreachable.
"""
from io import BytesIO
import os
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from harness import Delivery, DeliveryTestCase, InProcessProvider, Store, Unavailable, usage_report
from test_situations import CLEAN_PASS, MOVED_BASE


class PullRequestTests(DeliveryTestCase):
    def assert_stops(self, run, *names):
        report = run.drive()
        self.assertEqual(report["status"], "BLOCKED_POLICY", report)
        for name in names:
            self.assertIn(name, report["reason"])

    def assert_leaves(self, run, *names, **outcome):
        self.assertEqual(run.act("cancel"), "CANCELLED")
        self.assert_cancelled(run, **outcome)
        for name in names:
            self.assertIn(name, run.state["reason"])
            self.assertIn(name, run.state["archive"][-1]["unsettled"])

    def test_someone_squashes_the_pull_request(self):
        run = self.waiting_for_checks()
        commit = run.github.merge(run.github.pr, squash=True)
        self.assert_stops(run, "Pull request 1 was merged outside this run as " + commit)
        self.assertIn("refused", run.act("replan"))
        self.assert_leaves(run, commit, merges=1)

    def test_someone_merges_before_the_run_has_seen_the_checks(self):
        run = self.waiting_for_checks()
        commit = run.github.merge(run.github.pr)
        self.assert_stops(run, "Pull request 1 was merged outside this run as " + commit)
        self.assertEqual(run.act("cancel"), "RUNNING")
        self.assert_cancelled(run, merges=1)
        self.assertIn(f"Merge {commit} is not verified", run.state["reason"])

    def test_someone_is_faster_with_the_same_merge(self):
        for moment in ("GET pulls/1", "GET branches", "PUT"):
            with self.subTest(moment=moment):
                run = self.delivery()
                run.drive(until=lambda step: step["phase"] == "merge")
                run.disturb(moment, lambda: run.github.merge(run.github.pr))
                self.assert_delivered(run)

    def test_someone_closes_the_pull_request(self):
        for command in ("cancel", "replan"):
            with self.subTest(command=command):
                run = self.waiting_for_checks()
                run.github.pr["state"] = "closed"
                self.assert_stops(run, "Pull request 1 was closed outside this run without a merge")
                self.assertEqual(run.act(command), {"cancel": "CANCELLED", "replan": "RUNNING"}[command])
                if command == "cancel":
                    self.assert_cancelled(run)
                else:
                    self.assert_delivered(run, calls=CLEAN_PASS - 1, pulls=2)

    def pushed(self):
        run = self.waiting_for_checks()
        commit = run.commit({"app.py": "def value():\n    return 2  # by hand\n"}, onto=run.github.pr["head"]["ref"])
        self.assert_stops(run, "Pull request 1 shows commit " + commit)
        return run, commit

    def test_someone_pushes_to_the_pull_request(self):
        run, commit = self.pushed()
        self.assert_leaves(run, commit, "it was left open", open_pulls=1)

    def test_a_new_attempt_starts_after_the_changed_pull_request_is_closed(self):
        run, commit = self.pushed()
        self.assertIn(commit, run.act("replan"))
        self.assertNotIn("owner_intent", run.state)
        self.assertEqual(run.github.pr["state"], "open")
        run.github.pr["state"] = "closed"
        self.assertEqual(run.act("replan"), "RUNNING")
        self.assert_delivered(run, calls=CLEAN_PASS - 1, pulls=2)

    def test_someone_selects_another_base_branch(self):
        run = self.waiting_for_checks()
        run.github.pr["base"]["ref"] = "release"
        self.assert_stops(run, "Pull request 1 belongs to another repository or base branch")
        self.assert_leaves(run, "it was left open", open_pulls=1)

    def test_a_draft_waits_until_it_is_ready(self):
        run = self.waiting_for_checks()
        run.github.pr["draft"] = True
        self.assertEqual(run.drive(limit=6)["status"], "WAITING_EXTERNAL")
        run.github.pr["draft"] = False
        self.assert_delivered(run)


class OwnerTests(DeliveryTestCase):
    def test_cancel_is_saved_during_an_outage_and_finished_later(self):
        run = self.waiting_for_checks()
        run.down = True
        self.assertIn("refused", run.act("cancel"))
        self.assertEqual(run.state["status"], "WAITING_EXTERNAL")
        self.assertEqual([row["action"] for row in run.state["human_actions"]], ["cancel"])
        run.drive(limit=3)
        run.down = False
        self.assert_cancelled(run)

    def test_cancel_respects_the_time_that_github_names(self):
        run = self.waiting_for_checks()

        def limit():
            raise HTTPError("pulls", 429, "limited", {"Retry-After": "300"}, BytesIO(b"{}"))

        run.disturb("GET pulls", limit)
        self.assertIn("refused", run.act("cancel"))
        asked, due = len(run.contacts), run.now + 300
        self.assertEqual(run.tick()["technical_recovery"]["next_attempt"], due)
        self.assertEqual(len(run.contacts), asked)
        self.assert_cancelled(run)
        self.assertEqual(run.now, due)

    def test_repeating_cancel_ends_the_run_and_names_what_is_left(self):
        for stage, left in (("ci", "Pull request 1 may still be open"), ("publish", "may have an open pull request")):
            with self.subTest(stage=stage):
                run = self.waiting_for_checks() if stage == "ci" else self.delivery()
                if stage == "publish":
                    run.drive_into("POST pulls", "drop-after")
                run.down = True
                self.assertIn("refused", run.act("cancel"))
                self.assertEqual(run.act("cancel"), "CANCELLED")
                self.assertIn(left, run.state["reason"])
                self.assert_cancelled(run, open_pulls=1)

    def test_an_answer_in_an_unexpected_shape_does_not_hold_the_owner(self):
        for answer in (b"[]", b"null", b'{"number": 1}', b'{"number": 2, "state": "closed"}'):
            with self.subTest(answer=answer):
                run = self.waiting_for_checks()

                def repeat():
                    run.disturb("", repeat)
                    return BytesIO(answer)

                run.disturb("", repeat)
                if run.act("cancel") != "CANCELLED":
                    self.assertEqual(run.act("cancel"), "CANCELLED")
                self.assertIn("Pull request 1", run.state["reason"])
                self.assertIn("open", run.state["reason"])
                self.assert_cancelled(run, open_pulls=1)

    def test_an_owner_command_does_not_wait_for_the_next_attempt(self):
        run = self.delivery()
        run.drive_into("POST pulls", "drop-after")
        self.assertGreater(run.state["technical_recovery"]["next_attempt"], run.now)
        self.assertEqual(run.act("reconcile"), "RUNNING")
        self.assertEqual(run.tick()["phase"], "ci")

    def test_cancel_replaces_an_unfinished_new_attempt(self):
        run = self.waiting_for_checks()
        run.down = True
        self.assertIn("refused", run.act("replan"))
        self.assertIn("refused", run.act("cancel"))
        self.assertIn("being cancelled", run.act("replan"))
        self.assertNotIn("replan", run.decision["actions"])
        run.down = False
        self.assert_cancelled(run)

    def test_nothing_published_is_left_without_a_question_to_github(self):
        run = self.delivery()
        run.down = True
        self.assertEqual(run.act("cancel"), "CANCELLED")
        self.assert_cancelled(run, pulls=0)
        self.assertEqual(run.contacts, [])

    def test_an_unanswered_model_call_does_not_hold_the_owner(self):
        for phase in ("discovery", "architect"):
            for command in ("cancel", "replan"):
                with self.subTest(phase=phase, command=command):
                    lost = []

                    def lose(payload, *_):
                        if payload["phase"] == phase and not lost:
                            lost.append(phase)
                            raise Unavailable("the answer of the model got lost")

                    run = Delivery.start(self.directory / phase / command, provider=InProcessProvider(lose))
                    self.assertEqual(run.drive()["diagnostic"]["code"], "MODEL_OUTCOME_UNKNOWN")
                    self.assertLessEqual({"cancel", "replan"}, set(run.decision["actions"]))
                    calls = len(run.calls)
                    self.assertEqual(run.act(command), {"cancel": "CANCELLED", "replan": "RUNNING"}[command])
                    if command == "cancel":
                        self.assert_cancelled(run, pulls=0)
                    else:
                        self.assert_delivered(run, calls=calls + CLEAN_PASS)
                    usage = usage_report(Store(run.run))  # the lost call stays counted
                    self.assertEqual((usage["reserved_calls"], usage["unknown_outcomes"]), (len(run.calls), 1))

    def test_a_finished_run_stays_finished(self):
        delivered, cancelled = self.delivery(), self.delivery()
        delivered.drive()
        cancelled.act("cancel")
        for run, status in ((delivered, "COMPLETED"), (cancelled, "CANCELLED")):
            for command in ("cancel", "replan"):
                with self.subTest(status=status, command=command):
                    self.assertIn("already ended", run.act(command))
                    self.assertEqual(run.state["status"], status)
                    self.assertNotIn(command, run.decision["actions"])

    def test_a_refused_token_costs_neither_the_attempt_nor_an_endless_wait(self):
        run = self.waiting_for_checks()

        def refuse():
            run.disturb("GET", refuse)
            return "refuse"

        run.disturb("GET", refuse)
        report = run.drive()
        self.assertEqual((report["status"], report["diagnostic"]["code"]), ("FAILED", "TECHNICAL_RETRY_EXHAUSTED"))
        run.plan.clear()
        self.assertEqual(run.act("continue"), "RUNNING")
        self.assert_delivered(run)

    def test_a_missing_token_is_a_reason_to_wait(self):
        run = self.waiting_for_checks()
        with patch.dict(os.environ):
            del os.environ["DELIVERY_TEST_TOKEN"]
            report = run.drive(limit=3)
        self.assertEqual((report["status"], report["diagnostic"]["code"]), ("WAITING_EXTERNAL", "CREDENTIALS_UNAVAILABLE"))
        self.assert_delivered(run)

    def merged(self, conclusion):
        """The merge took place, and its checks end like this."""
        run = self.delivery()
        run.drive(until=lambda step: step["phase"] == "postmerge")
        run.github.checks = lambda revision: conclusion
        report = run.drive(limit=3)
        self.assertEqual(report["status"], "FAILED" if conclusion else "WAITING_EXTERNAL", report)
        self.assertEqual(run.act("cancel"), "RUNNING")
        return run, "Merge " + run.github.pr["merge_commit_sha"]

    def test_the_owner_leaves_a_merge_whose_checks_never_arrive(self):
        run, merge = self.merged(None)
        self.assertEqual(run.drive(limit=3)["status"], "WAITING_EXTERNAL")
        self.assertEqual(run.act("cancel"), "CANCELLED")
        self.assertIn(merge + " was not verified", run.state["reason"])
        self.assert_cancelled(run, merges=1)

    def test_the_owner_leaves_a_merge_whose_checks_fail(self):
        run, merge = self.merged("failure")
        self.assert_cancelled(run, merges=1)
        self.assertIn(merge + " is not verified", run.state["reason"])


class GitHubTests(DeliveryTestCase):
    def test_the_pull_request_list_shows_a_new_pull_request_late(self):
        run = self.delivery().disturb("POST pulls", "drop-after")
        run.github.unlisted = 2
        self.assert_delivered(run)

    def test_a_pull_request_shows_its_merge_late(self):
        run = self.delivery().disturb("PUT", "drop-after")
        run.github.lag = 3
        self.assert_delivered(run)

    def test_a_pull_request_shows_a_push_late(self):
        run = self.waiting_for_checks()
        run.github.lag = 2
        run.move_base()
        self.assert_delivered(run, calls=MOVED_BASE)

    def test_the_trial_merge_of_an_older_base_is_not_evidence(self):
        run = self.waiting_for_checks("integration")
        older, trials = run.remote.resolve("main"), []
        run.move_base()
        compute = run.github._mergeability

        def late(pull):
            state = compute(pull)
            if len(trials) < 2:
                trials.append(run.remote._commit_tree(run.remote.text("rev-parse", older + "^{tree}"),
                                                      [older, pull["head"]["sha"]], "older-trial"))
                state["merge_commit_sha"] = trials[-1]
            return state

        run.github._mergeability = late
        self.assert_delivered(run, calls=MOVED_BASE)
        self.assertEqual(len(trials), 2)
        self.assertNotIn(run.state["archive"][0]["integration_evidence"]["head"], trials)

    def test_an_approval_holds_for_one_candidate_only(self):
        run = self.delivery("approval", gateway=True)
        self.assertEqual(run.drive()["status"], "NEEDS_DECISION")
        first = run.decision["binding"]
        self.assertEqual(run.act("approve", binding=first), "RUNNING")
        run.disturb("PUT", "base+drop-before")
        self.assertEqual(run.drive()["status"], "NEEDS_DECISION")
        second = run.decision["binding"]
        self.assertNotEqual(first, second)
        self.assertIn("refused", run.act("approve", binding=first))
        self.assertEqual(run.act("approve", binding=second), "RUNNING")
        self.assert_delivered(run, calls=MOVED_BASE)

    def test_the_owner_has_the_final_tip_observed_again(self):
        outage = self.directory / "outage"
        run = Delivery.start(self.directory / "run", files={"tests/test_old.py": (
            "import os, unittest\nclass Old(unittest.TestCase):\n"
            f"    def test_old(self): self.assertFalse(os.path.exists({str(outage)!r}))\n")})
        run.drive(until=lambda step: step["completed"] and step["phase"] == "reconcile")
        outage.touch()
        run.move_base()
        report = run.drive(limit=4)
        self.assertEqual((report["status"], report["diagnostic"]["code"]), ("WAITING_EXTERNAL", "GOAL_NOT_KEPT"))
        outage.unlink()
        self.assertEqual(run.drive(limit=4)["status"], "WAITING_EXTERNAL")  # the same tip is observed once
        run.disturb("git fetch", "drop-before").tick()
        self.assertEqual(run.act("reverify", binding=run.decision["reverification_binding"]), "RUNNING")
        self.assert_delivered(run, calls=CLEAN_PASS)


if __name__ == "__main__":
    unittest.main()
