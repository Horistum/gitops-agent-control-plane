"""Measure repeat reads while pinning authored checks, revisions and explicit lookups."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from control_plane_core import context_checkpoint, fingerprint

from agent_runtime.context import context_revision
from agent_runtime.io import canonical, digest
from agent_runtime.project_checks import add_contract, assemble, request_extension
from agent_runtime.project_compaction import compact
from agent_runtime.project_context import reserve_request
from agent_runtime.project_focus import focus_sources
from agent_runtime.reasoning import provider_request
import test_project_delivery_reserve as fixtures


def source(text):
    return dict(content=text, sha256=digest(text.encode()))


class RepeatReads(TestCase):
    def setUp(self):
        trial = self.trial = fixtures.DeliveryFloor()
        self.addCleanup(trial.doCleanups)
        trial.setUp()
        self.engine, self.task, self.state = trial.engine, trial.task, trial.state
        self.policy = trial.engine.policy
        self.policy["project_workflow"].update(quality_control="v2", delivery_economy="v1")
        self.state["policy_hash"] = fingerprint(self.policy)
        self.task.pop("supplement")
        self.task.pop("frozen_tests")
        self.task.update(repairs=0, spec_hash="spec", phase="reviewer", context_rounds=0)
        criteria = self.state["goal"]["items"][0]["acceptance"]
        criteria.append(dict(id="AC-2", kind="compatibility", text="Keep the old command"))
        trial.before = (
            "import json\n\ndef unrelated():\n    options = {\n" +
            "".join(f"        'option-{i}': {i},\n" for i in range(400)) +
            "    }\n    return options\n\n"
            "def validate():\n    return 2\n\n"
            "def dispatch(op):\n"
            "    if op == 'other':\n        return unrelated()\n"
            "    if op == 'history':\n        return 1\n"
            "    return None\n")
        trial.after = trial.before.replace("return 1", "return validate()")
        body = (
            "import unittest\nfrom app import dispatch\n\n"
            "class Tests(unittest.TestCase):\n"
            "    def test_feature(self):\n        self.assertEqual(dispatch('history'), 2)\n\n"
            "    def test_preserve(self):\n" +
            "".join(f"        self.assertEqual(dispatch('other')['option-{i}'], {i})\n" for i in range(115)) +
            "\ndef check_unknown(case, variant):\n    case.assertIsNone(dispatch('unknown'))\n")
        primary = assemble(self.policy, self.task, criteria, dict(
            edits=[dict(path=trial.path, content=body, delete=False, expected_sha256="")],
            bindings=[dict(test_id="test_primary.Tests:test_feature", mode="new_behavior", criterion_id="AC-1"),
                      dict(test_id="test_primary.Tests:test_preserve", mode="regression", criterion_id="AC-2")],
            probes=[dict(criterion_id="AC-1", kind="boundary", helper="check_unknown", base_failures=[])]))
        primary["hash"] = fingerprint(primary["edits"])
        self.original = {"app.py": source(trial.after), trial.path: source(primary["edits"][0]["content"])}
        proof = dict(base=self.task["base"], spec_hash="spec")
        self.task.update(frozen_tests=primary, acceptance=dict(passed=True), obligations=dict(passed=True),
                         candidate_evidence=dict(proof, head=self.task["head"], passed=True),
                         independent_baseline=dict(proof, head="original-with-tests"), memory={})
        self.read = context_checkpoint({}, revision=context_revision(self.task, self.state["policy_hash"]),
                                       phase="reviewer", summary="old opinion", sources=self.original,
                                       requests={}, facts={})

    def view(self, role="reviewer", *, focus=True):
        review = dict(base=self.task["base"], head=self.task["head"], changed=list(self.original),
                      modified_originals=["app.py"], truncated=False,
                      modified_patch="-        return 1\n+        return validate()")
        payload = dict(phase=role, goal=self.state["goal"], sources=deepcopy(self.original),
                       retrieval=dict(context_followups_remaining=5, change_review=review))
        add_contract(self.state, payload)
        if focus:
            focus_sources(self.engine, payload)
        return payload

    def visible(self, payload):
        """Check every excerpt against the original blob before counting savings."""
        chunks = []
        for query, row in payload["sources"].items():
            if "excerpt" in row:
                full = self.original[query.rsplit("#L", 1)[0]]
                self.assertEqual(full["sha256"], row["sha256"])
                lines = full["content"].splitlines(True)
                start, end = row["excerpt"]["start"], row["excerpt"]["end"]
                self.assertEqual(row["content"], "".join(lines[start - 1:end]))
                self.assertLessEqual(end - start + 1, 400)
            chunks.append(row["content"])
        return "".join(chunks)

    def test_primary_review_is_full_followup_saves_real_request_bytes_without_losing_checks(self):
        self.assertEqual(self.view()["sources"], self.original)
        self.task["memory"]["reviewer"] = self.read
        self.task.update(context_rounds=1, requested_files=["service.py"])
        self.original["service.py"] = source("def user_requested(): pass\n")
        before = fingerprint(self.state)
        for role in ("reviewer", "architect_accept"):
            with self.subTest(role=role):
                full = self.view(role, focus=False)
                focused = self.view(role)
                self.assertEqual(focused, self.view(role))
                text = self.visible(focused)
                for fragment in ("return unrelated()", "def validate()", "return validate()", "test_feature",
                                 "test_preserve", "['option-89']", "case.assertIsNone", "_run_probe(check_unknown",
                                 "user_requested"):
                    self.assertIn(fragment, text)
                self.assertNotIn("'option-399'", text)
                self.assertNotIn("old opinion", str(focused))
                self.assertIn("frozen_excerpts", focused["retrieval"])
                self.assertEqual(focused["retrieval"]["independent_checks"], full["retrieval"]["independent_checks"])
                self.assertEqual(focused["retrieval"]["change_review"]["modified_patch"],
                                 full["retrieval"]["change_review"]["modified_patch"])
                raw, small = [len(canonical(provider_request(p))) for p in (full, focused)]
                self.assertGreater(raw - small, 9000)
                self.assertLess(small, raw * .75)
        self.assertEqual(fingerprint(self.state), before)

    def test_supplement_limits_only_ordinary_unrelated_regressions_and_quotes_the_same_sources(self):
        self.task["memory"]["reviewer"] = self.read
        request_extension(self.policy, self.task, "exercise unknown status", ["AC-1"])
        self.task["supplement"]["unfixed_head"] = self.task["head"]
        self.task.update(head="c" * 40, repairs=1, phase="tester")
        view = self.view("tester")
        text = self.visible(view)
        self.assertIn("test_feature", text)
        self.assertIn("case.assertIsNone", text)
        self.assertIn("_run_probe(check_unknown", text)
        self.assertNotIn("test_preserve", text)
        index = view["retrieval"]["frozen_excerpts"]["omitted_lines"]
        self.assertEqual(index[self.trial.path][0][2], "test_primary.Tests:test_preserve")
        floor = reserve_request(self.state, "tester")["input"]
        self.assertEqual(floor["sources"], {q: r for q, r in view["sources"].items() if q.startswith("tests/")})
        self.assertEqual(floor["retrieval"]["frozen_excerpts"], view["retrieval"]["frozen_excerpts"])
        for override in (dict(criteria=["AC-1", "AC-2"]), dict(reason="inspect test_preserve")):
            with patch.dict(self.task["supplement"], override):
                self.assertIn("test_preserve", self.visible(self.view("tester")))

    def test_repair_needs_bound_proof_and_never_skips_the_new_module(self):
        self.task["memory"]["reviewer"] = self.read
        second = source("def check_revision(case, variant): pass\n")
        extra = self.policy["test_paths"][1]
        self.original[extra] = second
        tests = self.task["frozen_tests"]
        tests["edits"].append(dict(path=extra, content=second["content"]))
        tests["hash"] = fingerprint(tests["edits"])
        proof = dict(test_hash=tests["hash"], unfixed_head=self.task["head"], failed=["revision"], receipt="receipt")
        self.task.update(head="d" * 40, repairs=1, repair_proof=proof)
        self.task["candidate_evidence"]["head"] = self.task["head"]
        focused = self.view()
        self.assertIsNone(compact(self.engine, focused, {}, self.original))
        self.assertEqual(focused["sources"][extra], second)
        self.assertNotIn("'option-399'", self.visible(focused))
        self.assertIn("test_preserve", self.visible(focused))
        for override in (dict(test_hash="unknown"), dict(unfixed_head="stale")):
            with patch.dict(proof, override):
                self.assertEqual(self.view()["sources"], self.original)

    def test_overrides_unsupported_or_stale_views_always_preserve_the_full_read(self):
        self.task["memory"]["reviewer"] = self.read
        self.task.update(context_rounds=1, requested_files=["service.py"])
        for holder, override in (
                (self.policy["project_workflow"], dict(delivery_economy="legacy")),
                (self.policy["reasoning"], dict(kind="command")),
                (self.policy["reasoning"], dict(worker={})),
                (self.task, dict(context=["app.py", self.trial.path])),
                (self.task, dict(requested_files=["app.py#L1-L40", self.trial.path])),
                (self.task, dict(critical=True)), (self.task, dict(candidate_critical_paths=["app.py"])),
                (self.task, dict(risk="high")), (self.read, dict(revision="stale")),
                (self.read["sources"]["app.py"], dict(observed_sha256="partial")),
                (self.task["candidate_evidence"], dict(head="old")),
                (self.task["frozen_tests"], dict(hash="stale")),
                (self.policy["limits"], dict(context_files=2))):
            with self.subTest(change=override), patch.dict(holder, override):
                self.assertEqual(self.view()["sources"], self.original)
        with patch.dict(self.original[self.trial.path], sha256="stale"):
            self.assertEqual(self.view()["sources"][self.trial.path], self.original[self.trial.path])

    def test_only_exact_adapter_bytes_can_be_omitted_even_on_matching_checkpoints(self):
        primary = self.trial.path
        text = self.original[primary]["content"].replace("observed = False", "observed = True")
        self.original[primary] = source(text)
        tests = self.task["frozen_tests"]
        tests["edits"][0]["content"] = text
        tests["hash"] = fingerprint(tests["edits"])
        self.task["memory"]["reviewer"] = context_checkpoint(
            {}, revision=context_revision(self.task, self.state["policy_hash"]), phase="reviewer",
            summary="", sources=self.original, requests={}, facts={})
        self.task.update(context_rounds=1, requested_files=["service.py"])
        self.assertEqual(self.view()["sources"][primary], self.original[primary])
        self.assertEqual(reserve_request(self.state, "architect_accept")["input"]["sources"][primary]["content"], text)
