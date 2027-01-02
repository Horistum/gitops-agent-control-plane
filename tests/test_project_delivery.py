"""Public CLI and disposable real Git products. Test-only role replies never reach a provider."""
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from agent_runtime.change_review import read_draft
from agent_runtime.io import Closed, atomic_json, read_json
from agent_runtime.store import Store
from runtime_support import proposal
import test_project_cli as fixtures


class ProjectDelivery(TestCase):
    def setUp(self):
        case = self.case = fixtures.ProjectTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.isolated_test_peer()
        self.invoke, self.project = case.invoke, case.project
        self.cli_args = ("run", "Return two", "--keep", "Keep the original display label.")
        (case.product / "display.py").write_text("def label():\n    return 'public'\n")
        case.git("add", "display.py")
        case.git("commit", "-qm", "Display")
        self.base = case.git("rev-parse", "HEAD")
        self.invoke(*case.setup, "--allow", "display.py", "--tokens", "320000")
        self.calls = []
        mock = patch("agent_runtime.reasoning.Reasoning.execute", side_effect=self.reply)
        mock.start()
        self.addCleanup(mock.stop)

    def reply(self, payload):
        """First developer introduces a regression that the selected baseline cannot see."""
        self.calls.append(payload)
        phase, task = payload["phase"], payload["task"]
        output = proposal({**payload, "task": {**task, "context": ["app.py", "display.py"]}})
        if phase == "developer":
            restored = task["repairs"] > 0
            src = payload["sources"]["display.py"]
            edit = dict(path="display.py", expected_sha256=src["sha256"], delete=False,
                        content="def label():\n    return 'public'\n" if restored
                        else "def label():\n    return 'changed'\n")
            output["edits"] = [edit] if restored else output["edits"] + [edit]
        if phase == "test_design":
            output["scenarios"] = [dict(criterion_id=c["id"], description=c["text"])
                                   for c in payload["criteria"]]
        if phase == "tester":
            path, = payload["authority"]["test_paths"]
            output["edits"][0]["path"] = path
            name = Path(path).stem + ".TASK1:"
            output["bindings"][0]["test_id"] = name + "test_value"
            output["edits"][0]["content"] += (
                "    def test_existing_label(self):\n"
                "        from display import label\n"
                "        self.assertEqual(label(), 'public')\n")
            output["bindings"].append(dict(criterion_id=payload["criteria"][-1]["id"],
                                           test_id=name + "test_existing_label", mode="regression"))
        return {"result": output, "usage": {"input_tokens": 200, "output_tokens": 40}}

    def test_keep_repairs_regression_before_approval_then_exports_same_tree(self):
        self.invoke(*self.cli_args, "--review-code", "--one", answer="run", expected=2)
        text = self.invoke("resume", expected=2)
        self.assertIn("Original tests passed", text)
        self.assertIn("agentctl revise", text)
        self.assertEqual(self.calls[-1]["phase"], "developer")
        first = Store(self.project.root()).state
        self.assertEqual(first["task"]["phase"], "tester")
        self.assertEqual(first["goal"]["items"][0]["acceptance"][1]["kind"], "compatibility")
        held = self.invoke("resume", expected=2)
        self.assertIn("NEEDS_DECISION", held)
        task = Store(self.project.root()).state["task"]
        self.assertEqual(task["repairs"], 1)
        self.assertEqual(task["feedback"][-1]["phase"], "independent_verify")
        self.assertEqual(len([c for c in self.calls if c["phase"] == "tester"]), 1)
        self.assertEqual(len(task["frozen_tests"]["bindings"]), 2)
        self.assertEqual(task["independent_baseline"]["junit"]["assertion_failures"], 1)
        developer, repair = [c for c in self.calls if c["phase"] == "developer"]
        self.assertNotIn("change_review", developer["retrieval"])
        self.assertIn("-    return 'public'", repair["retrieval"]["change_review"]["modified_patch"])
        for request in self.calls:
            if request["phase"] in ("reviewer", "architect_accept", "tester"):
                review = request["retrieval"]["change_review"]
                self.assertIn("-    return 1", review["modified_patch"])
                self.assertFalse(review["truncated"])
                if request["phase"] != "tester":
                    self.assertNotIn("display.py", review["changed"])
        self.assertIn("preserved behavior 1", self.invoke("diff"))
        self.invoke("approve", answer="approve")
        self.assertIn("COMPLETED", self.invoke("resume"))
        self.invoke("export", "review/checked")
        self.assertEqual(self.case.git("rev-parse", "HEAD"), self.base)
        self.assertEqual(self.case.git("status", "--porcelain"), "")
        self.assertIn("return 2", self.case.git("show", "review/checked:app.py"))
        self.assertIn("return 'public'", self.case.git("show", "review/checked:display.py"))

    def test_missing_regression_or_reused_test_requires_correction_before_commit(self):
        for kind in ("missing", "reused"):
            with self.subTest(kind=kind):
                self.invoke("run", "Return two", "--review-code", answer="run", expected=2)
                before = Store(self.project.root()).state["task"]
                def invalid(payload):
                    answer = self.reply(payload)
                    bindings = answer["result"]["bindings"]
                    if kind == "missing":
                        bindings.pop()
                    else:
                        bindings[-1]["test_id"] = before["baseline"]["junit"]["executed_identities"][0]
                    return answer

                with patch("agent_runtime.reasoning.Reasoning.execute", side_effect=invalid):
                    self.invoke("resume", "--one", expected=2)
                state = Store(self.project.root()).state
                self.assertIsNone(state["pending"])
                self.assertEqual(state["phase"], "tester")
                self.assertTrue(self.calls[-1]["retrieval"]["require_new_regression"])
                self.assertEqual(state["task"]["feedback"][-1]["kind"], "test_binding")
                self.assertEqual(state["task"]["head"], before["head"])
                self.invoke("cancel", answer="cancel")

    def test_replan_cannot_expand_scope_past_frozen_evidence(self):
        def single_module(payload):
            output = proposal({**payload, "task": {**payload["task"], "context": ["app.py"]}})
            if payload["phase"] == "tester":
                path, = payload["authority"]["test_paths"]
                output["edits"][0]["path"] = path
                output["bindings"][0]["test_id"] = Path(path).stem + ".TASK1:test_value"
            return {"result": output, "usage": {}}

        with patch("agent_runtime.reasoning.Reasoning.execute", side_effect=single_module):
            self.assertIn("NEEDS_DECISION", self.invoke("run", "Return two", answer="run", expected=2))
        frozen = Store(self.project.root()).state["task"]["frozen_tests"]
        self.invoke("replan", answer="replan")
        text = self.invoke("resume", expected=2)
        self.assertIn("Retained tests cannot cover this plan", text)
        state = Store(self.project.root()).state
        self.assertEqual(state["status"], "BLOCKED_POLICY")
        self.assertEqual(state["task"]["frozen_tests"], frozen)
        self.assertNotIn("tester", [c["phase"] for c in self.calls])

    def test_cancelled_source_is_only_draft_under_new_authority(self):
        self.invoke(*self.cli_args, "--review-code", answer="run", expected=2)
        root = self.project.root()
        args = (*self.cli_args, "--from-run", root.name)
        self.assertIn("Source changes for developer only", self.invoke(*args, "--dry-run"))
        self.assertIn("cancelled", self.invoke(*args, expected=2))
        self.invoke("cancel", answer="cancel")
        before = (root / "state.json").read_bytes()
        count = len(self.calls)
        held = self.invoke(*args, "--review-code", answer="run", expected=2)
        self.assertIn("Original tests passed", held)
        self.assertNotEqual(root, self.project.root())
        self.assertEqual(before, (root / "state.json").read_bytes())
        for call in self.calls[count:]:
            if call["phase"] == "developer":
                draft = call["retrieval"]["change_review"]["untrusted_draft"]
                self.assertEqual(draft["run"], root.name)
                self.assertIn("+    return 'changed'", draft["patch"])
            else:
                self.assertNotIn("untrusted_draft", call["retrieval"].get("change_review", {}))
        self.assertEqual(Store(self.project.root()).state["model_calls"], len(self.calls) - count)
        self.assertEqual(self.case.git("rev-parse", "HEAD"), self.base)

    def test_omit_hunk_previews_a_clean_draft_without_modifying_a_prior_run(self):
        from agent_runtime.git import GitRepository
        from agent_runtime.project_restore import source_hunks
        self.invoke(*self.cli_args, "--review-code", answer="run", expected=2)
        root = self.project.root()
        state = Store(root).state
        repo = GitRepository(root / "product.git", state["policy"]["base_branch"])
        change, = [h for h in source_hunks(repo, state["task"]) if h.path == "display.py"]
        before, calls = (root / "state.json").read_bytes(), len(self.calls)
        args = (*self.cli_args, "--from-run", root.name, "--omit-hunk", change.id)
        self.assertIn(change.id, self.invoke("restore"))
        self.assertIn(change.id, self.invoke("diff"))
        preview = self.invoke(*args, "--dry-run")
        self.assertIn("+    return 2", preview)
        self.assertNotIn("display.py b/display.py", preview)
        self.assertIn("stale", self.invoke(*args, "--omit-hunk", "bad", "--dry-run", expected=2))
        self.assertIn("cancelled", self.invoke(*args, expected=2))
        self.assertEqual((root / "state.json").read_bytes(), before)
        self.assertEqual(len(self.calls), calls)
        self.invoke("cancel", answer="cancel")
        self.invoke(*args, "--one", answer="run", expected=2)
        draft = Store(self.project.root()).state["project_draft"]
        self.assertEqual(draft["paths"], ["app.py"])
        self.assertEqual(draft["excluded_hunks"], [change.id])
        self.assertIn(draft["digest"], preview)
        self.assertNotIn("display.py", draft["patch"])

    def test_draft_rejects_branch_drift_and_narrower_scope_and_excludes_prior_tests(self):
        self.invoke(*self.cli_args, answer="run", expected=2)
        run = self.project.root().name
        test, = Store(self.project.root()).state["policy"]["test_paths"]
        self.invoke("cancel", answer="cancel")
        _, base, policy, _, _ = self.project.inputs("Do the work")
        draft = read_draft(self.project, run, policy, base, preview=False)
        self.assertNotIn(test, draft["patch"])
        self.assertEqual(draft["paths"], ["app.py"])
        with self.assertRaisesRegex(Closed, "same checkout"):
            read_draft(self.project, run, policy, "0" * 40, preview=False)
        with self.assertRaisesRegex(Closed, "scope"):
            read_draft(self.project, run, dict(policy, allowed_paths=["display.py"]), base, preview=False)

    def test_tampered_draft_is_never_delivered(self):
        self.invoke(*self.cli_args, "--review-code", answer="run", expected=2)
        run = self.project.root().name
        self.invoke("cancel", answer="cancel")
        self.invoke(*self.cli_args, "--from-run", run, "--one", answer="run", expected=2)
        root = self.project.root()
        state = read_json(root / "state.json")
        state["project_draft"]["base"] = "0" * 40
        atomic_json(root / "state.json", state)
        result = self.invoke("resume", expected=2)
        self.assertIn("no longer matches", result)
        self.assertEqual(self.calls[-1]["phase"], "test_design")

    def test_cancel_during_replan_cannot_reuse_a_superseded_attempt(self):
        self.invoke(*self.cli_args, "--review-code", answer="run", expected=2)
        run = self.project.root().name
        self.invoke("replan", answer="replan")
        self.invoke("cancel", answer="cancel")
        text = self.invoke(*self.cli_args, "--from-run", run, "--dry-run", expected=2)
        self.assertIn("No exact owner-cancelled candidate", text)

    def test_draft_rechecks_retained_candidate_ref(self):
        self.invoke(*self.cli_args, "--review-code", answer="run", expected=2)
        root = self.project.root()
        self.invoke("cancel", answer="cancel")
        self.case.git("--git-dir=" + str(root / "product.git"), "update-ref",
                      "refs/heads/agent/" + root.name + "/TASK-1/1", self.base)
        text = self.invoke(*self.cli_args, "--from-run", root.name, "--dry-run", expected=2)
        self.assertIn("retained run refs", text)
