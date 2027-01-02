"""Measure repeat reads on the same Git head without transferring a verdict."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from control_plane_core import fingerprint

from agent_runtime.io import canonical
from agent_runtime.project_checks import request_extension
from agent_runtime.project_compaction import compact, restore
from agent_runtime.project_context import protect_delivery
from agent_runtime.project_context_report import _row
from agent_runtime.project_coordination import _checkpoint
from agent_runtime.project_focus import focus_sources
from agent_runtime.project_navigation import named_dependency
from agent_runtime.reasoning import provider_request
import test_project_incremental_review as fixtures


class SameHead(TestCase):
    def setUp(self):
        self.trial("sibling")

    def trial(self, sibling):
        trial = self.t = fixtures.IncrementalReview()
        self.addCleanup(trial.doCleanups)
        trial.sibling = sibling
        trial.setUp()
        self.task = trial.task
        self.visible = trial.fixture.trial.visible

    def observe(self, previous):
        t = self.t
        t.engine.store.effect("model", previous, lambda _: dict(usage={}, result={"summary": "private verdict"}))
        self.task["review_checkpoint"] = _checkpoint(t.engine)
        t.fixture.observe(previous)
        self.task["turn"] += 1
        self.task["phase"] = "architect_accept"

    def return_for_tests(self):
        self.task.update(phase="tester", test_repairs=1)
        request_extension(self.t.policy, self.task, "Exercise malformed inputs", ["AC-1"])
        self.task["supplement"]["cases"] = [
            dict(id="Q1", kind="testing", severity="medium", description="Check this input")]
        for key in ("acceptance", "obligations", "candidate_evidence"):
            del self.task[key]

    def view(self):
        t = self.t
        view = t.fixture.trial.view(self.task["phase"], focus=False)
        view["retrieval"]["change_review"] = deepcopy(t.review)
        focus_sources(t.engine, view)
        return view

    def delivery(self):
        data = self.view()
        protect_delivery(self.t.engine, data, {}, original_sources=self.t.original)
        return data

    def check_reduction(self):
        t = self.t
        before = fingerprint(t.state)
        raw, short = self.view(), self.delivery()
        self.assertIn("unused-50", self.visible(raw))
        contents = self.visible(short)
        self.assertNotIn("unused-50", contents)
        self.assertNotIn("normalize(value, 50)", contents)
        for text in ("if op == 'sibling'", "return validate(value)", "def validate", "def check_environment",
                     "'--keep'", "'--limit', type=validate", "test_preserve", "case.assertIsNone"):
            self.assertIn(text, contents)
        self.assertEqual(short["retrieval"]["independent_checks"], raw["retrieval"]["independent_checks"])
        review = short["retrieval"]["change_review"]
        self.assertEqual(review["incremental"], dict(same_head=True, paths=["app.py"]))
        request = dict(payload=dict(short, task={}), epoch=1, attempt=1)
        observation = _row(request, {}, "pending", {})
        self.assertEqual(observation["incremental_paths"], 1)
        self.assertEqual(review["modified_patch"], t.review["modified_patch"])
        for path, row in raw["sources"].items():
            if path.startswith("tests/"):
                self.assertEqual(short["sources"][path], row)
        self.assertNotIn("private verdict", str(short))
        self.assertNotIn("old opinion", str(short))
        self.assertEqual(fingerprint(t.state), before)
        with patch.dict(t.state, pending=dict(kind="model", request=dict(payload=short))):
            self.assertEqual(self.delivery(), short)
        self.assertGreater(len(canonical(provider_request(raw))) - len(canonical(provider_request(short))), 8000)

    def test_blind_acceptor_and_coverage_retry_keep_changed_code_and_all_assertions(self):
        self.observe(self.t.view())
        self.check_reduction()
        self.return_for_tests()
        self.check_reduction()

    def test_existing_pending_optional_reduction_replays_the_original_full_arms(self):
        self.observe(self.t.view())
        self.return_for_tests()
        raw = self.view()
        raw["retrieval"]["inventory"] = ["other.py"] * 100
        old = compact(self.t.engine, raw, {}, self.t.original, same_head=False)
        restore(self.t.engine, raw, {}, self.t.original, old["retrieval"]["delivery_compaction"])
        self.assertEqual(old, raw)
        self.assertIn("unused-50", self.visible(raw))

    def test_after_a_test_append_the_exact_incremental_read_is_rechecked(self):
        t = self.t
        t.append(t.view(), "c")
        previous = t.view()
        protect_delivery(t.engine, previous, {}, original_sources=t.original)
        self.assertIn("added_test", previous["retrieval"]["change_review"]["incremental"])
        self.observe(previous)
        self.check_reduction()

    def test_post_append_review_respects_owner_criteria_and_earlier_regressions(self):
        self.t.engine.goal["items"][0]["acceptance"][1]["text"] = "Preserve the sibling command"
        for case in ("owner", "primary"):
            if case == "primary":
                self.trial("other")
            t = self.t
            t.append(t.view(), "c")
            view = t.view()
            protect_delivery(t.engine, view, {}, original_sources=t.original)
            self.assertNotIn("incremental", view["retrieval"]["change_review"])
            self.assertIn("unused-50", self.visible(view))
            self.assertIn("normalize(value, 50)", self.visible(view))

    def test_command_names_are_distinct_from_unrelated_fixture_identifiers(self):
        before = fixtures.module().replace("'other'", "'init'")
        after = before.replace("type=int)\n", "type=validate)\n")
        hunks = fixtures.line_hunks("x.py", before, after)
        for sample in ("cli.parse_args(['init'])", "Preserve init", "['--unused-50=x']"):
            self.assertEqual(fixtures._windows(after, hunks, targeted=True, appended_test=sample), [])
        self.assertTrue(fixtures._windows(after, hunks, targeted=True, appended_test="def __init__(self): pass"))

    def test_supplement_reopens_one_owner_named_git_dependency_only_from_exact_review(self):
        t = self.t
        repo = t.engine.repo
        t.engine.goal["objective"] += " Reuse usage_report."
        original = repo.read(t.task["base"], "app.py")
        before = "from .report import usage_report\n" + original.decode()
        after = "from .report import usage_report\n" + t.original["app.py"]["content"]
        helper = "report.py"
        api = "def usage_report():\n    return 'current API'\n"
        base = repo.commit(t.task["base"], [fixtures.edit("app.py", before, original), fixtures.edit(helper, api)],
                           "owner API", allowed=["app.py", helper], protected=[])
        head = repo.commit(base, [fixtures.edit("app.py", after, before.encode()), *t.fixture.frozen["edits"]],
                           "work", allowed=["app.py", t.fixture.primary], protected=[])
        t.task.update(base=base, head=head)
        t.refresh()
        previous = t.view()
        previous["sources"].update(repo.context(head, [helper], 8000))
        self.observe(previous)
        self.return_for_tests()
        visible = self.delivery()
        self.assertEqual(visible["sources"][helper]["content"], api)
        self.assertNotIn("unused-50", self.visible(visible))
        with patch.dict(t.state, pending=dict(kind="model", request=dict(payload=visible))):
            self.assertEqual(self.delivery(), visible)

        # Optional data never displaces a test, explicit read or owner pin.
        raw = self.view()
        limits = t.policy["limits"]
        current = sum(len(v["content"].encode()) for v in raw["sources"].values())
        for obj, change in [(limits, dict(context_bytes=current + 1)),
                            (limits, dict(context_files=len(raw["sources"]))),
                            (t.task, dict(requested_files=["other.py"])),
                            (t.policy, dict(protected_paths=[helper])),
                            (t.task["review_checkpoint"], dict(head=base)),
                            (t.task["memory"]["reviewer"]["sources"][helper], dict(observed_sha256="wrong"))]:
            with self.subTest(change=change), patch.dict(obj, change):
                self.assertEqual(named_dependency(t.engine, raw, import_sources=t.original), {})
        self.assertEqual(named_dependency(t.engine, visible, import_sources=t.original), {})

    def test_either_role_reopens_wide_view_without_exact_proof_or_with_explicit_reads(self):
        self.observe(self.t.view())
        for role in ("architect_accept", "tester"):
            if role == "tester":
                self.return_for_tests()
                specific = [(self.task["supplement"], dict(unfixed_head=self.task["head"])),
                            (self.task["supplement"], dict(cases=[dict(id="Q1", kind="correctness")])),
                            (self.task["supplement"], dict(cases=[dict(id="Q1", kind="testing", description="Check --unused-50")]))]
            else:
                specific = [(self.task["acceptance"], dict(candidate_receipt_hash="stale"))]
            for obj, change in [
                    (self.task, dict(context=["app.py"])),
                    (self.task, dict(requested_files=["app.py#L1-L5"])),
                    (self.task, dict(critical=True)),
                    (self.task["review_checkpoint"], dict(frozen_hash="stale")),
                    (self.task["review_checkpoint"], dict(reviewer_effect="lost")),
                    (self.task["memory"]["reviewer"]["sources"]["app.py"], dict(observed_sha256="wrong")),
                    (self.t.policy["reasoning"], dict(worker={})),
                    *specific]:
                with self.subTest(role=role, change=change), patch.dict(obj, change):
                    data = self.delivery()
                    self.assertNotIn("incremental", data["retrieval"]["change_review"])
                    self.assertIn("unused-50", self.visible(data))


class EvidenceReferences(TestCase):
    def example(self, role):
        from agent_runtime.context import role_view
        from agent_runtime.prompts import PROJECT_PROFILE

        ids = [f"test_validation_9f8c5a114612.AgentctlNegativeControls:test_{i}_malformed_request" for i in range(16)]
        failed = ids + ["manual.Test:test_reject"]
        errors = {name: "P1 and B1 are literal here. " + name for name in failed}
        task = dict(independent_baseline=dict(junit=dict(failed_identities=failed, details=errors)))
        checks = dict(coordinated_review="v1", evidence_review="v1", delivery_economy="v1", quality_control="v2")
        if role == "tester":
            checks.update(supplement="Reject unsupported requests", required=[])
            task.update(proposed_tests=dict(edits=[], bindings=[
                dict(test_id=name, mode="new_behavior", criterion_id="AC-1") for name in ids]))
        else:
            checks.update(observed=[dict(test_id=name, ref=f"P{i}") for i, name in enumerate(ids, 1)],
                          reproduced=dict(failed=ids[:8]), earlier_reproductions=[dict(failed=ids[-8:])])
        return dict(phase=role, task=role_view(task, role),
                    retrieval=dict(codex_profile=PROJECT_PROFILE, independent_checks=checks))

    def test_only_exact_ids_in_observations_become_refs_and_all_diagnostics_round_trip(self):
        for role in ("tester", "architect_accept", "reviewer"):
            raw = self.example(role)
            saved = deepcopy(raw)
            wire = provider_request(raw)
            result = deepcopy(wire["input"])
            self.assertEqual(raw, saved)
            self.assertEqual(provider_request(raw), wire)
            task = result["task"]
            checks = result["retrieval"]["independent_checks"]
            self.assertIn("test_refs", checks)
            del checks["test_refs"]
            if role == "tester":
                refs = {r.pop("ref"): r["test_id"] for r in task["proposed_tests"]["bindings"]["sample"]}
            else:
                refs = {r["ref"]: r["test_id"] for r in checks["observed"]}
                for row in [checks["reproduced"], *checks["earlier_reproductions"]]:
                    row["failed"] = [refs[test] for test in row["failed"]]
            junit = task["independent_baseline"]["junit"]
            ids = junit["failed_identities"]["sample"]
            ids[:] = [refs.get(name, name) for name in ids]
            for row in junit["details"]["sample"]:
                row["id"] = refs.get(row["id"], row["id"])
            self.assertEqual(result, saved)
            self.assertGreater(len(canonical(saved)) - len(canonical(wire["input"])), 1000)

    def test_no_aliases_on_legacy_requests_unresolved_names_or_conflicting_samples(self):
        from agent_runtime.project_efficiency import prompt_view
        data = self.example("reviewer")
        retrieval = data["retrieval"]
        junit = data["task"]["independent_baseline"]["junit"]
        for obj, change in [(retrieval, dict(codex_profile=None)),
                            (retrieval["independent_checks"], dict(coordinated_review=None)),
                            (retrieval["independent_checks"], dict(observed=[])),
                            (junit["failed_identities"], dict(sample=["P2"])),
                            (junit["details"], dict(sample=[dict(id="P1")]))]:
            with self.subTest(change=change), patch.dict(obj, change):
                self.assertEqual(prompt_view(data), data)
