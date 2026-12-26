"""People act in the pull request, owners command the run, and GitHub shows changes late.

The run recognises what is not its own work, names it and never touches it. Its owner
can leave at every point, also while GitHub is unreachable.
"""
import copy
from io import BytesIO
import json
import os
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from harness import (FATAL, KILLED, Closed, Delivery, DeliveryTestCase, Died, GitRepository, InProcessProvider, Store,
                     Unavailable, Verification, explanation_document, usage_report)
from agent_runtime.formatting import explain_text
from agent_runtime.reverification import recovery_binding
from test_situations import CLEAN_PASS, MOVED_BASE


class PullRequestTests(DeliveryTestCase):
    def assert_stops(self, run, *names, conclusion=None):
        """The checks of a pull request that somebody has changed or closed may never finish."""
        run.github.checks = lambda revision: conclusion
        report = run.drive(limit=8)
        run.github.checks = lambda revision: "success"
        self.assertEqual((report["status"], report["diagnostic"]["code"]), ("BLOCKED_POLICY", "PULL_REQUEST_CHANGED"), report)
        self.assertIsNone(report["technical_recovery"])  # A held run makes no next attempt.
        for name in names:
            self.assertIn(name, report["reason"])

    def assert_leaves(self, run, *names, **outcome):
        self.assertEqual(run.act("cancel"), "CANCELLED")
        self.assert_cancelled(run, **outcome)
        for name in names:
            self.assertIn(name, run.state["reason"])
            self.assertIn(name, run.state["archive"][-1]["unsettled"])
        shown = explain_text(explanation_document(Store(run.run)))
        for text in ("settle by hand what is still open", "Left by an attempt"):
            self.assertIn(text, shown)

    def test_someone_squashes_the_pull_request(self):
        for phase, reason in (("ci", "Pull request 1 was merged outside this run as {}"),
                              ("merge", "Merge {} of pull request 1 does not join the verified base and candidate")):
            with self.subTest(phase=phase):
                run = self.waiting_for_checks()
                if phase == "merge":
                    run.drive(until=lambda step: step["phase"] == "merge")
                commit = run.github.merge(run.github.pr, squash=True)
                self.assert_stops(run, reason.format(commit))
                self.assertIn("refused", run.act("replan"))
                self.assert_leaves(run, commit, merges=1)

    def test_someone_merges_before_the_run_has_seen_the_checks(self):
        for goal_kind in ("one", "integration"):
            with self.subTest(goal=goal_kind):
                run = self.waiting_for_checks(goal_kind)
                commit = run.github.merge(run.github.pr)
                self.assert_stops(run, "Pull request 1 was merged outside this run as " + commit)
                self.assertIn(commit, run.act("replan"))
                self.assertIn(commit, run.state["reason"])
                self.assertEqual(run.decision["actions"], ["pause", "cancel"])
                self.assert_leaves(run, commit, "before this run had all evidence", merges=1)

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

    def test_someone_settles_the_older_candidate_before_the_new_one_is_published(self):
        run = self.refreshed()
        run.github.pr["state"] = "closed"
        self.assert_stops(run, "Pull request 1 was closed outside this run without a merge")
        run = self.refreshed()
        run.contacts.clear()
        run.disturb("GET pulls/1", lambda: run.github.merge(run.github.pr))
        self.assert_stops(run, "Pull request 1 shows commit")
        self.assertNotIn("git push", run.contacts)
        self.assert_leaves(run, "it was merged as " + run.github.pr["merge_commit_sha"], merges=1)

    def test_someone_sets_the_branch_back_and_closes_the_pull_request(self):
        run = self.refreshed()
        older = run.github.pr["head"]["sha"]
        run.drive(until=lambda step: step["phase"] == "ci")
        run.remote.text("update-ref", "refs/heads/" + run.github.pr["head"]["ref"], older)
        run.github._follow_pushes()
        run.github.pr["state"] = "closed"
        self.assert_stops(run, "Pull request 1 was closed outside this run without a merge")

    def test_someone_acts_before_the_publication_is_known(self):
        run = self.delivery()
        run.drive_into("POST pulls", "drop-after")
        first = run.github.pr
        first["state"] = "closed"
        self.assert_stops(run, "Pull request 1 was closed outside this run without a merge")
        run.github._open({"head": first["head"]["ref"], "base": "main", "draft": False})
        self.assertIn("refused", run.act("cancel"))
        self.assert_leaves(run, "several pull requests: 1, 2", pulls=2, open_pulls=1)

    def pushed(self, goal_kind="one", conclusion=None):
        run = self.waiting_for_checks(goal_kind)
        commit = run.commit({"app.py": "def value():\n    return 2  # by hand\n"}, onto=run.github.pr["head"]["ref"])
        self.assert_stops(run, "Pull request 1 shows commit " + commit, conclusion=conclusion)
        self.assertEqual(run.calls, [])  # Nobody repairs a pull request that another person has changed.
        return run, commit

    def test_someone_pushes_to_the_pull_request(self):
        for goal_kind, conclusion in (("one", "success"), ("one", "failure"), ("one", None), ("integration", "success")):
            with self.subTest(goal=goal_kind, conclusion=conclusion):
                run, commit = self.pushed(goal_kind, conclusion)
                self.assert_leaves(run, commit, "it was left open", open_pulls=1)

    def test_someone_pushes_before_the_refreshed_candidate_is_published(self):
        run = self.refreshed()
        commit = run.commit({"HAND.md": "By hand\n"}, onto=run.github.pr["head"]["ref"])
        run.contacts.clear()
        self.assert_stops(run, "Pull request 1 shows commit " + commit)
        self.assertNotIn("git push", run.contacts)

    def test_a_new_attempt_starts_after_the_changed_pull_request_is_closed(self):
        run, commit = self.pushed()
        self.assertRegex(run.act("replan"), f"shows commit {commit}.*Close it by hand, then repeat replan$")
        self.assertNotIn("owner_intent", run.state)
        self.assertEqual(run.github.pr["state"], "open")
        run.github.pr["state"] = "closed"
        self.assertEqual(run.act("replan"), "RUNNING")
        self.assert_delivered(run, calls=CLEAN_PASS - 1, pulls=2)

    def test_a_refused_new_attempt_holds_the_run_with_its_reason(self):
        saved, commit = self.pushed()
        saved.down = True
        self.assertIn("refused", saved.act("replan"))  # The outage has replaced the reason of the earlier hold.
        deaths = [None] + [(number, moment) for number in (1, 2, 3) for moment in ("before", "after")]
        for step in ("tick", "replan"):
            for death in deaths:
                with self.subTest(step=step, death=death):
                    run = Delivery.copy(saved.directory, self.directory / f"{step}-{deaths.index(death)}")
                    run.github.pulls, run.last_write = copy.deepcopy(saved.github.pulls), death
                    run.tick() if step == "tick" else run.act(step)
                    run.last_write = None
                    for _ in range(2 if death else 1):
                        run.tick()
                    self.assertEqual(run.state["status"], "BLOCKED_POLICY")
                    self.assertIn("shows commit " + commit, run.state["reason"])
                    self.assertIsNone(run.state.get("owner_intent"))

    def test_someone_merges_a_pull_request_that_was_changed(self):
        run, commit = self.pushed()
        merge = run.github.merge(run.github.pr)
        self.assertRegex(run.act("replan"), f"shows commit {commit}.*merged as {merge}$")
        self.assertNotIn("replan", run.decision["actions"])
        self.assert_leaves(run, merge, merges=1)

    def test_someone_closes_the_pull_request_and_merges_its_branch_with_git(self):
        run = self.waiting_for_checks()
        run.remote.merge_local(run.remote.resolve("main"), run.github.pr["head"]["sha"], "by hand")
        run.github.pr["state"] = "closed"
        self.assert_stops(run, "Pull request 1 was closed outside this run without a merge")
        self.assertIn("the base branch contains its commit", run.act("replan"))
        self.assert_leaves(run, "the base branch contains its commit")

    def test_what_github_refuses_for_a_reason_is_not_recommended_again(self):
        run = self.waiting_for_checks()
        run.move_base()
        run.disturb("git push", lambda: run.github.pr.update(state="closed"))
        report = run.drive()
        self.assertEqual((report["status"], run.state["pending"]["kind"]), ("BLOCKED_POLICY", "publish"), report)
        self.assertEqual(run.advice, "replan")
        self.assertEqual(run.act("replan"), "RUNNING")
        self.assert_delivered(run, calls=MOVED_BASE + CLEAN_PASS - 1, pulls=2)

    def test_someone_selects_another_base_branch(self):
        for moment in ("while its checks run", "while the run prepares the merge"):
            with self.subTest(moment):
                run = self.waiting_for_checks()
                merging = moment == "while the run prepares the merge"
                if merging:
                    run.drive(until=lambda step: step["phase"] == "merge")
                run.disturb("git fetch", lambda: run.github.pr["base"].update(ref="release"))
                self.assert_stops(run, "Pull request 1 belongs to another repository or base branch",
                                  conclusion="success" if merging else None)
                self.assert_leaves(run, "it was left open", open_pulls=1)

    def test_a_pull_request_between_other_repositories_is_not_ours(self):
        for side in ("base", "head"):
            with self.subTest(side):
                run = self.waiting_for_checks()
                run.github.pr[side]["repo"] = {"full_name": "fork/Product"}
                self.assert_stops(run, "Pull request 1 belongs to another repository or base branch")

    def test_someone_merges_the_candidate_into_another_branch(self):
        for before in ((), ("replan",)):
            with self.subTest(before=before):
                run = self.delivery("approval")
                self.assertEqual(run.drive()["status"], "NEEDS_DECISION")
                base, head = run.remote.resolve("main"), run.github.pr["head"]["sha"]
                commit = run.remote._commit_tree(run.remote.text("rev-parse", head + "^{tree}"), [base, head], "elsewhere")
                run.remote.text("update-ref", "refs/heads/release", commit)
                run.github.pr.update(state="closed", merged_at="2026-01-01T00:00:00Z", merge_commit_sha=commit)
                run.github.pr["base"]["ref"] = "release"
                for command in before:
                    self.assertIn("it was merged as " + commit, run.act(command))
                self.assert_leaves(run, "belongs to another repository or base branch; it was merged as " + commit)

    def undecided(self, **merge):
        """The owner is still asked about a candidate that somebody has merged already."""
        run = self.delivery("approval")
        self.assertEqual(run.drive()["status"], "NEEDS_DECISION")
        return run, run.github.merge(run.github.pr, **merge)

    def test_a_merge_by_someone_else_does_not_replace_the_required_approval(self):
        for saved in (False, True):
            with self.subTest(saved=saved):
                run, commit = self.undecided()
                run.down = saved
                self.assertEqual("refused" in run.act("replan"), saved)
                run.down = False
                report = run.drive()
                self.assertEqual(report["status"], "NEEDS_DECISION", report)
                self.assertIn("already merged as " + commit, report["reason"])
                self.assertNotIn("replan", run.decision["actions"])
                self.assertEqual(run.act("approve", binding=run.decision["binding"]), "RUNNING")
                self.assert_delivered(run)
                delivered = run.state["archive"][0]
                self.assertEqual(delivered["approval"], delivered["approval_required"])

    def test_a_refused_new_attempt_stops_at_a_merge_that_the_run_cannot_prove(self):
        def unpublished():
            """The answer to the first publication got lost, so the run does not know its pull request yet."""
            run = self.delivery()
            run.drive_into("POST pulls", "drop-after")
            return run, run.github.merge(run.github.pr, squash=True)

        def unready():
            run = self.delivery()
            run.drive(until=lambda step: step["phase"] == "merge")
            run.github.review_missing = True
            self.assertEqual(run.drive(limit=2)["status"], "WAITING_EXTERNAL")
            return run, run.github.merge(run.github.pr, squash=True)

        for prepare in (unpublished, unready, lambda: self.undecided(squash=True)):
            with self.subTest(prepare):
                run, commit = prepare()
                self.assertIn(commit, run.act("replan"))
                self.assertEqual(run.state["status"], "BLOCKED_POLICY")
                self.assertIn(commit, run.state["reason"])
                self.assertEqual(run.decision["actions"], ["pause", "cancel"])
                self.assert_leaves(run, commit, merges=1)

    def test_the_question_for_an_approval_names_a_merge_that_took_place(self):
        run = self.delivery("approval")
        run.drive(until=lambda step: step["phase"] == "merge")
        commit = run.github.merge(run.github.pr)
        report = run.drive()
        self.assertEqual(report["status"], "NEEDS_DECISION", report)
        self.assertIn("already merged as " + commit, report["reason"])

    def test_a_merge_settles_the_unfinished_refresh_of_its_base(self):
        run = self.delivery("approval")
        run.drive(until=lambda step: step["phase"] == "merge")
        base = run.remote.resolve("main")
        run.commit({"app.py": "def value():\n    return 3\n"})
        self.assertEqual((run.drive()["status"], run.state["pending"]["kind"]), ("BLOCKED_POLICY", "refresh-base"))
        run.remote.text("update-ref", "refs/heads/main", base)  # Somebody takes the conflicting commit back.
        run.github.merge(run.github.pr)
        self.assertEqual(run.act("reconcile"), "RUNNING")
        self.assertEqual(run.drive()["status"], "NEEDS_DECISION")
        self.assertEqual(run.act("approve", binding=run.decision["binding"]), "RUNNING")
        self.assert_delivered(run)

    def test_someone_changes_an_earlier_delivery_while_merging(self):
        run = self.delivery("two")
        run.drive(until=lambda step: step["completed"] and step["phase"] == "merge")
        base, head = run.remote.resolve("main"), run.github.pr["head"]["sha"]
        test = run.state["archive"][0]["frozen_tests"]["edits"][0]
        commit = run.commit({test["path"]: test["content"] + "# Another comment\n"}, onto=run.github.pr["head"]["ref"])
        merge = run.remote._commit_tree(run.remote.text("rev-parse", commit + "^{tree}"), [base, head], "merge-by-hand")
        run.remote.text("update-ref", "refs/heads/main", merge)
        run.github.pr.update(state="closed", merged_at="2026-01-01T00:00:00Z", merge_commit_sha=merge)
        report = run.drive()
        self.assertEqual((report["status"], report["diagnostic"]["code"]), ("BLOCKED_POLICY", "RETAINED_EVIDENCE_CHANGED"))
        self.assertIn("frozen assertion changed at " + test["path"], report["reason"])
        self.assertEqual(run.act("cancel"), "RUNNING")
        self.assert_cancelled(run, completed=1, merges=1, pulls=2)
        self.assertIn(f"{merge} is not verified: Retained evidence for TASK-1 is invalid", run.state["reason"])

    def test_a_draft_waits_until_it_is_ready(self):
        run = self.waiting_for_checks()
        run.github.pr["draft"] = True
        report = run.drive(limit=6)
        self.assertEqual(report["status"], "WAITING_EXTERNAL")
        self.assertIn("state as draft", report["reason"])
        run.github.pr["draft"] = False
        self.assert_delivered(run)


class OwnerTests(DeliveryTestCase):
    def test_cancel_is_saved_during_an_outage_and_finished_later(self):
        run = self.waiting_for_checks()
        run.github.pr["state"] = "closed"
        self.assertEqual(run.drive()["status"], "BLOCKED_POLICY")
        self.assertTrue(run.controller().summary()["recovery"]["replan"])
        run.down = True
        self.assertIn("refused", run.act("cancel"))
        self.assertEqual(run.state["status"], "WAITING_EXTERNAL")
        step = explanation_document(Store(run.run))["actions"][-1]
        self.assertEqual((step["id"], step["condition"]), ("tick", "Restore the unavailable dependency first."))
        self.assertFalse(run.controller().summary()["recovery"]["replan"])
        self.assertEqual([row["action"] for row in run.state["human_actions"]], ["cancel"])
        run.drive(limit=3)
        run.down = False
        self.assert_cancelled(run)

    def test_a_paused_run_finishes_a_saved_command(self):
        for command, advice in (("cancel", "reconcile"), ("replan", "continue")):
            with self.subTest(command=command):
                run = self.waiting_for_checks()
                run.act("pause")
                run.down = True
                self.assertIn("refused", run.act(command))
                run.down = False
                self.assertEqual(run.advice, advice)
                if command == "cancel":
                    self.assert_cancelled(run)
                else:
                    self.assertEqual(run.act("continue"), "WAITING_EXTERNAL")
                    self.assert_delivered(run, calls=CLEAN_PASS - 1, pulls=2)

    def test_cancel_respects_the_time_that_github_names(self):
        run = self.waiting_for_checks()

        def limit():
            raise HTTPError("pulls", 429, "limited", {"Retry-After": "300"}, BytesIO(b"{}"))

        run.disturb("GET pulls", limit)
        self.assertIn("refused", run.act("cancel"))
        asked, due = len(run.contacts), run.now + 300
        step = explanation_document(Store(run.run))["next_action"]  # Another command would ask before that time.
        self.assertEqual((step["id"], "asked for this pause" in step["condition"]), ("tick", True))
        self.assertEqual(run.tick()["technical_recovery"]["next_attempt"], due)
        self.assertEqual(len(run.contacts), asked)
        self.assert_cancelled(run)
        self.assertEqual(run.now, due)

    def test_repeating_cancel_ends_the_run_and_names_what_is_left(self):
        for stage, left in (("ci", "Pull request 1 may still be open or already merged"),
                            ("publish", "may have an open pull request")):
            with self.subTest(stage=stage):
                run = self.waiting_for_checks() if stage == "ci" else self.delivery()
                if stage == "publish":
                    run.drive_into("POST pulls", "drop-after")
                run.down = True
                self.assertIn("refused", run.act("cancel"))
                self.assertEqual(run.act("cancel"), "CANCELLED")
                self.assertIn(left, run.state["reason"])
                self.assert_cancelled(run, open_pulls=1)

    def test_a_recorded_closing_still_counts_when_the_run_is_left_without_an_answer(self):
        run = self.waiting_for_checks()
        run.last_write = (run.writes + 3, "after")  # The receipt of the closing is written, the state is not.
        self.assertEqual((run.act("cancel"), run.github.closes), ("died", 1))
        run.last_write, run.down = None, True
        self.assertEqual(run.act("cancel"), "CANCELLED")
        self.assertIsNone(run.state.get("reason"))

    def test_cancel_is_possible_after_exhausted_retries(self):
        run = self.waiting_for_checks()
        run.down = True
        self.assertEqual(run.drive()["diagnostic"]["code"], "TECHNICAL_RETRY_EXHAUSTED")
        self.assertIn("continue the exact episode", run.act("replan"))
        run.down = False
        self.assertEqual(run.act("cancel"), "CANCELLED")
        self.assert_cancelled(run)

    def test_cancel_names_a_pull_request_that_github_does_not_list_yet(self):
        run = self.delivery()
        run.drive_into("POST pulls", "drop-after")
        run.github.unlisted = 1
        self.assertEqual(run.act("cancel"), "CANCELLED")
        self.assertIn("No pull request was found for branch " + run.github.pr["head"]["ref"], run.state["reason"])
        self.assert_cancelled(run, open_pulls=1)

    def test_repeating_cancel_also_ends_a_run_whose_merge_appears_in_between(self):
        run = self.delivery()
        run.drive_into("PUT", "drop-after")
        run.down = True
        self.assertIn("refused", run.act("cancel"))
        run.down = False
        self.assertEqual(run.act("cancel"), "CANCELLED")
        self.assertIn(f"Merge {run.github.pr['merge_commit_sha']} was not verified", run.state["reason"])
        self.assert_cancelled(run, merges=1)

    def test_repeating_cancel_does_not_wait_for_the_git_remote(self):
        run = self.delivery()
        run.drive_into("PUT", "drop-after")
        run.disturb("git fetch", "drop-before")
        self.assertIn("refused", run.act("cancel"))
        run.contacts.clear()
        self.assertEqual(run.act("cancel"), "CANCELLED")
        self.assertEqual(run.contacts, [])
        self.assertIn(f"Merge {run.github.pr['merge_commit_sha']} was not verified", run.state["reason"])

    def test_repeating_cancel_does_not_call_a_closed_pull_request_open(self):
        run = self.waiting_for_checks()
        run.github.pr["state"] = "closed"
        run.disturb("git fetch", "drop-before").disturb("git fetch", "drop-before")
        self.assertIn("refused", run.act("cancel"))
        self.assertEqual(run.act("cancel"), "CANCELLED")
        self.assertIn("Pull request 1 is closed, but the base branch may contain its commit", run.state["reason"])

    def test_a_broken_local_process_does_not_hide_the_merge_from_an_owner_who_leaves(self):
        for position in (1, 2, 3):
            for ending in (KILLED, FATAL):
                with self.subTest(position=position, ending=ending):
                    run = self.delivery()
                    run.drive_into("PUT", "drop-after")
                    run.processes, run.broken = 0, (position, ending)
                    self.assertRegex(run.act("cancel"), "RUNNING|refused: sh exited (-9|128)")
                    self.assertIsNone(run.broken)
                    self.assert_cancelled(run, completed=1, merges=1)

    def test_repeating_cancel_does_not_call_a_reopened_pull_request_closed(self):
        run = self.waiting_for_checks()
        run.github.pr["state"] = "closed"
        self.assertIn("refused", run.disturb("git fetch", "drop-before").act("cancel"))
        run.github.pr["state"] = "open"
        self.assertEqual(run.disturb("PATCH", "refuse").act("cancel"), "CANCELLED")
        self.assertIn("Pull request 1 may still be open", run.state["reason"])

    def test_a_verified_merge_is_not_called_unverified(self):
        for commands, completed in ((1, 1), (2, 0)):
            with self.subTest(commands=commands):
                run = self.delivery()
                run.drive(until=lambda step: step["phase"] == "done")
                run.down = True  # Nothing is left to ask.
                answers = [run.act("cancel") for _ in range(commands)]
                self.assertEqual(answers, ["RUNNING", "CANCELLED"][:commands])
                self.assert_cancelled(run, completed=completed, merges=1)
                self.assertIn(("after merged-effect verification", f"Merge {run.github.pr['merge_commit_sha']} was verified")
                              [commands - 1], run.state["reason"])
                self.assertEqual(run.tick()["unsettled"], [])

    def test_a_refused_write_names_the_answer_of_github(self):
        for request, code, answer in (
                ("POST pulls", "PUBLICATION_NOT_CONFIRMED", "The pull request is not confirmed (GitHub HTTP 422;"),
                ("PUT", "MERGE_NOT_CONFIRMED", "The merge is not confirmed (GitHub HTTP 405;")):
            with self.subTest(request=request):
                run = self.delivery()
                report = run.drive_into(request, "refuse")
                self.assertEqual((report["status"], report["diagnostic"]["code"]), ("WAITING_EXTERNAL", code))
                self.assertIn(answer, report["reason"])
                self.assert_delivered(run)
        run = self.waiting_for_checks().disturb("PATCH", "refuse")
        self.assertRegex(run.act("cancel"), r"Pull request 1 is still open \(GitHub HTTP 422;")
        self.assertEqual(run.state["diagnostic"]["code"], "CLOSE_NOT_CONFIRMED")
        self.assert_cancelled(run)

    def test_an_answer_in_an_unexpected_shape_does_not_hold_the_owner(self):
        for answer in (b"[]", b"null", b'{"number": 1}', b'{"number": 2, "state": "closed"}', b'{"number": 1, "head": "x"}'):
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
        self.assertEqual(run.advice, "reconcile")
        self.assertEqual(run.act("reconcile"), "RUNNING")
        self.assertEqual(run.advice, "tick")
        self.assertEqual(run.tick()["phase"], "ci")

    def test_cancel_replaces_an_unfinished_new_attempt(self):
        run = self.waiting_for_checks()
        run.down = True
        self.assertIn("refused", run.act("replan"))
        self.assertIn("The replan is saved", " ".join(run.state["diagnostic"]["next_steps"]))
        self.assertIn("refused", run.act("cancel"))
        self.assertIn("being cancelled", run.act("replan"))
        self.assertNotIn("replan", run.decision["actions"])
        run.down = False
        self.assert_cancelled(run)

    def test_a_command_outlives_the_controller_that_carries_it_out(self):
        def die():
            raise Died

        run = self.waiting_for_checks()
        run.down = True
        self.assertIn("refused", run.act("replan"))
        run.down = False
        run.disturb("GET pulls", die)
        self.assertEqual(run.act("cancel"), "died")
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
                    if phase == "architect":
                        self.assertTrue(run.controller().summary()["recovery"]["replan"])
                    calls = len(run.calls)
                    self.assertEqual(run.act(command), {"cancel": "CANCELLED", "replan": "RUNNING"}[command])
                    if command == "cancel":
                        self.assert_cancelled(run, pulls=0)
                    else:
                        self.assert_delivered(run, calls=calls + CLEAN_PASS)
                    usage = usage_report(Store(run.run))  # the lost call stays counted
                    self.assertEqual((usage["reserved_calls"], usage["unknown_outcomes"]), (len(run.calls), 1))

    def test_an_unanswered_model_call_does_not_hold_an_open_pull_request(self):
        for command in ("cancel", "replan"):
            with self.subTest(command=command):
                run, lost = self.waiting_for_checks(), [Unavailable("the answer of the model got lost")]

                def lose(*_):
                    if lost:
                        raise lost.pop()

                run.provider = InProcessProvider(lose)
                run.move_base()  # The refreshed candidate needs new reviews.
                self.assertEqual(run.drive()["diagnostic"]["code"], "MODEL_OUTCOME_UNKNOWN")
                self.assertEqual(run.act(command), {"cancel": "CANCELLED", "replan": "RUNNING"}[command])
                if command == "cancel":
                    self.assert_cancelled(run)
                else:  # Next to the lost call these are all calls but the one for the accepted tests.
                    self.assert_delivered(run, calls=CLEAN_PASS, pulls=2)

    def test_a_finished_run_stays_finished(self):
        delivered, cancelled = self.delivery(), self.delivery()
        delivered.drive()
        cancelled.act("cancel")
        for run, status in ((delivered, "COMPLETED"), (cancelled, "CANCELLED")):
            for command in ("cancel", "replan"):
                with self.subTest(status=status, command=command):
                    # A step may finish an unanswered cancel before its owner repeats it.
                    repeated = (status, command) == ("CANCELLED", "cancel")
                    self.assertIn("CANCELLED" if repeated else "already ended", run.act(command))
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
        self.assertIn("GitHub HTTP 404", report["reason"])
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

    def test_a_silent_github_does_not_end_a_run_that_its_owner_leaves(self):
        run, _ = self.merged(None)
        run.down = True
        self.assertEqual(run.drive()["diagnostic"]["code"], "TECHNICAL_RETRY_EXHAUSTED")
        run.down = False
        run.github.checks = lambda revision: "success"
        self.assertEqual(run.act("continue"), "RUNNING")
        self.assert_cancelled(run, completed=1, merges=1)

    def test_a_failed_check_ends_a_run_whose_verification_broke_off(self):
        run, merge = self.merged(None)
        run.github.checks = lambda revision: "success"
        with patch.object(Verification, "observe", side_effect=OSError("No space left on device")):
            self.assertEqual(run.drive()["diagnostic"]["code"], "UNEXPECTED_ERROR")
        run.github.checks = lambda revision: "failure"
        self.assertEqual(run.act("reconcile"), "RUNNING")
        self.assert_cancelled(run, merges=1)
        self.assertIn(merge + " is not verified", run.state["reason"])

    def test_only_an_answer_ends_a_run_that_its_owner_leaves(self):
        for failure, code, command in (
                (Unavailable("nobody answers"), "TECHNICAL_RETRY_EXHAUSTED", "continue"),
                (Closed("podman exited 125", code="PROCESS_FAILED"), "TECHNICAL_RETRY_EXHAUSTED", "continue"),
                (OSError("No space left on device"), "UNEXPECTED_ERROR", "reconcile")):
            for repaired in (True, False):
                with self.subTest(failure=failure, repaired=repaired):
                    run, merge = self.merged(None)
                    run.github.checks = lambda revision: "success"
                    with patch.object(Verification, "observe", side_effect=failure):
                        report = run.drive()
                    self.assertEqual(report["diagnostic"]["code"], code)
                    self.assertIn(str(failure), report["reason"])
                    self.assertEqual(run.advice, command)
                    self.assertEqual(run.act(command if repaired else "cancel"), "RUNNING" if repaired else "CANCELLED")
                    self.assert_cancelled(run, completed=int(repaired), merges=1)
                    if not repaired:
                        self.assertIn(merge + " was not verified", run.state["reason"])


class GitHubTests(DeliveryTestCase):
    def test_the_pull_request_list_shows_a_new_pull_request_late(self):
        run = self.delivery().disturb("POST pulls", "drop-after")
        run.github.unlisted = 2
        self.assert_delivered(run)

    def test_a_new_attempt_waits_for_a_pull_request_that_is_not_listed_yet(self):
        run = self.delivery()
        run.drive_into("POST pulls", "drop-after")
        run.github.unlisted = 3
        self.assertIn("No pull request is visible", run.act("replan"))
        self.assertEqual(run.advice, "tick")
        self.assert_delivered(run, calls=CLEAN_PASS - 1, pulls=2)

    def test_a_new_attempt_starts_although_its_owner_keeps_asking(self):
        for command in ("reconcile", "replan"):
            with self.subTest(command):
                run = self.delivery()
                run.drive_into("POST pulls", "drop-before")  # There is no pull request.
                self.assertIn("No pull request is visible", run.act("replan"))
                for _ in range(9):
                    run.tick()
                    self.assertEqual(run.state["owner_intent"], "replan")
                    run.act(command)
                    run.now += 10
                run.tick()
                self.assertIsNone(run.state.get("owner_intent"))
                self.assert_delivered(run, calls=CLEAN_PASS - 1)

    def test_a_pull_request_that_appears_after_a_new_attempt_has_started_is_named(self):
        run = self.delivery()
        run.drive_into("POST pulls", "drop-after")
        run.github.unlisted = 4
        self.assertIn("No pull request is visible", run.act("replan"))
        report = run.drive()
        self.assertEqual((report["status"], run.outcome()["open"]), ("COMPLETED", 1), report)
        self.assertEqual(report["unsettled"], ["No pull request was found for branch " + run.github.pulls[1]["head"]["ref"]])

    def test_a_fork_of_the_same_owner_is_not_the_run(self):
        for state in ("open", "closed"):
            with self.subTest(state=state):
                run = self.delivery()
                branch, fork = f"agent/{run.state['run_id']}/TASK-1/1", {"full_name": "owner/product-fork"}
                run.github.forks = [{"number": 99, "state": state, "merged_at": None, "head": {
                    "ref": branch, "sha": "f" * 40, "repo": fork}, "base": {"ref": "main", "sha": "e" * 40, "repo": fork}}]
                self.assert_delivered(run)

    def test_a_skipped_filter_does_not_lead_to_the_pull_request_of_somebody_else(self):
        run = self.delivery()
        run.remote.text("update-ref", "refs/heads/feature", run.remote.resolve("main"))
        run.commit({"NOTES.md": "Another team\n"}, onto="feature")
        run.github._open({"head": "feature", "base": "main", "draft": False})
        run.github._list = lambda _: [run.github._summary(pull) for pull in run.github.pulls.values()]
        report = run.drive()
        self.assertEqual((report["status"], run.github.pulls[1]["state"]), ("COMPLETED", "open"), report)

    def test_an_answer_that_does_not_confirm_the_merge_is_looked_up(self):
        self.assert_delivered(self.delivery().disturb("PUT", lambda: BytesIO(b'{"merged": false}')))

    def test_a_pull_request_shows_its_merge_late(self):
        run = self.delivery().disturb("PUT", "drop-after")
        run.github.lag = 3
        self.assert_delivered(run)

    def test_a_pull_request_shows_a_push_late(self):
        run = self.waiting_for_checks()
        run.github.lag = 2
        run.move_base()
        self.assert_delivered(run, calls=MOVED_BASE)

    def test_an_older_commit_that_github_shows_right_after_a_push_is_no_verdict(self):
        run = self.refreshed()
        older = json.dumps(run.github._read(run.github.pr)).encode()
        run.drive(until=lambda step: step["phase"] == "ci")
        pushed, run.github.checks = run.now, lambda revision: None
        run.disturb("GET pulls/1", lambda: BytesIO(older) if run.now == pushed else None)
        self.assertEqual(run.drive(limit=3)["status"], "WAITING_EXTERNAL")
        run.github.checks = lambda revision: "success"
        self.assert_delivered(run, calls=MOVED_BASE)

    def test_the_trial_merge_of_an_older_base_is_not_evidence(self):
        run = self.waiting_for_checks("integration")
        older, compute = run.remote.resolve("main"), run.github._mergeability
        run.move_base()

        def late(pull):
            trial = run.remote._commit_tree(run.remote.text("rev-parse", older + "^{tree}"),
                                            [older, pull["head"]["sha"]], "older-trial")
            return {**compute(pull), "merge_commit_sha": trial}

        run.github._mergeability = late
        report = run.drive(until=lambda step: "integration merge for another base" in (step["reason"] or ""))
        self.assertEqual((report["status"], report["phase"]), ("WAITING_EXTERNAL", "ci"), report)
        run.github._mergeability = compute
        self.assert_delivered(run, calls=MOVED_BASE)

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
        self.assertFalse({"reason", "diagnostic"} & set(run.state))  # The question is answered.
        self.assert_delivered(run, calls=MOVED_BASE)


class FinalTipTests(DeliveryTestCase):
    """All items are merged and verified, and the base branch moves once more."""
    def merged(self):
        run = self.delivery()
        run.drive(until=lambda step: step["completed"] and step["phase"] == "reconcile")
        return run, run.remote.resolve("main")

    def reset(self, run, revision):
        """An administrator moves the branch to another commit."""
        run.remote.text("update-ref", "refs/heads/main", revision)

    def assert_unconfirmed(self, run, *names):
        report = run.drive(limit=3)
        self.assertEqual((report["status"], report["diagnostic"]["code"]), ("WAITING_EXTERNAL", "GOAL_NOT_CONFIRMED"), report)
        for name in names:
            self.assertIn(name, report["reason"])
        step = explanation_document(Store(run.run))["next_action"]
        self.assertIn("does not repeat a failed verification", step["condition"])

    def reverify(self, run):
        decision = run.decision
        self.assertEqual(run.act("reverify", binding=decision["reverification_binding"],
                                 decision_hash=decision["decision_hash"]), "RUNNING")
        self.assertNotIn("reverify", run.decision["actions"])  # Each request stands for one observation.

    def test_the_owner_has_the_final_tip_observed_again(self):
        outage = self.directory / "outage"
        run = Delivery.start(self.directory / "run", files={"tests/test_old.py": (
            "import os, unittest\nclass Old(unittest.TestCase):\n"
            f"    def test_old(self): self.assertFalse(os.path.exists({str(outage)!r}))\n")})
        run.drive(until=lambda step: step["completed"] and step["phase"] == "reconcile")
        outage.touch()
        tip = run.move_base()
        self.assert_unconfirmed(run, tip, "Old:test_old")
        shown = run.decision
        observation = shown["verification_recovery"]["receipt"]
        self.assertIn("Old:test_old", (run.run / "receipts" / (observation + ".json")).read_text())
        outage.unlink()
        self.assert_unconfirmed(run)  # The same tip is observed once,
        self.assertEqual(run.decision, shown)  # and waiting does not change what the owner sees.
        run.disturb("git fetch", "drop-before").tick()
        self.reverify(run)
        self.assert_delivered(run, calls=CLEAN_PASS)

    def test_a_repeated_observation_is_never_answered_by_an_older_receipt(self):
        run, _ = self.merged()
        broken = {"app.py": "def value():\n    return 1\n"}
        tip = run.commit(broken)
        with patch.object(Verification, "observe", side_effect=Verification.observe, autospec=True) as observation:
            self.assert_unconfirmed(run, tip)
            self.reverify(run)
            self.assert_unconfirmed(run, tip)
            self.assert_unconfirmed(run, run.move_base())
            self.reset(run, tip)
            self.assert_unconfirmed(run, tip)
            before = observation.call_count
            self.reverify(run)
            self.assert_unconfirmed(run, tip)
            self.assertEqual(observation.call_count, before + 1)

    def test_each_tip_can_be_observed_again_three_times(self):
        run, _ = self.merged()
        run.commit({"app.py": "def value():\n    return 1\n"})
        self.assert_unconfirmed(run)
        left = Delivery.copy(run.directory, self.directory / "left")
        self.assertEqual(left.act("cancel"), "CANCELLED")
        self.assert_cancelled(left, completed=1, pulls=0)  # The copy starts with an empty GitHub.
        self.assertNotIn("reverify", left.decision["actions"])
        for _ in range(3):
            binding = run.decision["reverification_binding"]
            self.assertNotEqual(binding, recovery_binding({**run.state, "policy_hash": "0" * 64}))
            self.reverify(run)
            run.disturb("GET commits", "drop-before")  # An outage forgets neither the record nor the count.
            self.assertEqual(run.tick()["status"], "WAITING_EXTERNAL")
            self.assertIsNotNone(run.state["completion_recovery"])
            self.assert_unconfirmed(run)
        self.assertNotIn("reverify", run.decision["actions"])
        run.move_base()
        self.assert_unconfirmed(run)
        self.assertIn("refused", run.act("reverify", binding=binding))  # It belongs to the earlier tip.
        self.reverify(run)

    def test_a_branch_without_the_verified_merge_completes_nothing(self):
        run, merge = self.merged()
        before = run.remote.parents(merge)[0]
        same_files = run.remote._commit_tree(run.remote.text("rev-parse", merge + "^{tree}"), [before], "rewritten")
        for revision in (before, same_files):
            self.reset(run, revision)
            self.assert_unconfirmed(run, "no longer contains the verified merge " + merge)
            self.assertNotIn("reverify", run.decision["actions"])  # Nothing was observed.
        self.reset(run, merge)
        self.assert_delivered(run)

    def test_an_interrupted_observation_does_not_hold_the_next_tip(self):
        for following in ("a newer commit", "the last merge"):
            with self.subTest(following):
                run, merge = self.merged()
                run.move_base()
                run.last_write = (run.writes + 1, "after")  # The observation is reserved, and the controller dies.
                self.assertIsNone(run.tick())
                self.assertEqual(run.state["pending"]["kind"], "verify")
                if following == "the last merge":
                    self.reset(run, merge)
                else:
                    run.move_base()
                self.assert_delivered(run)

    def test_a_broken_tool_on_this_machine_is_not_a_verdict_about_the_tip(self):
        for moved, broken in ((True, (Verification, "command")), (True, (GitRepository, "tree")),
                              (False, (GitRepository, "tree"))):
            with self.subTest(moved=moved, broken=broken[1]):
                run, _ = self.merged()
                if moved:
                    run.move_base()
                with patch.object(*broken, side_effect=Closed("the tool exited 125", code="PROCESS_FAILED")):
                    report = run.drive(limit=3)
                    self.assertEqual((report["status"], report["diagnostic"]["code"]), ("WAITING_EXTERNAL", "PROCESS_FAILED"))
                    self.assertEqual(run.drive()["diagnostic"]["code"], "TECHNICAL_RETRY_EXHAUSTED")
                self.assertEqual(run.act("continue"), "RUNNING")
                self.assert_delivered(run)


if __name__ == "__main__":
    unittest.main()
