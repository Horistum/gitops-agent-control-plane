"""Reproduce the two duplicated guard requirements reported by a local review."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent_runtime import change_review, project_coordination as coordination
from agent_runtime import project_evidence as evidence
from agent_runtime.io import canonical, Closed
from agent_runtime.project_guard_map import MAX_MAP_BYTES
from agent_runtime.project_mutations import select
from test_project_mutations import Blobs


def finding(text):
    return dict(kind="testing", severity="medium", description=text)


def guard(line, number):
    return dict(path="agent_runtime/project.py", line=line, target=f"{number:064x}",
                receipt=f"{number + 10:064x}", status="survived", failed=[])


def pending():
    return dict(frozen_tests=dict(bindings=[], checks=[]), guard_checks=[guard(310, 1), guard(315, 2)])


def review():
    return dict(verdict="fix", summary="Two independent checks survived removal.", findings=[
        finding("AC-1: The digest-format guard at agent_runtime/project.py:310 survived removal. "
                "Use matching malformed hashes."),
        finding("AC-1: The effect-kind guard at agent_runtime/project.py:315 survived removal. "
                "Retain balanced zero reservations.")],
        acceptance_evidence=[dict(status="gap", criterion_id="AC-1", evidence="Use public CLI checks.")],
        guard_assessments=[
            dict(id="G1", status="gap", test_id="", reason="Check pending and consumed hashes."),
            dict(id="G2", status="gap", test_id="", reason="Check printable malformed kinds.")])


class ReviewBindings(unittest.TestCase):
    def cases(self, task, raw):
        return coordination.obligations(evidence.review(task, raw, batch=True), "reviewer")

    def test_two_sites_keep_both_reasons_but_require_two_not_four_test_identities(self):
        raw = review()
        answer = evidence.review(pending(), raw, batch=True)
        self.assertEqual(raw, review())
        self.assertEqual(len(answer["findings"]), 4)  # preserve the complete review
        cases = coordination.obligations(answer, "reviewer")
        self.assertEqual(len(cases), 2)
        for i, case in enumerate(cases):
            self.assertEqual(case["description"], raw["findings"][i]["description"])
            self.assertIn(raw["guard_assessments"][i]["reason"], case["guard_evidence"])
            self.assertEqual(case["gap_evidence"], "Use public CLI checks.")
            self.assertNotIn(answer["guard_repairs"][i]["receipt"], str(case))
        supplement = dict(criteria=["AC-1"])
        coordination.attach(supplement, cases)
        methods = [dict(criterion_id="AC-1", test_id=name) for name in ("extra.C:a", "extra.C:b")]
        proposal = dict(coverage_links=[dict(id=c["id"], test=m["test_id"]) for c, m in zip(cases, methods)])
        task = dict(supplement=supplement)
        self.assertEqual(len(coordination.link_cases(task, proposal, [], methods)), 2)
        proposal["coverage_links"][1]["test"] = methods[0]["test_id"]
        with self.assertRaises(Closed):
            coordination.link_cases(task, proposal, [], methods)
        for key in ("target", "receipt"):
            changed = deepcopy(answer)
            changed["guard_repairs"][0][key] = "f"*64
            self.assertEqual(len(coordination.obligations(changed, "reviewer")), 3)

        changed = deepcopy(answer)
        changed["findings"][0]["description"] = "Unrelated finding."
        self.assertEqual(len(coordination.obligations(changed, "reviewer")), 3)

    def test_blind_combined_review_keeps_each_original_and_its_own_guard(self):
        task = pending()
        task.update(head="a", base="b", attempt=1, spec_hash="c", role_results={})
        task["frozen_tests"]["edits"] = [dict(path="first.py")]
        policy = dict(project_workflow=dict(coordinated_review="v1", independent_checks="unittest/v1"),
                      test_paths=["first.py", "second.py"], limits={"repairs": 2})
        engine = SimpleNamespace(policy=policy, task=task, state=dict(policy=policy, task=task),
                                 store=SimpleNamespace(last_effect_id="e"))
        first = evidence.review(task, review(), batch=True)
        with patch.object(coordination, "_affordable", return_value=True), \
                patch.object(coordination, "downstream_roles", return_value=["architect_accept"]):
            self.assertTrue(coordination.collect(engine, "reviewer", first))
        second = dict(verdict="fix", summary="Additional tests", findings=[finding("Separate nested field.")],
                      acceptance_evidence=[])
        merged = coordination.combine(task, "architect_accept", second)
        self.assertEqual(len(merged["findings"]), 5)
        self.assertEqual(len(merged["guard_repairs"]), 2)
        cases = coordination.obligations(merged, "architect_accept")
        self.assertEqual([case["role"] for case in cases], ["reviewer", "reviewer", "architect_accept"])
        self.assertNotIn("guard_evidence", cases[-1])

    def test_no_guessing_from_broad_locations_or_unrelated_results(self):
        for text in ("agent_runtime/project.py:3100 survived removal.",
                     "other/agent_runtime/project.py:310 survived removal.",
                     "agent_runtime/project.py:310 survived removal. See helper.py:42",
                     "agent_runtime/project.py:310 needs a different assertion.",
                     "[G1] and [G2] need separate cases."):
            raw = review()
            raw["findings"][0] = finding(text)
            self.assertEqual(len(self.cases(pending(), raw)), 3, text)
        for update in (dict(severity="critical"), dict(severity="high"), dict(kind="correctness")):
            raw = review()
            raw["findings"][0].update(update)
            self.assertEqual(len(self.cases(pending(), raw)), 3)
        task = pending()
        task["guard_checks"][0]["status"] = "inconclusive"
        self.assertEqual(len(self.cases(task, review())), 3)
        raw = review()
        raw["findings"].append(finding("agent_runtime/project.py:310 survived removal. Also check a caller."))
        self.assertEqual(len(self.cases(pending(), raw)), 4)

    def test_ambiguous_line_needs_explicit_guard_ids_and_distinct_callers(self):
        task = pending()
        task["guard_checks"][1].update(line=310, call_line=411)
        self.assertEqual(len(self.cases(task, review())), 4)
        raw = review()
        raw["findings"] = [finding("[G2] Bad caller."), finding("[G1] Missing argument.")]
        cases = self.cases(task, raw)
        self.assertEqual(len(cases), 2)
        self.assertIn("call line 411", cases[0]["guard_evidence"])
        self.assertNotIn("call line", cases[1]["guard_evidence"])

    def test_one_bound_review_cannot_downgrade_the_other(self):
        first = evidence.review(pending(), review(), batch=True)
        second = deepcopy(first)
        second["findings"] = [dict(first["findings"][0], severity="high")]
        second.pop("guard_links")
        cases = coordination._cases([("reviewer", first), ("architect_accept", second)])
        self.assertEqual([row["severity"] for row in cases], ["medium", "medium", "high"])
        old = dict(findings=[finding("Do this")], acceptance_evidence=[])
        severe = dict(old, findings=[dict(old["findings"][0], severity="high")])
        self.assertEqual(len(coordination._cases([("reviewer", old), ("architect_accept", severe)])), 2)

    def test_only_the_same_measured_difference_can_join_independent_directions(self):
        task = pending()
        task["guard_checks"][0]["counterexamples"] = ["Publish after the first check."]
        first = evidence.review(task, review(), batch=True)
        raw = review()
        raw["findings"][0] = finding("[G1] Check both late arrivals.")
        raw["guard_assessments"][0]["reason"] = "Do not forget the valid late control."
        second = evidence.review(task, raw, batch=True)

        def cases():
            return coordination._cases([("reviewer", first), ("architect_accept", second)])

        paired, other = cases()
        self.assertIn("matching malformed hashes", paired["description"])
        self.assertIn("Publish after", paired["guard_evidence"])
        extra, = paired["also_cover"]
        self.assertIn("both late arrivals", extra["description"])
        self.assertIn("valid late control", extra["guard_evidence"])
        self.assertNotIn("also_cover", other)
        self.assertNotIn(task["guard_checks"][0]["receipt"], str(cases()))
        # A ready reviewer lists no missing AC. The architect disputes the
        # same behavior explicitly. It still needs only one new method.
        with patch.dict(first, acceptance_evidence=[]):
            rows = coordination._cases([("reviewer", first), ("architect_accept", second)],
                                       acceptance=[dict(id="AC-1", kind="behavior")])
            self.assertEqual(len([r for r in rows if r.get("also_cover")]), 1)
        with patch.dict(second["acceptance_evidence"][0], criterion_id="AC-2"):
            self.assertEqual(len(cases()), 4)
        for field in ("binding", "target", "receipt"):
            with patch.dict(second["witness_links"][0], {field: "f"*64}):
                self.assertEqual(len(cases()), 3)
        # A nearby description or shared line alone never folds issues.
        del task["guard_checks"][0]["counterexamples"]
        first = evidence.review(task, review(), batch=True)
        second = evidence.review(task, raw, batch=True)
        self.assertEqual(len(cases()), 3)


SOURCE = b'''def inspect(row):
    if row["kind"] != "model" and "dispatch" in row:
        raise ValueError("untrusted details")
    for field in ("task", "memory", "retrieval"):
        if field in row and not isinstance(row[field], dict):
            raise ValueError("invalid")
    if row.get("count") == 0 or row.get("metadata") == [] or row.get("valid") is None:
        raise ValueError("invalid")
'''


class Navigation(unittest.TestCase):
    def test_map_covers_more_than_mutations_and_preserves_exact_trials(self):
        paths = {}
        repo = Blobs({"a.py": SOURCE, "tests/x.py": SOURCE})
        args = repo, "base", "head", ["a.py", "tests/x.py"]
        opts = dict(autonomous=True, isolate_fields=True, tracked=[])
        actual = select(*args, navigation=paths, **opts)
        self.assertEqual(repo.reads, [("head", "a.py"), ("base", "a.py")])
        self.assertEqual(actual, select(*args, **opts))
        self.assertEqual(paths, {"a.py": [[2, 1, "kind", "dispatch"], [5, 1, "task", "memory", "retrieval"],
                                         [7, 3, "count", "metadata", "valid"]]})
        self.assertNotIn(5, [row["line"] for row in actual])
        self.assertNotIn("untrusted details", str(paths))
        self.assertEqual(actual[0]["path"], "a.py")

    def test_map_is_bounded_and_excludes_unchanged_or_unparseable_code(self):
        paths = {}
        many = b"".join(SOURCE.replace(b"dispatch", f"key_{i}".encode()) for i in range(72))
        repo = Blobs({"a.py": many, "b.py": b"if$$", "c.py": b"# shift\n" + SOURCE}, {"c.py": SOURCE})
        select(repo, "base", "head", list(repo.data["head"]), navigation=paths)
        self.assertEqual(set(paths), {"a.py"})
        self.assertLessEqual(len(canonical(paths)), MAX_MAP_BYTES)
        self.assertGreater(len(paths["a.py"]), 3)

    def test_only_the_first_coordinated_test_packet_exposes_paths(self):
        workflow = dict(coordinated_review="v1", autonomous_repair="v1")
        policy = dict(project_workflow=workflow, allowed_paths=["a.py"], protected_paths=[], test_paths=[])
        task = dict(base="base", head="head", working_set=["a.py"])
        engine = SimpleNamespace(policy=policy, task=task, repo=Blobs({"a.py": SOURCE}))

        def packet(phase="tester"):
            payload = dict(phase=phase, retrieval={})
            with patch.object(change_review, "_change_evidence", return_value={}), \
                    patch.object(change_review, "needs_regression", return_value=False):
                change_review.add_review_context(engine, payload)
            return payload["retrieval"]
        self.assertTrue(packet()["validation_paths"])
        self.assertNotIn("validation_paths", packet("reviewer"))
        with patch.dict(workflow, coordinated_review="off"):
            self.assertNotIn("validation_paths", packet())
        for fields in (dict(context_rounds=1), dict(test_correction=True), dict(supplement={"cases": []})):
            with patch.dict(task, fields):
                self.assertNotIn("validation_paths", packet())
