"""Owner-selected corrections use immutable Git snapshots and the usual proof gates."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.controller import Controller
from agent_runtime.git import GitRepository
from agent_runtime.io import Closed, Unavailable, digest
from agent_runtime.paths import edit_scope
from agent_runtime.project_restore import line_hunks, restore, select, source_hunks
from agent_runtime.project_revision import revise
from agent_runtime.project_status import print_status
from agent_runtime.service import RunService
from agent_runtime.store import Store
from runtime_support import build_product, goal, policy, InProcessProvider


class HunkTests(unittest.TestCase):
    def test_exact_coordinates_identity_and_content(self):
        old = "a\r\nb\r\nseparator\nold\nend"
        new = "a\r\nseparator\nnew\nend\n"
        values = line_hunks("x", old, new)
        self.assertEqual([(h.old_start, h.old_end, h.new_start, h.new_end) for h in values],
                         [(1, 2, 1, 1), (3, 5, 2, 4)])
        self.assertEqual(values[0].before, "b\r\n")
        self.assertEqual(values[1].after, "new\nend\n")
        self.assertEqual(values, line_hunks("x", old, new))
        for changed in [line_hunks("y", old, new), line_hunks("x", old, new, head="other"),
                        line_hunks("x", old, new + "more")]:
            self.assertNotEqual(values[0].id, changed[0].id)
        self.assertEqual(line_hunks("x", "", ""), [])
        self.assertNotEqual(line_hunks("x", "", None), line_hunks("x", None, ""))
        with self.assertRaises(Closed):
            line_hunks("x", "a", "b\0")
        repeated = "# same\n" * 3000
        hunk, = line_hunks("x", repeated + "old\n" + repeated, repeated + "new\n" + repeated)
        self.assertEqual((hunk.old_start, hunk.new_end), (3000, 3001))
        with self.assertRaisesRegex(Closed, "repeated lines"):
            line_hunks("x", "old\n" + repeated + "old", "new\n" + repeated + "new")

    def test_reverse_multiple_hunks_across_created_deleted_and_modified_files(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            product = home / "product"
            build_product(product)
            config = policy(product)
            repo = GitRepository.initialize(product, home / "private.git", config)
            base = repo.resolve("main")
            possible = {"app.py": "# extra\r\ndef value():\n    return 1\n# no newline",
                        "extra.py": "", "README.md": None, "kept.py": "# wanted\n"}
            edits = []
            for path, content in possible.items():
                prior = repo.read(base, path)
                edits.append({"path": path, "delete": content is None, "content": content or "",
                              "expected_sha256": digest(prior) if prior is not None else ""})
            scope = edit_scope(config, tester=False)
            head = repo.commit(base, edits, "candidate", **scope)
            task = dict(base=base, head=head, working_set=list(possible))
            state = dict(policy=config, task=task)
            ids = [h.id for h in source_hunks(repo, task) if h.path != "kept.py"]
            self.assertEqual(len(ids), 4)
            _, reversal = select(repo, state, ids[::-1], restoring=True)
            result = repo.commit(head, reversal, "selected", **scope)
            self.assertEqual(repo.changed(base, result), ["kept.py"])
            self.assertEqual(repo.read(result, "kept.py"), b"# wanted\n")
            config["protected_paths"].append("README.md")
            with self.assertRaisesRegex(Closed, "path authority"):
                select(repo, state, ids, restoring=True)


class RestoreTests(unittest.TestCase):
    def start(self, calls=20):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        home = Path(temporary.name)
        build_product(home / "product")
        config = policy(home / "product")
        config.update(adaptive_agent_graph=True, challenge=False)
        config["limits"].update(model_calls=calls, repairs=2,
                                tokens=dict(total=600000, limits={}, overhead=10000, output_reserve=2000))
        self.root = home / "run"
        self.engine = Controller.start(self.root, config, goal(approval=True), trusted_local=True)
        self.service = RunService(self.root)

        def extra(payload, result, _):
            if payload["phase"] == "developer":
                result["edits"][0]["content"] = "# extra\r\ndef value():\n    return 2\n"

        self.engine.reasoning = InProcessProvider(extra)
        self.advance("tester")
        self.hunks = source_hunks(self.engine.repo, self.engine.task)
        self.assertEqual(len(self.hunks), 2)
        self.assertEqual(self.hunks[0].after, "# extra\r\n")

    def advance(self, phase):
        for _ in range(35):
            state = self.engine.tick()
            if state["phase"] == phase:
                return self.service.decision()
            self.assertEqual(state["status"], "RUNNING", state)
        self.fail("Did not reach " + phase)

    def choose(self, ids, response="restore"):
        with patch("builtins.input", side_effect=[response]) as prompt, redirect_stdout(StringIO()) as out:
            self.assertEqual(restore(self.root, ids), 0)
            if not ids:
                prompt.assert_not_called()
        return out.getvalue()

    def test_correction_after_owner_revision_survives_restart_without_model_or_lost_tests(self):
        self.start(calls=6)
        with patch("builtins.input", return_value="revise"), redirect_stdout(StringIO()):
            revise(self.root, "Restore unrelated changes.")
        self.engine.reasoning = InProcessProvider(
            lambda payload, output, _: output["edits"][0].update(
                content="# extra2\r\ndef value():\n    return 2\n"))
        before = self.advance("tester")
        self.assertEqual(self.engine.task["repairs"], 1)
        usage = self.service.usage()
        self.assertEqual(usage["reserved_calls"], 4)
        with redirect_stdout(StringIO()) as status:
            print_status(self.root)
        self.assertIn("agentctl restore", status.getvalue())
        self.assertNotIn("agentctl revise", status.getvalue())
        ids = [source_hunks(self.engine.repo, self.engine.task)[0].id]
        with self.assertRaisesRegex(Closed, "stale"):
            self.choose([self.hunks[0].id])
        self.assertIn(ids[0], self.choose([]))
        output = self.choose(ids)
        self.assertIn(r"# extra2\r\n", output)
        self.assertIn("agentctl resume --one", output)
        stored = Store(self.root).state
        self.assertEqual(stored["phase"], "apply_developer")
        self.assertEqual(stored["task"]["repairs"], 2)
        self.assertEqual(stored["human_actions"][-1]["hunks"], ids)
        self.assertEqual(stored["human_actions"][-1]["before"]["head"], before["head"])
        with patch.object(self.engine.store, "after_receipt", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.engine.tick()
        self.engine = Controller(self.root, reasoning=InProcessProvider())
        with patch.object(self.engine.repo, "commit", side_effect=AssertionError("receipt replay required")):
            after = self.advance("verify")
        self.assertEqual(self.engine.repo.read(after["head"], "app.py"), b"def value():\n    return 2\n")
        self.assertEqual(self.engine.repo.parents(after["head"]), [before["head"]])
        self.advance("tester")
        self.assertEqual(self.engine.reasoning.calls, [])
        self.assertEqual(self.service.usage()["token_budget"], usage["token_budget"])
        approval = self.advance("await_human")
        self.assertEqual(approval["status"], "NEEDS_DECISION")
        self.assertEqual([p["phase"] for p in self.engine.reasoning.calls], ["tester", "reviewer"])
        self.assertEqual(approval["evidence"]["candidate_evidence"]["head"], approval["head"])
        self.assertTrue(approval["evidence"]["candidate_evidence"]["passed"])

    def test_stale_selection_invalid_scope_and_rejected_preview_leave_state_unchanged(self):
        self.start()
        ids = [self.hunks[0].id]
        prior = self.service.decision()
        for bad in [ids * 2, ["invalid"], [h.id for h in self.hunks], ids + ["stale"]]:
            with self.assertRaises(Closed):
                self.choose(bad)
        for reply in ("", "revise", "approve", EOFError(), KeyboardInterrupt()):
            self.assertIn("No action", self.choose(ids, reply))
        self.assertEqual(self.service.decision(), prior)

        def stale(prompt):
            Store(self.root).save()
            return "restore"

        with patch("builtins.input", side_effect=stale), redirect_stdout(StringIO()):
            with self.assertRaisesRegex(Closed, "changed"):
                restore(self.root, ids)
        self.assertEqual(self.service.decision(), prior)

        def moved(prompt):
            ref = f"refs/heads/agent/{prior['run_id']}/TASK-1/1"
            self.engine.repo.text("update-ref", ref, prior["base"])
            return "restore"

        with patch("builtins.input", side_effect=moved), redirect_stdout(StringIO()):
            with self.assertRaisesRegex(Closed, "candidate branch"):
                restore(self.root, ids)
        self.assertEqual(self.service.decision(), prior)

    def test_listing_without_active_task_is_a_read(self):
        self.start()
        self.service.act("cancel", self.service.decision()["decision_hash"])
        before = (self.root / "state.json").read_bytes()
        self.assertIn("No selectable", self.choose([]))
        with self.assertRaisesRegex(Closed, "active unmerged"):
            self.choose([self.hunks[0].id])
        self.assertEqual((self.root / "state.json").read_bytes(), before)

    def test_frozen_tests_unchanged_and_approval_invalidated(self):
        self.start()
        before = self.advance("await_human")
        frozen = self.engine.task["frozen_tests"]
        hunks = source_hunks(self.engine.repo, self.engine.task)
        self.assertEqual({h.path for h in hunks}, {"app.py"})
        self.choose([hunks[0].id])
        with self.assertRaises(Closed):
            self.service.approve(before["binding"], before["decision_hash"])
        self.engine = Controller(self.root, reasoning=InProcessProvider())
        after = self.advance("await_human")
        self.assertEqual(after["status"], "NEEDS_DECISION")
        self.assertNotEqual(after["binding"], before["binding"])
        self.assertEqual(frozen, self.engine.task["frozen_tests"])
        self.assertEqual([p["phase"] for p in self.engine.reasoning.calls], ["reviewer"])

    def test_pending_call_cannot_be_abandoned_by_restoration(self):
        self.start()
        with patch.object(self.engine.reasoning, "execute", side_effect=Unavailable("response lost")):
            before = self.advance("await_human")
        with self.assertRaisesRegex(Closed, "pending"):
            self.choose([self.hunks[0].id])
        self.assertEqual(before, self.service.decision())

    def test_scoped_model_correction_binds_selected_coordinates_without_content(self):
        self.start()
        ids = [self.hunks[0].id]
        with patch("builtins.input", return_value="revise"), redirect_stdout(StringIO()):
            revise(self.root, "Remove only the stray comment.", ids)
        state = Store(self.root).state
        self.assertEqual(state["phase"], "developer")
        self.assertEqual(state["task"]["revision_hunks"], [self.hunks[0].scope()])
        self.assertEqual(state["human_actions"][-1]["hunks"], ids)
        # A legacy provider can still propose the entire file. It must not be
        # able to change the return value alongside the selected deletion.
        self.engine.reasoning = InProcessProvider(
            lambda payload, output, _: output["edits"][0].update(content="def value():\n    return 3\n"))
        with patch.object(self.engine.repo, "commit") as commit:
            held = self.advance("await_human")
            commit.assert_not_called()
        self.assertEqual(held["status"], "BLOCKED_POLICY")
        self.assertIn("owner-selected correction", held["reason"])
        self.assertEqual(held["head"], state["task"]["head"])
        self.assertIsNone(held["pending_effect"])
