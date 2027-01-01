"""Measure repeated test-only reviews against the normal focused input and replay them."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from control_plane_core import fingerprint

from agent_runtime.change_review import _change_evidence
from agent_runtime.git import GitRepository
from agent_runtime.io import Closed, canonical, digest
from agent_runtime.project_compaction import compact, restore
from agent_runtime.project_context import protect_delivery
from agent_runtime.project_coordination import _checkpoint
from agent_runtime.project_focus import _windows, focus_sources
from agent_runtime.project_restore import line_hunks
from agent_runtime.reasoning import provider_request
from agent_runtime.store import Store
from runtime_support import build_product
import test_project_evidence_views as fixtures


def edit(path, body, original=b""):
    return dict(path=path, content=body, delete=False, expected_sha256=digest(original) if original else "")


def module():
    return (
        "import argparse\n\n"
        "def options():\n"
        "    cli = argparse.ArgumentParser()\n"
        "    commands = cli.add_subparsers()\n"
        "    other = commands.add_parser('other')\n" +
        "".join(f"    other.add_argument('--unused-{index}', type=int, help='independent option')\n"
                for index in range(75)) +
        "    active = commands.add_parser('active')\n"
        "    active.add_argument('--keep', type=validate)\n"
        "    active.add_argument('--limit', type=int)\n"
        "    return cli\n\n"
        "def validate(value):\n"
        "    if not value.isprintable():\n"
        "        raise ValueError('malformed value')\n"
        "    return value\n\n"
        "def dispatch(op, value):\n"
        "    check_environment()\n"
        "    if op == 'other':\n" +
        "".join(f"        value = normalize(value, {index})\n" for index in range(100)) +
        "        return value\n"
        "    if op in ('active', 'alias'):\n"
        "        return value\n"
        "    return fallback(value)\n\n"
        "def check_environment():\n    pass\n\n"
        "def fallback(value):\n    return value or 0\n\n"
        "def normalize(value, offset):\n" + "    # unrelated helper\n" * 100 +
        "    return value + offset\n")


class IncrementalReview(TestCase):
    # The primary regression exercises 'other'. Only an unrelated sibling
    # qualifies for omission after additional test modules are appended.
    sibling = "sibling"

    def setUp(self):
        fixture = self.fixture = fixtures.EvidenceViews()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.engine, self.task, self.policy = fixture.engine, fixture.task, fixture.policy
        self.policy["project_workflow"].update(autonomous_repair="v1", coordinated_review="v1")
        self.state = self.engine.state
        self.state.update(policy_hash=fingerprint(self.policy), runtime_hash="current", run_id="run", effect_epoch=1)
        self.engine.goal = self.state["goal"]
        home = fixture.trial.trial.home
        product = home / "checkout"
        build_product(product)
        repo = self.engine.repo = GitRepository(product, "main")
        original = repo.resolve("HEAD")
        before = module().replace("'other'", repr(self.sibling))
        after = before.replace("type=int)\n", "type=validate)\n").replace(
            "        return value\n    return fallback", "        return validate(value)\n    return fallback")
        base = repo.commit(original, [edit("app.py", before, repo.read(original, "app.py"))],
                           "base", allowed=["app.py"], protected=[])
        head = repo.commit(base, [edit("app.py", after, before.encode()), *fixture.frozen["edits"]],
                           "first", allowed=["app.py", fixture.primary], protected=[])
        self.task.update(head=head, base=base, phase="reviewer", id="TASK-1", attempt=1, turn=1)
        ledger = self.engine.store.token_budget
        self.engine.store = Store(home, self.state)
        self.engine.store.token_budget = ledger
        self.refresh()

    def refresh(self):
        self.review = _change_evidence(self.engine.repo, self.task)
        self.original = self.engine.repo.context(self.task["head"], self.review["changed"], 100000)
        self.fixture.trial.original = self.original
        self.task["independent_baseline"].update(base=self.task["base"])
        self.task["candidate_evidence"].update(base=self.task["base"], head=self.task["head"])
        self.task["acceptance"].update(
            baseline_receipt_hash=fingerprint(self.task["independent_baseline"]),
            candidate_receipt_hash=fingerprint(self.task["candidate_evidence"]))

    def view(self, role="reviewer"):
        payload = self.fixture.trial.view(role, focus=False)
        payload["retrieval"]["change_review"] = deepcopy(self.review)
        payload["task"] = {k: self.task[k] for k in ("head", "base", "attempt", "spec_hash", "acceptance")}
        payload["task"]["proposed_tests"] = dict(proposal_hash=fingerprint(self.fixture.frozen))
        focus_sources(self.engine, payload)
        return payload

    def append(self, previous, digit):
        store = self.engine.store
        store.effect("model", previous, lambda _: dict(usage={}, result={"summary": "private verdict"}))
        self.task["review_checkpoint"] = _checkpoint(self.engine)
        self.fixture.observe(previous)
        self.fixture.append(digit)
        extra = self.fixture.frozen["edits"][-1]
        extra.update(delete=False, expected_sha256="")
        self.fixture.frozen["hash"] = fingerprint(self.fixture.frozen["edits"])
        self.task["head"] = self.engine.repo.commit(
            self.task["production_head"], [extra], digit, allowed=self.policy["test_paths"], protected=[],
            additions_only=True)
        self.task["turn"] += 1
        self.refresh()

    def test_two_test_only_supplements_keep_all_assertions_and_replay_without_reinflation(self):
        previous = self.view()
        self.assertEqual(previous["sources"], self.original)
        for digit in ("c", "d"):
            self.append(previous, digit)
            before = fingerprint(self.state)
            ordinary = self.view()
            previous = deepcopy(ordinary)
            protect_delivery(self.engine, previous, {}, original_sources=self.original)
            after = self.fixture.trial.visible(previous)
            self.assertIn("unused-50", self.fixture.trial.visible(ordinary))
            self.assertNotIn("unused-50", after)
            self.assertNotIn("normalize(value, 50)", after)
            for needed in ("if op == 'sibling'", "if op in ('active', 'alias')", "return validate(value)",
                           "def validate", "def check_environment", "def fallback", "malformed value",
                           "'--keep'", "'--limit', type=validate", "test_preserve", "case.assertIsNone"):
                self.assertIn(needed, after)
            check = previous["retrieval"]["change_review"]
            self.assertEqual(check["incremental"]["added_test"], self.fixture.frozen["edits"][-1]["path"])
            self.assertEqual(check["modified_patch"], self.review["modified_patch"])
            self.assertEqual(previous["retrieval"]["independent_checks"], ordinary["retrieval"]["independent_checks"])
            self.assertEqual(previous["task"], ordinary["task"])
            for edit_row in self.fixture.frozen["edits"][1:]:
                self.assertEqual(previous["sources"][edit_row["path"]]["content"], edit_row["content"])
            self.assertNotIn("private verdict", str(previous))
            self.assertNotIn("old opinion", str(previous))
            size = lambda payload: len(canonical(provider_request(payload)))
            self.assertGreater(size(ordinary) - size(previous), 8000)
            self.assertEqual(fingerprint(self.state), before)
            replay = self.view()
            with patch.dict(self.state, pending=dict(kind="model", request=dict(payload=previous))):
                protect_delivery(self.engine, replay, {}, original_sources=self.original)
            self.assertEqual(previous, replay)
            self.fixture.observe(previous)
            for role in ("architect_accept", "challenge_review"):
                self.assertIn("unused-50", self.fixture.trial.visible(self.view(role)))

    def test_stale_checkpoint_changed_source_unverified_or_requested_inputs_keep_the_ordinary_view(self):
        self.append(self.view(), "c")
        payload = self.view()
        candidate = compact(self.engine, payload, {}, self.original)
        tag = candidate["retrieval"]["delivery_compaction"]
        checkpoint = self.task["review_checkpoint"]
        entry = self.state["receipts"][checkpoint["reviewer_effect"]]
        for target, change in (
                (checkpoint, dict(head="stale")), (checkpoint, dict(base="stale")), (checkpoint, dict(attempt=2)),
                (checkpoint, dict(spec_hash="stale")), (checkpoint, dict(reviewer_effect="missing")),
                (checkpoint, dict(tests=[])), (checkpoint, dict(edits_hash="wrong")),
                (checkpoint, dict(frozen_hash="wrong")), (entry, dict(output_hash="wrong")),
                (self.policy["project_workflow"], dict(coordinated_review=None)),
                (self.policy["reasoning"], dict(worker={})), (self.task, dict(context=["app.py#L1-L5"])),
                (self.task, dict(requested_files=["app.py"])), (self.task, dict(critical=True)),
                (self.task, dict(context_rounds=1)), (self.task, dict(revision_hunks=["pinned"])),
                (self.task["acceptance"], dict(candidate_receipt_hash="stale")),
                (self.task["memory"]["reviewer"]["sources"]["app.py"], dict(observed_sha256="wrong")),
                (self.task["candidate_evidence"], dict(head="old")), (self.task, dict(obligations={})),
                (self.policy["limits"], dict(context_files=len(payload["sources"]))),
                (payload["retrieval"]["change_review"], dict(truncated=True))):
            with self.subTest(change=change), patch.dict(target, change):
                reduced = compact(self.engine, payload, {}, self.original)
                self.assertNotIn("incremental", (reduced or payload)["retrieval"]["change_review"])
                with self.assertRaises(Closed):
                    restore(self.engine, deepcopy(payload), {}, self.original, tag)
        for method, result in (("changed", ["app.py"]), ("parents", [])):
            with self.subTest(method=method), patch.object(self.engine.repo, method, return_value=result):
                self.assertIsNone(compact(self.engine, payload, {}, self.original))

    def test_exact_wider_excerpts_can_be_narrowed_after_the_next_test_only_fix(self):
        self.append(self.view(), "c")
        previous = self.view()
        key, = [name for name in previous["sources"] if name.startswith("app.py#L")]
        self.assertIn("unused-50", previous["sources"][key]["content"])
        self.append(previous, "d")
        raw = self.view()
        reduced = compact(self.engine, raw, {}, self.original)
        change = reduced["retrieval"]["change_review"]
        self.assertEqual(change["incremental"]["paths"], ["app.py"])
        self.assertEqual(change["modified_patch"], self.review["modified_patch"])
        self.assertNotIn("unused-50", self.fixture.trial.visible(reduced))
        self.assertGreater(len(canonical(provider_request(raw))) - len(canonical(provider_request(reduced))), 8000)
        for path, row in raw["sources"].items():
            if path.startswith("tests/"):
                self.assertEqual(reduced["sources"][path], row)
        # A combined checkpoint can remember a wider view than was delivered
        # to the immediately preceding reviewer. The receipt must also match.
        for partial in ({}, {key: dict(previous["sources"][key], content="stale")}):
            with patch("agent_runtime.project_incremental._prior_input", return_value=partial):
                result = compact(self.engine, raw, {}, self.original) or raw
                self.assertNotIn("incremental", result["retrieval"]["change_review"])
        with patch.dict(self.task["memory"]["reviewer"]["sources"][key], observed_sha256="wrong"):
            result = compact(self.engine, raw, {}, self.original) or raw
            self.assertNotIn("incremental", result["retrieval"]["change_review"])

    def test_consumed_input_and_pending_model_reconstruct_after_a_crash_without_a_second_charge(self):
        self.append(self.view(), "c")
        raw = self.view()
        reduced = deepcopy(raw)
        protect_delivery(self.engine, reduced, {}, original_sources=self.original)
        self.assertIn("incremental", reduced["retrieval"]["change_review"])
        store = self.engine.store
        ledger = store.token_budget
        result = dict(usage=dict(input_tokens=42, output_tokens=7))
        with patch.object(store, "after_receipt", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            store.effect("model", reduced, lambda _: result)
        count = ledger.report()["reserved"]
        store = self.engine.store = Store(store.root)
        self.engine.state, self.engine.task = store.state, store.state["task"]
        store.token_budget = ledger
        with patch.dict(self.engine.task["review_checkpoint"], reviewer_effect="missing"):
            with self.assertRaisesRegex(Closed, "reproduce"):
                protect_delivery(self.engine, deepcopy(raw), {}, original_sources=self.original)
        protect_delivery(self.engine, raw, {}, original_sources=self.original)
        self.assertEqual(raw, reduced)
        self.assertEqual(store.effect("model", raw, lambda _: self.fail("redispatched")), result)
        self.assertEqual(ledger.report()["reserved"], count)
        self.assertEqual(ledger.report()["unknown"], 0)


class SiblingBoundaries(TestCase):
    def test_new_regressions_can_reopen_other_commands_and_unchanged_options(self):
        before = module()
        after = before.replace("type=int)\n", "type=validate)\n")
        for test in ("cli.parse_args(['other'])", "cli.parse_args(['--unused-50'])"):
            self.assertEqual(_windows(after, line_hunks("x.py", before, after), targeted=True,
                                      appended_test=test), [])

    def test_shared_or_ambiguous_code_never_loses_the_automatic_read(self):
        for changed in (
                module().replace("op == 'other'", "op == 'active'"),
                module().replace("op == 'other'", "op == selector()"),
                module().replace("        return value\n    if", "        check(value)\n    if"),
                module().replace("type=int, help=", "type=choose(), help="),
                module().replace("    active =", "    configure(other)\n    active ="),
                module().replace("    active =", "    alias = other\n    active =")):
            before = changed
            if "op == 'other'" in changed and "check(value)" not in changed:
                after = before.replace("type=int)\n", "type=validate)\n")
            else:
                after = before.replace("        return value\n    return fallback", "        return validate(value)\n    return fallback")
            with self.subTest(case=changed[:250]):
                self.assertEqual(_windows(after, line_hunks("x.py", before, after), targeted=True,
                                          appended_test=""), [])
