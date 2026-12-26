"""Ordinary situations in a shared repository, in the order in which a delivery meets them.

People merge other work, connections drop, checks take long and owners change their mind.
None of it may cost the attempt, lock the run, open a second pull request or merge twice.
"""
from io import BytesIO
import os
import shutil
import unittest
from unittest.mock import patch

from harness import Controller, Delivery, DeliveryTestCase, InProcessProvider, Store, explanation_document, goal, policy

CLEAN_PASS = 10  # model calls of one item without a disturbance
MOVED_BASE = 4  # the reviews of a candidate that was refreshed on another base


class PlanAndCodeTests(DeliveryTestCase):
    def test_01_search_finds_names_with_diacritics_and_files_in_latin_1(self):
        def search(payload, proposal, _):
            if payload["phase"] == "architect" and "search_results" not in payload["task"]:
                proposal.update(verdict="need_context", requested_searches=["value()"])

        run = Delivery.start(self.directory / "run", provider=InProcessProvider(search), files={
            "docs/příklad.md": "value() popis\n", "legacy.txt": "value() caf\xe9\n".encode("latin-1")})
        self.assert_delivered(run, calls=CLEAN_PASS + 1)
        found = next(call["task"]["search_results"] for call in run.provider.calls if call["task"].get("search_results"))
        self.assertLessEqual({"docs/příklad.md", "legacy.txt"}, {row["path"] for row in found["value()"]["matches"]})

    def test_02_the_model_deletes_and_moves_files(self):
        spec = goal()
        spec["items"][0]["context"] = ["app.py", "obsolete.py", "old/name.py", "new_name.py"]

        def reorganize(payload, proposal, _):
            if payload["phase"] == "developer":
                obsolete, moved = (payload["sources"][path] for path in ("obsolete.py", "old/name.py"))
                proposal["edits"] += [
                    {"path": "obsolete.py", "expected_sha256": obsolete["sha256"], "delete": True, "content": ""},
                    {"path": "old/name.py", "expected_sha256": moved["sha256"], "delete": True, "content": ""},
                    {"path": "new_name.py", "expected_sha256": "", "delete": False, "content": moved["content"]}]

        run = Delivery.start(self.directory / "run", provider=InProcessProvider(reorganize), spec=spec,
                             files={"obsolete.py": "LEGACY = 1\n", "old/name.py": "NAME = 'moved'\n"})
        self.assert_delivered(run, calls=CLEAN_PASS)
        files = set(run.remote.tree(run.remote.resolve("main")))
        self.assertIn("new_name.py", files)
        self.assertFalse({"obsolete.py", "old/name.py"} & files)


class PublicationTests(DeliveryTestCase):
    def test_03_the_base_moves_during_publication(self):
        run = self.delivery().disturb("GET pulls", "base")
        self.assert_delivered(run, calls=MOVED_BASE)

    def test_04_the_answer_to_opening_the_pull_request_is_lost_and_the_base_moves(self):
        run = self.delivery(gateway=True).disturb("POST pulls", "base+drop-after")
        self.assert_delivered(run, calls=MOVED_BASE)

    def conflicting(self, goal_kind="one"):
        run = self.waiting_for_checks(goal_kind)
        run.commit({"app.py": "def value():\n    return 1  # reviewed\n"})
        report = run.drive()
        self.assertEqual(report["status"], "BLOCKED_POLICY", report)
        self.assertIn("conflict", report["reason"])
        self.assertLessEqual({"cancel", "replan"}, set(run.decision["actions"]))
        self.assertEqual(run.advice, "replan")
        return run

    def test_05a_a_conflicting_base_change_can_be_left_by_cancelling(self):
        run = self.conflicting()
        self.assertEqual(run.act("cancel"), "CANCELLED")
        self.assert_cancelled(run)

    def test_05b_a_conflicting_base_change_can_be_answered_by_a_new_attempt(self):
        run = self.conflicting()
        self.assertEqual(run.act("replan"), "RUNNING")
        # The new attempt keeps the accepted tests, so nobody writes them again.
        self.assert_delivered(run, calls=CLEAN_PASS - 1, pulls=2)

    def test_05c_a_conflicting_base_change_is_taken_back(self):
        run = self.conflicting()
        run.commit({"app.py": "def value():\n    return 1\n"})
        self.assertEqual(run.act("reconcile"), "RUNNING")
        self.assert_delivered(run, calls=MOVED_BASE)

    def test_05d_the_base_branch_is_set_back_to_the_verified_commit(self):
        run = self.conflicting("approval")
        run.remote.text("update-ref", "refs/heads/main", run.state["task"]["base"])
        self.assertEqual(run.act("reconcile"), "RUNNING")
        self.assertEqual(run.drive()["status"], "NEEDS_DECISION")
        self.assertEqual(run.act("approve", binding=run.decision["binding"]), "RUNNING")
        self.assert_delivered(run)

    def test_06_the_policy_spells_the_repository_in_another_letter_case(self):
        run = Delivery.start(self.directory / "run", spelling="OWNER/product")
        self.assert_delivered(run, calls=CLEAN_PASS)

    def test_07_the_owner_cancels_while_the_publication_is_unanswered(self):
        run = self.delivery(gateway=True)
        self.assertEqual(run.drive_into("POST pulls", "drop-after")["status"], "WAITING_EXTERNAL")
        self.assertEqual(run.state["pending"]["kind"], "publish")
        self.assertEqual(run.act("cancel"), "CANCELLED")
        self.assert_cancelled(run)


class ChecksTests(DeliveryTestCase):
    def test_08_someone_merges_other_work_while_the_checks_run(self):
        run = self.waiting_for_checks()
        run.move_base()
        self.assert_delivered(run, calls=MOVED_BASE)

    def test_08b_the_base_moves_again_before_the_refreshed_candidate_is_published(self):
        run = self.refreshed()
        run.move_base()
        self.assert_delivered(run, calls=2 * MOVED_BASE)

    def test_08c_a_base_branch_that_moves_after_every_refresh_stops_the_attempt(self):
        run = self.waiting_for_checks()
        for _ in range(run.state["policy"]["limits"]["repairs"]):
            run.move_base()
            self.assertEqual(run.drive(until=lambda step: step["phase"] == "ci")["phase"], "ci")
        run.move_base()
        report = run.drive()
        self.assertEqual((report["status"], report["reason"]), ("BLOCKED_POLICY", "Base refresh budget exhausted"))
        self.assertEqual(run.act("cancel"), "CANCELLED")
        self.assert_cancelled(run)

    def assert_waits_once(self, contact, fault):
        run = self.waiting_for_checks().disturb(contact, fault)
        self.assertEqual(run.drive(limit=1)["status"], "WAITING_EXTERNAL")
        self.assertFalse(run.plan)
        self.assert_delivered(run)

    def test_09_github_drops_the_connection(self):
        self.assert_waits_once("GET commits", "drop-before")

    def test_10_github_answers_without_readable_json(self):
        self.assert_waits_once("GET commits", lambda: BytesIO(b"<html>Bad gateway</html>"))

    def test_11_one_git_fetch_fails(self):
        self.assert_waits_once("git fetch", "drop-before")


class MergeTests(DeliveryTestCase):
    def test_12_the_merge_request_fails_and_the_base_moves(self):
        run = self.delivery(gateway=True).disturb("PUT", "base+drop-before")
        self.assert_delivered(run, calls=MOVED_BASE)

    def test_13_the_answer_to_the_merge_is_lost_and_another_commit_follows(self):
        run = self.delivery(gateway=True).disturb("PUT", "base+drop-after")
        self.assert_delivered(run)

    def unanswered(self, fault):
        run = self.delivery(gateway=True)
        self.assertEqual(run.drive_into("PUT", fault)["status"], "WAITING_EXTERNAL")
        self.assertEqual(run.state["pending"]["kind"], "merge")
        return run

    def test_14a_the_owner_cancels_an_unanswered_merge_that_took_place(self):
        run = self.unanswered("drop-after")
        self.assertEqual(run.act("cancel"), "RUNNING")
        report = explanation_document(Store(run.run))
        self.assertIn(run.github.pr["merge_commit_sha"], report["summary"])
        self.assertIn("The run ends after its verification", report["summary"])
        self.assertIn("The run ends as soon as", " ".join(report["guidance"]))
        self.assert_cancelled(run, completed=1, merges=1)
        self.assertTrue(run.state["archive"][0]["postmerge_evidence"]["passed"])

    def test_14b_the_owner_cancels_an_unanswered_merge_that_never_arrived(self):
        run = self.unanswered("drop-before")
        self.assertEqual(run.act("cancel"), "CANCELLED")
        self.assert_cancelled(run)


class CompletionTests(DeliveryTestCase):
    def test_15_the_test_of_an_earlier_item_is_skipped_after_the_merge(self):
        outage = self.directory / "outage"
        run = Delivery.start(self.directory / "run", two=True, files={"tests/test_old.py": (
            "import os, unittest\nclass Old(unittest.TestCase):\n"
            f"    @unittest.skipIf(os.path.exists({str(outage)!r}), 'environment')\n"
            "    def test_old(self): self.assertTrue(True)\n")})
        run.drive(until=lambda step: (step["item"], step["phase"]) == ("TASK-2", "postmerge"))
        outage.touch()
        report = run.drive()
        self.assertEqual((report["status"], report["completed"]), ("FAILED", ["TASK-1"]), report)
        outage.unlink()
        self.assertEqual(run.act("reverify", binding=run.decision["reverification_binding"]), "RUNNING")
        self.assert_delivered(run, calls=2 * CLEAN_PASS, pulls=2, items=2)

    def merged(self):
        run = self.delivery()
        report = run.drive(until=lambda step: step["completed"] and step["phase"] == "reconcile")
        self.assertEqual(report["status"], "RUNNING", report)
        return run

    def test_16a_someone_commits_after_the_last_merge(self):
        run = self.merged()
        run.move_base()
        self.assert_delivered(run)

    def test_16b_someone_reverts_the_delivered_change_before_completion(self):
        run = self.merged()
        delivered = run.remote.read(run.remote.resolve("main"), "app.py").decode()
        run.commit({"app.py": "def value():\n    return 1\n"})
        report = run.drive(limit=4)
        self.assertEqual(report["status"], "WAITING_EXTERNAL", report)
        self.assertNotIn("goal_evidence", run.state)
        run.commit({"app.py": delivered + "# Restored\n"})
        self.assert_delivered(run)

    def test_16c_someone_reverts_the_change_while_the_commit_before_is_verified(self):
        run = self.merged()
        run.move_base()
        run.disturb("GET commits", lambda: run.commit({"app.py": "def value():\n    return 1\n"}) and None)
        report = run.drive(limit=4)
        self.assertEqual(report["status"], "WAITING_EXTERNAL", report)
        self.assertNotIn("goal_evidence", run.state)

    def test_16d_the_trusted_checks_of_the_following_commit_count_as_well(self):
        run = self.merged()
        run.move_base()
        for conclusion, code in ((None, "EXTERNAL_PENDING"), ("failure", "GOAL_NOT_CONFIRMED"),
                                 ("cancelled", "GOAL_NOT_CONFIRMED"), ({"unexpected": "shape"}, "GOAL_NOT_CONFIRMED")):
            with self.subTest(conclusion=conclusion):
                run.github.checks = lambda revision: conclusion
                report = run.drive(limit=2)
                self.assertEqual((report["status"], report["diagnostic"]["code"]), ("WAITING_EXTERNAL", code), report)
        run.github.checks = lambda revision: "success"
        self.assert_delivered(run)

    def assert_own_copy(self, *, restart):
        """The owner's repository stays as it was. The merge belongs to the copy of the run."""
        run = Delivery.start(self.directory / "run", local=True)
        product = run.directory / "product"

        def owned():
            return {path: path.read_bytes() for path in (product / ".git").rglob("*")
                    if path.is_file() and path.name != "index"}

        before = owned()
        with patch.dict(os.environ, {"GIT_DIR": str(product / ".git"), "GIT_WORK_TREE": str(product),
                                     "GIT_INDEX_FILE": str(product / ".git/index"), "GIT_PREFIX": ""}):
            if restart:
                shutil.rmtree(run.run)
                Controller.start(run.run, policy(product), goal(), trusted_local=True)
            report = run.drive()
        self.assertEqual(report["status"], "COMPLETED", report)
        self.assertEqual(run.controller().repo.resolve("main"), run.state["criteria_head"])
        self.assertEqual(before.keys(), owned().keys())
        self.assertEqual(before, owned())

    def test_17a_a_git_hook_continues_the_run_and_passes_its_own_repository(self):
        self.assert_own_copy(restart=False)

    def test_17b_a_git_hook_starts_the_run_and_passes_its_own_repository(self):
        self.assert_own_copy(restart=True)


if __name__ == "__main__":
    unittest.main()
