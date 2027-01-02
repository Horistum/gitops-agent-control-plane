"""Fresh design sessions, immutable test examples and lossless production repair views."""
from copy import deepcopy
from difflib import unified_diff
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from control_plane_core import context_checkpoint, fingerprint

from agent_runtime.context import context_revision
from agent_runtime.controller import Controller
from agent_runtime.io import canonical, digest
from agent_runtime.project_compaction import compact, restore
from agent_runtime.project_windows import supplied
from agent_runtime.reasoning import provider_request
from agent_runtime.store import Store
import test_architect_delivery as planning


def size(payload):
    return len(canonical(provider_request(payload)))


def blob(text):
    return dict(content=text, sha256=digest(text.encode()))


class DesignViews(TestCase):
    def setUp(self):
        self.policy = dict(project_workflow=dict(quality_control="v2", delivery_economy="v1",
                           evidence_review="v1", autonomous_repair="v1"), reasoning=dict(kind="codex"),
                           limits=dict(context_files=24), test_paths=["tests/test_new.py"],
                           path_syntax="segments-v2", allowed_paths=["pkg/api.py"], protected_paths=[])
        self.task = dict(head="a"*40, base="a"*40, spec_hash="spec", goal_hash="goal", risk="medium",
                         context_rounds=2, working_set=["pkg/api.py"], requested_files=["pkg/lookup.py"])
        self.engine = SimpleNamespace(policy=self.policy, task=self.task, state=dict(policy_hash="policy"),
                                      goal=dict(objective="Read rows using the contract"))
        self.fixture = "tests/test_existing.py"
        self.text = ("import unittest\nclass Existing(unittest.TestCase):\n"
                     "    def setUp(self):\n        self.value = 11\n"
                     "    def test_one(self):\n        self.assertEqual(self.value, 11)\n"
                     "    def test_other(self):\n" + "        # přidaný detail\n"*400 +
                     "        self.assertTrue(self.value)\n"
                     "    def test_reused(self):\n        self.assertTrue(self.value)\n"
                     "    def helper(self):\n        self.test_reused()\n"
                     "    @unittest.skip('platform')\n    def test_skip(self):\n        pass\n"
                     "class Other(unittest.TestCase):\n    def test_more(self):\n        pass")
        self.module = ("from .contract import read\n\ndef unrelated():\n" + "    # Unrelated implementation\n"*330 +
                       "    return None\n\ndef validate(row):\n    return row is not None\n\n"
                       "def local(row):\n    return validate(row)\n\n"
                       "def public():\n" + "    # line\n"*20 + "    return local(read())\n")
        line = len(self.module.splitlines())
        self.task["edit_regions"] = dict(head=self.task["head"], spans=[
            dict(path="pkg/api.py", start=line-1, end=line)])
        sources = {self.fixture: blob(self.text), "pkg/api.py": blob(self.module),
                   "pkg/contract.py": blob("def read(): return 10\n")}
        self.previous = context_checkpoint({}, revision=context_revision(self.task, "policy"), phase="test_design",
                                           summary="Inspect behavior", sources=sources, requests={}, facts={})
        self.full = dict(phase="test_design", retrieval=dict(context_followups_remaining=1), memory={},
                         task=deepcopy(self.task), goal=self.engine.goal, criteria=[dict(id="AC-1", text="Keep rows")],
                         sources={**sources, "pkg/lookup.py": blob("NEW LOOKUP\n")})

    def quote(self):
        return compact(self.engine, self.full, self.previous, None) or self.full

    def test_measured_repeat_keeps_conventions_dependencies_plan_and_current_request(self):
        original = deepcopy(self.full)
        checkpoint = deepcopy(self.previous)
        view = self.quote()
        self.assertEqual(self.full, original)
        self.assertEqual(self.previous, checkpoint)
        self.assertLess(size(view), size(original) * 0.6)
        self.assertGreater(size(original) - size(view), 16000)
        for key in ("goal", "criteria", "task"):
            self.assertEqual(view[key], original[key])
        self.assertEqual(view["memory"]["entries"], checkpoint["entries"])
        for path in ("pkg/lookup.py", "pkg/contract.py"):
            self.assertEqual(view["sources"][path], original["sources"][path])
        parts = view["retrieval"]["design_excerpts"]["paths"]
        self.assertEqual(parts[self.fixture]["omitted_examples"][0][2], "test_other")
        text = "".join(row["content"] for row in view["sources"].values())
        for term in ("setUp", "test_one", "test_reused", "def helper", "test_skip", "test_more",
                     "import read", "def public", "def local", "def validate", "return local(read())"):
            self.assertIn(term, text)
        self.assertNotIn("def unrelated", text)
        self.assertNotIn("def test_other", text)
        for query, source in view["sources"].items():
            if "excerpt" not in source:
                continue
            row = original["sources"][query.rsplit("#L", 1)[0]]
            part = source["excerpt"]
            self.assertEqual(source["sha256"], row["sha256"])
            self.assertEqual(source["content"], "".join(
                row["content"].splitlines(True)[part["start"]-1:part["end"]]))
        restore(self.engine, original, self.previous, None, view["retrieval"]["delivery_compaction"])
        self.assertEqual(original, view)

    def test_high_risk_legacy_first_or_stale_views_never_focus(self):
        for holder, change in [(self.task, dict(context_rounds=0)), (self.previous, dict(revision="stale")),
                               (self.task, dict(risk="high")), (self.task, dict(critical=True)),
                               (self.task, dict(candidate_critical_paths=["pkg/api.py"])),
                               (self.task, dict(frozen_tests={"edits": [self.fixture]})),
                               (self.task["edit_regions"], dict(head="other")),
                               (self.policy["project_workflow"], dict(autonomous_repair="old")),
                               (self.policy["reasoning"], dict(worker={}))]:
            with self.subTest(change=change), patch.dict(holder, change):
                self.assertNotIn("design_excerpts", self.quote()["retrieval"])

    def test_only_complete_clipped_selectors_can_be_reparsed_as_modules(self):
        path, query = "pkg/api.py", "pkg/api.py#L1-L400"
        count = len(self.module.splitlines())
        part = dict(start=1, end=count, total_lines=count)
        sources = self.full["sources"]
        prior = self.previous["sources"]
        sources[query] = dict(sources.pop(path), excerpt=part)
        prior[query] = dict(prior.pop(path), excerpt=deepcopy(part))
        self.assertIn(path, self.quote()["retrieval"]["design_excerpts"]["paths"])
        for change in (dict(start=2), dict(end=count-1), dict(total_lines=count+1)):
            with self.subTest(change=change), patch.dict(part, change), patch.dict(prior[query]["excerpt"], change):
                self.assertEqual(self.quote()["sources"][query], sources[query])
        with patch.dict(prior[query]["excerpt"], start=2):
            self.assertEqual(self.quote()["sources"][query], sources[query])

    def test_syntax_errors_and_ambiguous_line_boundaries_keep_all_bytes(self):
        for suffix in ("\nif:\n", "\n# embedded\fseparator\n"):
            row = blob(self.text + suffix)
            self.full["sources"][self.fixture] = row
            self.previous["sources"][self.fixture] = dict(sha256=row["sha256"], observed_sha256=row["sha256"],
                                                         observed_bytes=len(row["content"].encode()))
            self.assertEqual(self.quote()["sources"][self.fixture], row)

    def test_owner_inputs_explicit_selectors_and_unverified_blobs_stay_whole(self):
        for path in (self.fixture, "pkg/api.py"):
            observed = self.previous["sources"][path]
            for holder, change in [(self.task, dict(context=[path])), (self.task, dict(requested_files=[path])),
                                   (self.task, dict(requested_files=[path + "#L1-L5"])),
                                   (observed, dict(sha256="wrong")), (observed, dict(observed_sha256="wrong")),
                                   (observed, dict(observed_bytes=1)), (observed, dict(truncated=True)),
                                   (self.policy, dict(test_paths=[path]))]:
                with self.subTest(path=path, change=change), patch.dict(holder, change):
                    self.assertEqual(self.quote()["sources"][path], self.full["sources"][path])
        with patch.dict(self.policy["limits"], context_files=len(self.full["sources"])):
            self.assertLessEqual(len(self.quote()["sources"]), len(self.full["sources"]))


class DesignReplay(TestCase):
    def test_same_git_plan_and_fresh_reads_after_receipt_interruption(self):
        plan = planning.PlannerDelivery()
        self.addCleanup(plan.doCleanups)
        plan.setUp()
        plan.reads = []
        plan.files["tests/test_base.py"] = (plan.case.product / "tests/test_base.py").read_text()
        self.assertEqual(plan.advance()["phase"], "test_design")
        requests = [[planning.VIEW], [planning.STORE]]
        calls = []

        def execute(payload):
            calls.append(deepcopy(payload))
            self.assertEqual(payload["phase"], "test_design")
            reply = dict(summary="Check the contract", verdict="ready", risk="medium", findings=[],
                         acceptance_evidence=[], requested_files=[], requested_searches=[], requested_facts=[],
                         data_boundary="stored", scenarios=[dict(criterion_id="AC-1", description="Check reports")])
            if len(calls) <= len(requests):
                reply.update(verdict="need_context", requested_files=requests[len(calls)-1], scenarios=[])
            return dict(result=reply, usage=dict(input_tokens=13000, output_tokens=150))

        def controller():
            return Controller(plan.root, reasoning=SimpleNamespace(execute=execute))

        for _ in requests:
            self.assertEqual(controller().tick()["phase"], "test_design")
        engine = controller()
        with patch.object(engine.store, "after_receipt", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.tick()
        pending = Store(plan.root).state["pending"]
        final = pending["request"]["payload"]
        self.assertEqual(calls[1]["sources"][planning.VIEW]["content"], plan.files[planning.VIEW])
        self.assertIn(planning.VIEW, final["retrieval"]["design_excerpts"]["paths"])
        self.assertTrue(supplied(planning.STORE, final["sources"]))
        self.assertTrue(supplied(planning.VIEW + "#L1-L10", final["sources"]))
        plan.assert_sources(final)
        (plan.case.product / planning.VIEW).write_text("dirty worktree\n")
        replay = controller()
        self.assertEqual(replay.tick()["phase"], "developer")
        self.assertEqual(len(calls), 3)
        self.assertIn(pending["id"], replay.state["receipts"])
        self.assertIn(planning.VIEW, replay.task["memory"]["test_design"]["sources"])


class ProductionRepairPatch(TestCase):
    def test_repair_reconstructs_exact_diff_from_current_editable_lines(self):
        path = "pkg/actions.py"
        task = dict(head="b"*40, base="a"*40, risk="medium", repairs=1)
        policy = dict(reasoning=dict(kind="codex"), limits=dict(context_files=24), project_workflow=dict(
            quality_control="v2", delivery_economy="v1", evidence_review="v1", autonomous_repair="v1"))
        engine = SimpleNamespace(policy=policy, task=task)
        old = "# contract\n\ndef action():\n    return None\n\n# context\n"
        new = old.replace("    return None\n", "".join(f"    # řádek {i}\n" for i in range(250)) + "    return 17\n")
        text = "diff --git a/pkg/actions.py b/pkg/actions.py\n" + "".join(
            unified_diff(old.splitlines(True), new.splitlines(True), "a/" + path, "b/" + path))
        review = dict(head=task["head"], base=task["base"], modified_originals=[path], truncated=False,
                      modified_patch=text, patch_sha256=digest(text.encode()))
        start, end = 2, len(new.splitlines()) - 2
        content = "".join(new.splitlines(True)[start:end])
        region = dict(id=fingerprint(["regions/v1", task["head"], path, start, end, content])[:16],
                      path=path, first_line=start+1, line_count=end-start, content=content,
                      whole_file=False, new_file=False)
        full = dict(phase="developer", sources={"pkg/contract.py": blob("def read(): pass\n")}, memory={},
                    retrieval=dict(change_review=review, editable_regions=[region], evidence_review="v1",
                                   edit_protocol="regions/v1"))
        view = compact(engine, full, {}, None)
        self.assertGreater(size(full) - size(view), 2500)
        self.assertEqual(full["sources"], view["sources"])
        self.assertEqual(view["retrieval"]["editable_regions"], [region])
        self.assertIn("patch_parts", provider_request(view)["instructions"])
        result = view["retrieval"]["change_review"]
        rebuilt = ""
        for part in result["patch_parts"]:
            if isinstance(part, str):
                rebuilt += part
            else:
                self.assertEqual(part["editable_region"], region["id"])
                first, last = part["added_lines"]
                lines = content.splitlines(True)[first-region["first_line"]:last-region["first_line"]+1]
                rebuilt += "".join("+" + line for line in lines)
        self.assertEqual(rebuilt, text)
        self.assertEqual(digest(rebuilt.encode()), result["patch_sha256"])
        replay = deepcopy(full)
        restore(engine, replay, {}, None, view["retrieval"]["delivery_compaction"])
        self.assertEqual(replay, view)
        for holder, change in [(region, dict(id="bad")), (region, dict(first_line=1)),
                               (region, dict(content=content+"x")), (review, dict(truncated=True)),
                               (review, dict(head="wrong")), (review, dict(patch_sha256="bad")),
                               (task, dict(repairs=0)), (task, dict(revision_hunks=["pinned"])),
                               (task, dict(risk="high")), (policy["reasoning"], dict(worker={})),
                               (policy["project_workflow"], dict(autonomous_repair="old"))]:
            with self.subTest(change=change), patch.dict(holder, change):
                self.assertIsNone(compact(engine, full, {}, None))
        short = text[:350]
        with patch.dict(review, modified_patch=short, patch_sha256=digest(short.encode())):
            self.assertIsNone(compact(engine, full, {}, None))
