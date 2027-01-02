"""Reproduce a testing-only repair, an append-only retry, and an exact model replay."""
from copy import deepcopy
from difflib import unified_diff
from unittest import TestCase
from unittest.mock import patch

from control_plane_core import context_checkpoint, fingerprint

from agent_runtime.context import context_revision
from agent_runtime.io import Closed, canonical, digest
from agent_runtime.project_checks import request_extension
from agent_runtime.project_compaction import compact, restore
from agent_runtime.project_context import protect_delivery, reserve_request
from agent_runtime.project_probe_runner import preamble, supplement_preamble
from agent_runtime.reasoning import provider_request
import test_project_repeats as fixtures


def size(payload):
    return len(canonical(provider_request(payload)))


class EvidenceViews(TestCase):
    def setUp(self):
        trial = self.trial = fixtures.RepeatReads()
        self.addCleanup(trial.doCleanups)
        trial.setUp()
        self.task, self.policy, self.engine = trial.task, trial.policy, trial.engine
        self.primary = trial.trial.path
        self.frozen = self.task["frozen_tests"]
        adapter = preamble(self.policy)
        self.policy["project_workflow"]["evidence_review"] = "v1"
        self.policy["test_paths"].append("tests/test_third.py")
        self.engine.state["policy_hash"] = fingerprint(self.policy)
        body = self.frozen["edits"][0]["content"].replace(adapter, preamble(self.policy))
        self.frozen["edits"][0]["content"] = body
        self.frozen["hash"] = fingerprint(self.frozen["edits"])
        trial.original[self.primary] = fixtures.source(body)

    def observe(self, view):
        self.task["memory"]["reviewer"] = context_checkpoint(
            {}, revision=context_revision(self.task, self.engine.state["policy_hash"]),
            phase="reviewer", summary="old opinion", sources=view["sources"], requests={}, facts={})

    def append(self, digit):
        self.task.update(production_head=self.task["head"], head=digit * 40,
                         test_repairs=len(self.frozen["edits"]))
        self.task["candidate_evidence"]["head"] = self.task["head"]
        path = self.policy["test_paths"][len(self.frozen["edits"])]
        text = ("def check(case, variant):\n    case.assertTrue(variant)\n\n" +
                supplement_preamble(self.policy) +
                "\n    def test_1_revision(self):\n        self._run_probe(check, 'revision')\n")
        self.frozen["edits"].append(dict(path=path, content=text))
        self.frozen["hash"] = fingerprint(self.frozen["edits"])
        self.trial.original[path] = fixtures.source(text)

    def retained(self, role):
        full = self.trial.view(role, focus=False)
        short = self.trial.view(role)
        self.assertGreater(size(full) - size(short), 9000)
        self.assertEqual(full["retrieval"]["independent_checks"], short["retrieval"]["independent_checks"])
        text = self.trial.visible(short)
        self.assertIn("return validate()", text)
        self.assertNotIn("option-399", text)
        self.assertNotIn("old opinion", text)
        for edit in self.frozen["edits"]:
            path = edit["path"]
            visible = "".join(row["content"] for key, row in short["sources"].items()
                              if key.rsplit("#L", 1)[0] == path)
            self.assertEqual(visible, edit["content"].replace(preamble(self.policy), ""))
        floor = reserve_request(self.engine.state, role)["input"]
        self.assertEqual(floor["sources"], {key: row if "excerpt" in row else {"content": row["content"]}
                                            for key, row in short["sources"].items() if key.startswith("tests/")})
        return short

    def test_review_and_supplement_never_lose_authored_regressions_or_reinflate_prior_excerpts(self):
        initial = self.trial.view()
        self.assertEqual(initial["sources"], self.trial.original)
        self.observe(initial)
        for digit in ("c", "d"):
            request_extension(self.policy, self.task, "exercise the unresolved evidence", ["AC-1"])
            self.retained("tester")
            self.task.pop("supplement")
            self.append(digit)
            short = self.retained("reviewer")
            self.observe(short)
            self.retained("architect_accept")
        self.assertEqual(self.task["repairs"], 0)

    def test_wrong_parent_unseen_bytes_and_owner_pins_keep_full_sources(self):
        self.observe(self.trial.view())
        self.append("c")
        self.observe(self.retained("reviewer"))
        self.append("d")
        reads = self.task["memory"]["reviewer"]["sources"]
        key = next(k for k in reads if k.startswith("app.py#L"))
        for holder, change in (
                (self.task, dict(production_head="stale")), (self.task, dict(critical=True)),
                (self.task, dict(context=["app.py"])), (self.task, dict(requested_files=["app.py#L1-L5"])),
                (self.task["candidate_evidence"], dict(head="stale")),
                (reads[key], dict(observed_sha256="wrong")), (reads[key], dict(sha256="wrong")),
                (self.frozen, dict(hash="wrong")), (self.policy["reasoning"], dict(worker={}))):
            with self.subTest(change=change), patch.dict(holder, change):
                self.assertEqual(self.trial.view()["sources"], self.trial.original)

    def patch_view(self):
        body = "from .usage import usage_report\n" + "".join(
            f"def added_{i}():\n    return 'přírůstek {i}'\n\n" for i in range(90))
        before = "def removed(): pass\n" + self.trial.trial.before
        after = body + self.trial.trial.after
        self.trial.trial.before = before
        self.trial.original["app.py"] = fixtures.source(after)
        patch_text = "diff --git a/app.py b/app.py\n" + "".join(
            unified_diff(before.splitlines(True), after.splitlines(True), "a/app.py", "b/app.py", n=2))
        view = self.trial.view()
        view["retrieval"]["change_review"].update(
            modified_patch=patch_text, patch_sha256=digest(patch_text.encode()))
        return view

    def test_deduplicated_diff_reconstructs_byte_for_byte_including_deletions(self):
        original = self.patch_view()
        expected = deepcopy(original)
        candidate = compact(self.engine, original, {}, self.trial.original)
        self.assertGreater(size(original) - size(candidate), 3000)
        self.assertEqual(original, expected)
        self.assertEqual(original["sources"], candidate["sources"])
        review = candidate["retrieval"]["change_review"]
        rebuilt = ""
        for chunk in review["patch_parts"]:
            if isinstance(chunk, str):
                rebuilt += chunk
            else:
                first, last = chunk["added_lines"]
                lines = candidate["sources"][chunk["source"]]["content"].splitlines(True)
                rebuilt += "".join("+" + line for line in lines[first - 1:last])
        self.assertIn("-def removed(): pass", rebuilt)
        self.assertEqual(rebuilt, original["retrieval"]["change_review"]["modified_patch"])
        self.assertEqual(digest(rebuilt.encode()), review["patch_sha256"])
        tag = candidate["retrieval"]["delivery_compaction"]
        for holder, change in (
                (self.policy["project_workflow"], dict(evidence_review="older")),
                (self.policy["reasoning"], dict(worker={})), (self.task, dict(risk="high")),
                (original["sources"]["app.py"], dict(content="unrelated")),
                (original["retrieval"]["change_review"], dict(truncated=True)),
                (original["retrieval"]["change_review"], dict(patch_sha256="wrong"))):
            with self.subTest(change=change), patch.dict(holder, change):
                self.assertIsNone(compact(self.engine, original, {}, self.trial.original))
        with self.assertRaises(Closed):
            restore(self.engine, expected, {}, self.trial.original, dict(tag, saved_bytes=1))
        restore(self.engine, expected, {}, self.trial.original, tag)
        self.assertEqual(expected, candidate)

    def test_patch_references_resolve_inside_the_delivered_excerpt_or_stay_literal(self):
        body = "".join(f"    x += {i}\n" for i in range(130))
        before = "# α\n" * 8 + "def feature():\n    x = 0\n    return x\n"
        after = before.replace("    return x", body + "    return x")
        raw = "".join(unified_diff(before.splitlines(True), after.splitlines(True), "a/app.py", "b/app.py"))
        patch_text = "diff --git a/app.py b/app.py\n" + raw
        view = self.trial.view()
        view["retrieval"]["change_review"].update(
            modified_patch=patch_text, patch_sha256=digest(patch_text.encode()))
        del view["sources"]["app.py"]
        key = "app.py#L11-L140"
        row = dict(content=body, sha256=digest(after.encode()), excerpt=dict(start=11, end=140, total_lines=141))
        view["sources"][key] = row
        candidate = compact(self.engine, view, {}, {})
        review = candidate["retrieval"]["change_review"]
        self.assertIn(dict(source=key, added_lines=[11, 140]), review["patch_parts"])
        self.assertIn("return x", review["patch_parts"][-1])
        for change in (dict(content=body.replace("x += 5\n", "x -= 5\n")),
                       dict(content=body[:-1]), dict(content=body[:-10]), dict(omitted=True), dict(truncated=True)):
            with self.subTest(change=tuple(change)), patch.dict(row, change):
                self.assertIsNone(compact(self.engine, view, {}, {}))

    def test_an_authored_copy_in_a_supplement_never_counts_as_the_generated_adapter(self):
        self.append("c")
        extra = self.frozen["edits"][-1]
        extra["content"] = self.trial.original[self.primary]["content"] + extra["content"]
        self.frozen["hash"] = fingerprint(self.frozen["edits"])
        self.trial.original[extra["path"]] = fixtures.source(extra["content"])
        self.observe(self.trial.view())
        request_extension(self.policy, self.task, "exercise the unresolved evidence", ["AC-1"])
        view = self.trial.view("tester")
        self.assertEqual(view["sources"][extra["path"]]["content"], extra["content"])

    def test_review_reopens_only_one_owner_named_import_and_pending_request_replays(self):
        original = self.patch_view()
        self.engine.goal = dict(objective="Reuse usage_report")
        self.policy["limits"].update(context_files=24, context_bytes=100000, model_calls=24)
        self.trial.trial.ledger(1000000)
        path = "usage.py"
        calls = []

        def context(head, paths, limit):
            calls.append((head, paths, limit))
            return {path: fixtures.source("def usage_report(): pass\n")}

        self.engine.repo.context = context

        def send(role):
            view = dict(deepcopy(original), phase=role)
            protect_delivery(self.engine, view, {}, original_sources=original["sources"])
            return view

        for role in ("reviewer", "architect_accept"):
            view = send(role)
            self.assertIn(path, view["sources"])
            self.assertEqual(calls[-1], (self.task["head"], [path], 8000))
            pending = dict(kind="model", request=dict(payload=view))
            with patch.dict(self.engine.state, pending=pending):
                self.assertEqual(send(role), view)
            for holder, change in ((self.policy, dict(protected_paths=[path])),
                                   (self.policy["limits"], dict(context_files=2)),
                                   (self.task, dict(requested_files=["fresh.py"])),
                                   (self.policy["project_workflow"], dict(evidence_review="older"))):
                with patch.dict(holder, change):
                    self.assertNotIn(path, send(role)["sources"])
