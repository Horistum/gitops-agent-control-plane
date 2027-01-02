"""Preserve changed code, test evidence, review independence and exact observed bytes."""
import copy
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent_runtime.io import canonical, digest
from agent_runtime.project_focus import focus_sources
from agent_runtime.prompts import PROJECT_BRIEF, PROJECT_PROFILE, project_profile
from agent_runtime.reasoning import Reasoning, provider_request


class FocusedSources(unittest.TestCase):
    def setUp(self):
        self.before = ("import os\n\n"
                       "def helper():\n    return 'kept dependency'\n\n"
                       "def unrelated():\n" + "    # unrelated implementation detail\n" * 290 +
                       "    return None\n\n"
                       "class Project:\n    @staticmethod\n    def history():\n" +
                       "        # surrounding contract\n" * 20 +
                       "        return 2\n\nPUBLIC = True\n")
        self.after = self.before.replace("return 2", "return helper()")
        task = dict(base="base", head="head", risk="medium", working_set=["app.py"])
        self.engine = SimpleNamespace(task=task,
            repo=SimpleNamespace(read=lambda rev, path: self.before.encode()),
            policy={"test_paths": ["test.py"], "limits": {"context_files": 24}})
        self.payload = dict(phase="tester", sources={
            "app.py": dict(content=self.after, sha256=digest(self.after.encode())),
            "new.py": dict(content="new file"),
            "test.py": dict(content="complete private independent tests")},
            retrieval=dict(change_review=dict(base="base", head="head", modified_originals=["app.py"],
                                              modified_patch="-        return 2\n+        return helper()", truncated=False)),
            task=dict(independent_baseline="negative control", candidate_evidence="positive control"))

    def test_exact_changed_functions_helpers_evidence_and_tests_remain_visible(self):
        for role in ("tester", "architect_accept"):
            view = copy.deepcopy(self.payload)
            view["phase"] = role
            focus_sources(self.engine, view)
            review = view["retrieval"]["change_review"]
            self.assertEqual(review["focused_files"], ["app.py"])
            self.assertEqual(review["modified_patch"], self.payload["retrieval"]["change_review"]["modified_patch"])
            self.assertEqual(view["task"], self.payload["task"])
            for p in ("test.py", "new.py"):
                self.assertEqual(view["sources"][p], self.payload["sources"][p])
            excerpts = []
            for path, row in view["sources"].items():
                if path.startswith("app.py"):
                    part = row["excerpt"]
                    self.assertEqual(row["sha256"], digest(self.after.encode()))
                    self.assertEqual(row["content"], "".join(
                        self.after.splitlines(True)[part["start"] - 1:part["end"]]))
                    excerpts.append(row["content"])
            visible = "".join(excerpts)
            for needed in ("@staticmethod", "kept dependency", "return helper()", "PUBLIC = True", "import os"):
                self.assertIn(needed, visible)
            self.assertEqual(visible.count("surrounding contract"), 20)
            self.assertLess(len(canonical(view)), len(canonical(self.payload)) // 2)

    def test_decorators_stay_intact_and_no_spare_turn_never_suggests_unconditional_lookup(self):
        decorated = "@(\n    decorator\n)\ndef decorated():\n    return 'original'\n\n"
        self.before = decorated + self.before
        text = decorated + self.after
        self.payload["sources"]["app.py"] = dict(content=text, sha256=digest(text.encode()))
        self.payload["retrieval"]["context_followups_remaining"] = 0
        focus_sources(self.engine, self.payload)
        review = self.payload["retrieval"]["change_review"]
        self.assertIn("blocked", review["source_note"])
        self.assertTrue(any(decorated in row["content"] for row in self.payload["sources"].values()))

    def test_primary_review_explicit_reads_and_uncertain_cases_keep_full_sources(self):
        for role in ("reviewer", "chief_accept", "challenge_review", "developer", "architect"):
            view = dict(self.payload, phase=role)
            before = copy.deepcopy(view)
            focus_sources(self.engine, view)
            self.assertEqual(view, before)
        for override in (dict(critical=True), dict(risk="high"), dict(context_rounds=1),
                         dict(candidate_critical_paths=["test.py"]), dict(supplement={"frozen_hash": "hash"}),
                         dict(repairs=1), dict(context=["app.py"]), dict(requested_files=["app.py"])):
            with self.subTest(override=override), patch.dict(self.engine.task, override):
                view = copy.deepcopy(self.payload)
                focus_sources(self.engine, view)
                self.assertEqual(view, self.payload)
        for key, value in (("truncated", True), ("head", "wrong"), ("modified_patch", "")):
            view = copy.deepcopy(self.payload)
            view["retrieval"]["change_review"][key] = value
            focus_sources(self.engine, view)
            self.assertEqual(view["sources"], self.payload["sources"])
        self.engine.policy["limits"]["context_files"] = len(self.payload["sources"])
        view = copy.deepcopy(self.payload)
        focus_sources(self.engine, view)
        self.assertEqual(view, self.payload)

    def test_deleted_code_stays_in_patch_and_invalid_source_is_not_sliced(self):
        for change in ("        pass\n", "        return (\n", "        pass\n\f"):
            after = self.after.replace("        return helper()\n", change)
            view = copy.deepcopy(self.payload)
            view["sources"]["app.py"] = dict(content=after, sha256=digest(after.encode()))
            view["retrieval"]["change_review"]["modified_patch"] = "-        return 2\n+" + change
            focus_sources(self.engine, view)
            self.assertIn("return 2", view["retrieval"]["change_review"]["modified_patch"])
            if change == "        pass\n":
                self.assertTrue(any("        pass\n" in src["content"] for src in view["sources"].values()))
            else:
                self.assertEqual(view["sources"]["app.py"]["content"], after)

    def repaired_review(self):
        payload = copy.deepcopy(self.payload)
        payload["phase"] = "reviewer"
        self.engine.policy["test_paths"].append("extra.py")
        payload["sources"]["extra.py"] = {"content": "independent supplementary checks"}
        payload["retrieval"]["independent_checks"] = {"observed": [{"test_id": "extra.Case:test_revision"}]}
        payload["retrieval"]["change_review"]["changed"] = list(payload["sources"])
        payload["task"]["acceptance"] = {"rows": ["immutable binding"]}
        payload["task"]["feedback"] = [{"findings": ["recheck the boundary"]}]
        previous = digest(b"previous candidate")
        proof = dict(base="base", spec_hash="spec")
        self.engine.task.update(
            repairs=1, spec_hash="spec", acceptance=dict(passed=True), obligations=dict(passed=True),
            candidate_evidence=dict(proof, head="head", passed=True),
            independent_baseline=dict(proof, head="original-with-tests"),
            frozen_tests=dict(edits=[dict(path=path, content=payload["sources"][path]["content"])
                                     for path in self.engine.policy["test_paths"]]),
            memory={"reviewer": {"sources": {"app.py": dict(sha256=previous, observed_sha256=previous)},
                                 "entries": [{"summary": "private previous opinion"}]}})
        return payload

    def test_repair_reviews_keep_live_patch_tests_and_evidence_without_sharing_opinions(self):
        original = self.repaired_review()
        before = copy.deepcopy(self.engine.task)
        for role in ("reviewer", "architect_accept"):
            payload = copy.deepcopy(original)
            payload["phase"] = role
            focus_sources(self.engine, payload)
            review = payload["retrieval"]["change_review"]
            self.assertEqual(review["focused_files"], ["app.py"])
            self.assertEqual(review["modified_patch"], original["retrieval"]["change_review"]["modified_patch"])
            self.assertEqual(payload["retrieval"]["independent_checks"], original["retrieval"]["independent_checks"])
            for path in ("test.py", "extra.py", "new.py"):
                self.assertEqual(payload["sources"][path], original["sources"][path])
            self.assertEqual(payload["task"], original["task"])
            encoded = canonical(payload)
            self.assertIn(b"return helper()", encoded)
            self.assertNotIn(b"private previous opinion", encoded)
            self.assertLess(len(encoded), len(canonical(original)) // 2)
            self.assertEqual(self.engine.task, before)

    def test_repairs_require_current_proofs_intact_tests_and_a_first_full_primary_review(self):
        payload = self.repaired_review()
        task = self.engine.task
        prior = task["memory"]["reviewer"]["sources"]["app.py"]
        for target, override in (
                (task, dict(memory={})), (prior, dict(observed_sha256="only an excerpt")),
                (task["candidate_evidence"], dict(head="old")), (task["candidate_evidence"], dict(passed=False)),
                (task["independent_baseline"], dict(base="other")),
                (task, dict(acceptance={"passed": False})), (task, dict(obligations={})),
                (task, dict(frozen_tests=None)), (task["frozen_tests"]["edits"][0], dict(content="changed")),
                (task["frozen_tests"]["edits"][1], dict(content="changed")),
                (payload["sources"], {"test.py": {"omitted": True}}),
                (payload["sources"], {"new.py": {"binary": True}}),
                (payload, dict(phase="tester")), (payload, dict(phase="challenge_review"))):
            with self.subTest(override=override), patch.dict(target, override):
                view = copy.deepcopy(payload)
                focus_sources(self.engine, view)
                self.assertEqual(view, payload)

    def test_followup_keeps_requested_files_and_prior_full_views(self):
        task = self.engine.task
        task.update(context_rounds=1, requested_files=["new.py"])
        view = copy.deepcopy(self.payload)
        first = copy.deepcopy(self.payload)
        with patch.dict(task, context_rounds=0, requested_files=[]):
            focus_sources(self.engine, first)
        parts = {k: {"excerpt": row["excerpt"]} for k, row in first["sources"].items() if "excerpt" in row}
        prior = {"sources": parts}
        task["memory"] = {"tester": prior}
        view["memory"] = prior
        focus_sources(self.engine, view)
        self.assertEqual(view["sources"], first["sources"])
        self.assertTrue(prior["sources"])
        self.assertFalse(view["memory"]["sources"])
        for override in (dict(requested_files=["app.py"]), dict(requested_files=["app.py#L1-L2"]),
                         dict(context=["app.py#L3-L4"]), dict(memory={"tester": {"sources": {"app.py": {}}}})):
            with self.subTest(override=override), patch.dict(task, override):
                view = copy.deepcopy(self.payload)
                focus_sources(self.engine, view)
                self.assertEqual(view, self.payload)

    def test_indirect_validators_and_cycles_are_kept_once(self):
        validator = "def validate():\n    return 'validated' if safe else helper()\n\n"
        self.before = validator + self.before.replace("return 'kept dependency'", "return validate()")
        after = self.before.replace("return 2", "return helper()")
        view = copy.deepcopy(self.payload)
        view["sources"]["app.py"] = dict(content=after, sha256=digest(after.encode()))
        focus_sources(self.engine, view)
        visible = "".join(row["content"] for row in view["sources"].values())
        self.assertNotIn("unrelated implementation", visible)
        self.assertEqual(visible.count("def validate()"), 1)
        self.assertEqual(visible.count("def helper()"), 1)


class ProjectCodexProfile(unittest.TestCase):
    def test_profile_is_scoped_and_untrusted_text_stays_in_stdin(self):
        for reasoning in ({"kind": "command"}, {"kind": "codex", "worker": {}}):
            self.assertEqual(project_profile({"reasoning": reasoning}), {})
        config = dict(kind="codex", argv=["codex"], model="", codex_home="/fixture", timeout=1)
        payload = dict(phase="developer", goal="untrusted-data", sources={}, retrieval=project_profile(
            {"reasoning": config}))
        self.assertEqual(payload["retrieval"]["codex_profile"], PROJECT_PROFILE)
        envelope = provider_request(payload)

        def execute(argv, **kwargs):
            from json import loads
            option, = [v for v in argv if v.startswith("model_instructions_file=")]
            path = Path(loads(option.split("=", 1)[1]))
            self.assertEqual(path.parent, kwargs["cwd"])
            self.assertEqual(path.read_text(), envelope["instructions"])
            self.assertTrue(path.read_text().startswith(PROJECT_BRIEF))
            self.assertNotIn("untrusted-data", path.read_text())
            self.assertEqual(loads(kwargs["data"]), {"input": payload})
            self.assertEqual(loads(Path(argv[argv.index("--output-schema") + 1]).read_text()),
                             envelope["output_schema"])
            self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
            for flag in ("--ignore-user-config", "--ignore-rules", "--ephemeral", "features.shell_tool=false",
                         "features.hooks=false", "features.plugins=false", "features.apps=false",
                         "features.code_mode_host=false", "mcp_servers={}", "features.browser_use=false",
                         "features.multi_agent=false", 'approval_policy="never"', 'web_search="disabled"'):
                self.assertIn(flag, argv)
            raise StopIteration

        with patch("agent_runtime.reasoning.run", side_effect=execute), self.assertRaises(StopIteration):
            Reasoning(config).execute(payload)
