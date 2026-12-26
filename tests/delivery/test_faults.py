"""Every contact with the outside fails once, in every way. Then late merges and mixtures.

A single fault must cost neither an owner action nor the attempt. Whatever happens, the
run ends completed or cancelled, after at most one merge. If a pull request stays open,
the status names it.
"""
from concurrent.futures import ProcessPoolExecutor
from contextlib import suppress
from multiprocessing import get_context
from pathlib import Path
import random
import tempfile
import unittest

from harness import FAULTS, Delivery, DeliveryTestCase, Refused, prepared

STAGES = {
    "publication lost": ("POST pulls", "drop-before"),
    "publication unanswered": ("POST pulls", "drop-after"),
    "checks running": ("GET commits", "drop-before"),
    "merge lost": ("PUT", "drop-before"),
    "merge unanswered": ("PUT", "drop-after")}


def single(run, position, fault):
    """One fault at one contact of an otherwise ordinary delivery."""
    run.disturb(position, fault)


def late(run, delay, followed):
    """The merge is answered with an error and takes place this many contacts later."""
    def request():
        pull = run.github.pr
        merge = (f"/repos/owner/product/pulls/{pull['number']}/merge", "PUT",
                 {"sha": pull["head"]["sha"], "merge_method": "merge"})

        def land():
            with suppress(Refused):
                run.github(*merge)
                if followed:
                    run.move_base()

        run.disturb(len(run.contacts) + delay, land)
        return "drop-before"

    run.disturb("PUT", request)


def mixture(run, seed):
    """Every seventh contact fails. Every third owner cancels on the way."""
    chance = random.Random(seed)

    def anything():
        run.disturb("", anything)
        return chance.choice(list(FAULTS)) if chance.random() < 0.15 else None

    run.disturb("", anything)
    if chance.random() < 0.3:
        run.drive(limit=chance.randint(1, 8))
        run.act("cancel")


def command(run, stage, name, position, fault):
    """One fault while an owner command settles what the run has published."""
    run.drive_into(*STAGES[stage])
    if position:
        run.disturb(len(run.contacts) + position, fault)
    run.act(name)


def disturbed(job):
    """Runs in a process of its own, so it takes and returns plain data."""
    scenario, directory, options, *arguments = job
    with tempfile.TemporaryDirectory() as temporary:
        run = Delivery.copy(directory, Path(temporary) / "run", **options)
        scenario(run, *arguments)
        contacts = len(run.contacts)
        used = run.settle()
        state = run.state
        return {**run.outcome(), "used": used, "calls": len(run.calls), "contacts": (contacts, run.contacts),
                "reached": all(where == "" for where, _ in run.plan), "reason": state.get("reason"),
                "current": state.get("criteria_head") == run.remote.resolve("main")}


class FaultTests(DeliveryTestCase):
    @classmethod
    def setUpClass(cls):
        cls.pool = ProcessPoolExecutor(mp_context=get_context("spawn"))
        cls.addClassCleanup(cls.pool.shutdown)

    def rows(self, scenario, cases, **options):
        jobs = [(scenario, prepared(), options, *case) for case in cases]
        return zip(cases, self.pool.map(disturbed, jobs))

    def assert_settled(self, row, **expected):
        """Nothing is left behind, and the row shows these further facts."""
        self.assertIn(row["status"], {"COMPLETED", "CANCELLED"}, row)
        self.assertIsNone(row["pending"], row)
        self.assertLessEqual(row["merges"], 1, row)
        if row["open"]:
            self.assertRegex(row["reason"], "may still be open|may have an open pull request|No pull request was found", row)
        if row["status"] == "COMPLETED":
            self.assertEqual((row["merges"], row["current"]), (1, True), row)
        self.assertEqual({key: row[key] for key in expected}, expected, row)

    def test_no_single_fault_costs_an_owner_action_or_the_attempt(self):
        undisturbed = self.delivery()
        undisturbed.drive()
        cases = [(position, fault) for position, label in enumerate(undisturbed.contacts, 1) for fault in FAULTS
                 if fault != "refuse" or not label.startswith("git ")]
        for gateway in (False, True):
            for case, row in self.rows(single, cases, gateway=gateway):
                with self.subTest(gateway=gateway, case=case, contact=undisturbed.contacts[case[0] - 1]):
                    self.assert_settled(row, reached=True, status="COMPLETED", used=[], pulls=1, open=0)

    def test_a_merge_that_takes_place_later_than_its_answer_is_found_once(self):
        cases = [(delay, followed) for delay in range(1, 13) for followed in (False, True)]
        for case, row in self.rows(late, cases, gateway=True):
            with self.subTest(case=case):
                self.assert_settled(row, status="COMPLETED", used=[], pulls=1, open=0)

    def test_mixtures_of_faults_leave_nothing_behind(self):
        completed = 0
        for case, row in self.rows(mixture, [(seed,) for seed in range(60)]):
            with self.subTest(seed=case):
                self.assert_settled(row)
                completed += row["status"] == "COMPLETED"
        self.assertGreater(completed, 30)

    def test_one_fault_does_not_lose_an_owner_command(self):
        cases = []
        for (stage, name, *_), row in self.rows(command, [
                (stage, name, None, None) for stage in STAGES for name in ("cancel", "replan")], gateway=True):
            before, _ = row["contacts"]
            cases += [(stage, name, position, fault) for position in range(1, before + 1) for fault in FAULTS]
        for (stage, name, position, fault), row in self.rows(command, cases, gateway=True):
            with self.subTest(stage=stage, command=name, position=position, fault=fault):
                self.assert_settled(row, used=[], open=0, status="CANCELLED" if name == "cancel" else "COMPLETED")
                if name == "cancel":
                    self.assertEqual(row["completed"], row["merges"], row)  # a merge that took place is verified


if __name__ == "__main__":
    unittest.main()
