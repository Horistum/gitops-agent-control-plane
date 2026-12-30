"""Independent controls over disposable Git products using the public command path."""
from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import patch

from agent_runtime import project_checks as checks
from agent_runtime.io import Closed, atomic_json, read_json
from agent_runtime.store import Store
from runtime_fixtures.project_provider import answer
import test_project_cli as fixtures


def profile(case):
    config = read_json(case.profile)
    peer = [*config["reasoning"]["argv"], "--v2"]
    config["reasoning"].update(protocol=2, model="offline-regions", argv=peer, check_argv=peer)
    atomic_json(case.profile, config)


class ProjectChecks(unittest.TestCase):
    def setUp(self):
        case = self.case = fixtures.ProjectTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.isolated_test_peer()
        self.invoke, self.project = case.invoke, case.project
        profile(case)
        self.args = ("run", "Return two", "--keep", "value() still returns an integer.")
        self.observed = []

    def state(self):
        return Store(self.project.root()).state

    def test_command_peer_checks_cost_no_extra_model_turn_and_export(self):
        self.invoke(*self.case.setup, *fixtures.prepare_focused_suite(self.case.product),
                    "--test-file", "tests/test_history_{id}.py")
        out = self.invoke(*self.args, answer="run", expected=2)
        self.assertIn("NEEDS_DECISION", out)
        state = self.state()
        primary, extra = state["policy"]["test_paths"]
        self.assertNotEqual(primary, extra)
        for path in (primary, extra):
            self.assertRegex(path, r"^tests/test_history_[0-9a-f]{12}\.py$")
        self.assertEqual(state["model_calls"], 8)  # Normal medium-risk route + architect context lookup.
        self.assertEqual(state["task"]["repairs"], 0)
        self.assertEqual(len(state["task"]["frozen_tests"]["checks"]), 1)
        self.assertIn("Independent check AC-1 boundary", self.invoke("diff"))
        self.invoke("approve", answer="approve")
        self.invoke("resume")
        self.invoke("export", "checks/result")
        final = self.state()
        self.assertEqual(final["status"], "COMPLETED")
        self.assertEqual(state["model_calls"], final["model_calls"])
        self.assertIn("AgentctlNegativeControls", self.case.git(
            "show", "checks/result:" + state["policy"]["test_paths"][0]))
        self.assertEqual(self.case.git("status", "--porcelain"), "")

    def records(self, *, plan="stored", review_gap=False, propose_bad=False):
        case = self.case
        (case.product / "app.py").write_text("def value(record=None):\n    return 1\n")
        case.git("commit", "-qam", "Historical record reader")
        self.invoke(*case.setup, "--test-pattern", "test_base.py", "--tokens", "320000")
        self.primary = None
        self.review_gap = review_gap
        self.plan = plan
        self.propose_bad = propose_bad
        self.enterContext(patch("agent_runtime.reasoning.Reasoning.execute", side_effect=self.reply))

    def reply(self, payload):
        """Only the project, controller, role contract and test runner are under test."""
        phase = payload["phase"]
        check = payload["retrieval"].get("independent_checks")
        self.observed.append(phase)
        if phase == "developer":
            region, = payload["retrieval"]["editable_regions"]
            # The first draft accepts a boolean as an integer.
            guard = "type(n) is int" if self.observed.count("developer") > 1 else "isinstance(n, int)"
            result = dict(verdict="ready", summary="Validate saved counts", risk="low",
                          requested_files=[], requested_facts=[], requested_searches=[], findings=[],
                          acceptance_evidence=[], replacements=[dict(id=region["id"], delete_file=False,
                          content="    if record is None:\n        return 2\n    n = record.get('n')\n"
                                  f"    return n if {guard} and n >= 0 else None\n")])
        else:
            result = answer(payload, regions=True)
        if check:
            result["data_boundary"] = "stored" if "observed" in check else self.plan
        if phase == "tester":
            edit, = result["edits"]
            source = edit["content"].split("def check_signature")[0]
            if "supplement" in check:
                self.assertIn(check["frozen"], payload["sources"])
                self.assertNotEqual(check["frozen"], edit["path"])
                self.assertIn(edit["path"], payload["goal"]["items"][0]["description"])
                self.primary = payload["sources"][check["frozen"]]["content"]
                source = "from app import value\n"
                result["bindings"] = []
            result["probes"] = []
            for entry in check["required"]:
                kind = entry["kind"]
                result["probes"].append(dict(entry, helper="check_" + kind, base_failures=list(checks.VARIANTS[kind])))
                source += f"\ndef check_{kind}(case, variant):\n"
                if kind == "boundary":
                    source += "    case.assertEqual(value({'n': 0}), 0)\n"
                elif kind == "malformed":
                    source += ("    record = {'missing': {}, 'wrong_type': {'n': '1'}, "
                               "'invalid_value': {'n': -2}}[variant]\n    case.assertIsNone(value(record))\n")
                else:
                    source += "    case.assertIsNone(value({'n': True}))\n"
            if self.propose_bad and self.observed.count("tester") == 1:
                result["probes"].pop()
            edit["content"] = source
        if phase == "reviewer" and self.observed.count("reviewer") == 1 and self.review_gap:
            result["verdict"] = "fix"
            result["findings"] = [dict(kind="testing", severity="medium", description="Check boolean values.")]
            result["acceptance_evidence"][0]["status"] = "gap"
        return dict(result=result, usage=dict(input_tokens=500, output_tokens=100))

    def test_review_gap_generates_new_test_exposes_bug_and_auto_repairs_once(self):
        self.records(review_gap=True)
        out = self.invoke(*self.args, answer="run", expected=2)
        self.assertIn("NEEDS_DECISION", out)
        state = self.state()
        task = state["task"]
        self.assertEqual(task["repairs"], 2)
        self.assertEqual(self.observed.count("tester"), 2)
        self.assertEqual(self.observed.count("developer"), 2)
        self.assertLess(self.observed.index("reviewer"), self.observed.index("tester", self.observed.index("tester")+1))
        self.assertIn("independent_verify", [row["phase"] for row in task["feedback"]])
        self.assertEqual(task["frozen_tests"]["edits"][0]["content"], self.primary)
        self.assertEqual(len(task["frozen_tests"]["edits"]), 2)
        self.assertEqual([r["variant"] for r in task["frozen_tests"]["checks"]],
                         ["boundary", "missing", "wrong_type", "invalid_value", "revision"])
        self.assertEqual(len(task["independent_baseline"]["junit"]["failed_identities"]), 6)
        self.assertEqual(len(task["candidate_evidence"]["junit"]["executed_identities"]), 8)
        self.assertFalse(task.get("merge_sha"))
        self.invoke("approve", answer="approve")
        self.invoke("resume")
        self.assertEqual(self.state()["status"], "COMPLETED")
        self.invoke("export", "release/record")
        self.assertIn("type(n) is int", self.case.git("show", "release/record:app.py"))
        self.assertEqual(len(self.case.git("ls-tree", "-r", "--name-only", "release/record", "tests").splitlines()), 3)

    def test_independent_reviewer_upgrades_data_requirement_without_source_rewrite(self):
        self.records(plan="internal")
        out = self.invoke(*self.args, answer="run", expected=2)
        self.assertIn("NEEDS_DECISION", out)
        self.assertEqual(self.observed.count("developer"), 1)
        self.assertEqual(self.observed.count("tester"), 2)
        self.assertIn("wrong_type", self.invoke("diff"))
        self.assertEqual(len(self.state()["task"]["frozen_tests"]["checks"]), 4)

    def test_incomplete_proposal_autocorrects_and_owner_revision_preserves_frozen_file(self):
        self.records(propose_bad=True)
        out = self.invoke(*self.args, answer="run", expected=2)
        self.assertIn("NEEDS_DECISION", out)
        before = self.state()["task"]
        self.assertEqual(self.observed.count("tester"), 2)
        self.assertEqual(before["repairs"], 1)
        self.invoke("revise", "Boolean counts must be invalid.", answer="revise")
        out = self.invoke("resume", expected=2)
        self.assertIn("NEEDS_DECISION", out)
        task = self.state()["task"]
        self.assertEqual(task["frozen_tests"]["edits"][0], before["frozen_tests"]["edits"][0])
        self.assertEqual(len(task["frozen_tests"]["edits"]), 2)
        self.assertNotEqual(before["head"], task["head"])
        self.assertNotEqual(before["approval_required"], task["approval_required"])


class NegativeControlContract(unittest.TestCase):
    def setUp(self):
        self.policy = {"limits": {"edit_bytes": 100000}, "test_paths": ["test_one.py", "test_two.py"],
                       "project_workflow": {"independent_checks": checks.VERSION}}
        self.criteria = [{"id": "AC-1", "kind": "behavior"}]
        self.task = {"check_boundaries": {"architect": "stored", "tester": "internal"}}
        self.proposal = dict(
            edits=[dict(path="test_one.py", delete=False, expected_sha256="", content=(
                "def check_limit(case, variant):\n    case.assertEqual(value(0), 0)\n"
                "def check_bad(case, variant):\n    case.assertIsNone(value(bad[variant]))\n"))],
            bindings=[dict(test_id="test_one.Primary:test_value", criterion_id="AC-1", mode="new_behavior")],
            probes=[dict(criterion_id="AC-1", kind="boundary", helper="check_limit", base_failures=[]),
                    dict(criterion_id="AC-1", kind="malformed", helper="check_bad", base_failures=["wrong_type"])])

    def assemble(self):
        return checks.assemble(self.policy, self.task, self.criteria, self.proposal)

    def test_variant_modes_are_checked_independently_on_both_revisions(self):
        tests = self.assemble()
        failures = [r["test_id"] for r in tests["bindings"] if r["mode"] == "new_behavior"]
        self.assertEqual(len(failures), 2)
        self.assertTrue(failures[-1].endswith("wrong_type"))
        ids = [r["test_id"] for r in tests["bindings"]]
        base = dict(junit=dict(executed_identities=ids, failed_identities=failures))
        self.task.update(frozen_tests=tests, independent_baseline=base)
        good = dict(passed=True, junit=dict(executed_identities=ids, failed_identities=[]))
        checks.check_observations(self.task, self.criteria, good)
        for changes in (dict(executed_identities=ids[:-1]), dict(skipped_identities=[ids[-1]]),
                        dict(failed_identities=[ids[1]])):
            with self.subTest(changes=changes), self.assertRaises(Closed):
                checks.check_observations(self.task, self.criteria, dict(good, junit=dict(good["junit"], **changes)))
        tested = [r["test_id"] for r in tests["checks"]]
        self.assertTrue(checks.reviewed(self.task, dict(checked_probes=tested)))
        self.assertFalse(checks.reviewed(self.task, dict(checked_probes=tested + tested[:1])))
        self.assertFalse(checks.reviewed(self.task, dict(checked_probes=tested[1:])))
        base["junit"]["failed_identities"] = []
        with self.assertRaises(Closed):
            checks.check_observations(self.task, self.criteria, good)

    def test_missing_noop_aliased_or_untrusted_helpers_do_not_reach_git(self):
        original = deepcopy(self.proposal)
        for change in (
                lambda p: p["probes"].pop(),
                lambda p: p["bindings"].clear(),
                lambda p: p["bindings"][0].update(test_id="other.Valid:test_smuggled"),
                lambda p: p["bindings"].append(p["bindings"][0]),
                lambda p: p["probes"][1].update(helper="check_limit"),
                lambda p: p["probes"][0].update(helper="check_limit()"),
                lambda p: p["probes"][1].update(base_failures=["boundary"]),
                lambda p: p["edits"][0].update(path="test_two.py"),
                lambda p: p["edits"][0].update(content=p["edits"][0]["content"].replace("bad[variant]", "0")),
                lambda p: p["edits"][0].update(content=p["edits"][0]["content"].replace("case.assertIsNone", "print"))):
            self.proposal = deepcopy(original)
            change(self.proposal)
            with self.subTest(change=change), self.assertRaises(Closed):
                self.assemble()

    def test_no_second_supplement_or_replacement_of_authorized_tests(self):
        frozen = self.assemble()
        self.task["frozen_tests"] = frozen
        checks.request_extension(self.policy, self.task, "gap", ["AC-1"])
        with self.assertRaises(Closed):
            checks.request_extension(self.policy, self.task, "again", ["AC-1"])
        with self.assertRaisesRegex(Closed, "current independent"):
            self.assemble()
        self.proposal["edits"][0]["path"] = "test_two.py"
        frozen["edits"][0]["content"] = "changed"
        with self.assertRaisesRegex(Closed, "frozen"):
            self.assemble()

    def test_partial_review_sources_and_oversized_probes_stop_before_dispatch(self):
        tests = self.assemble()
        self.task["frozen_tests"] = tests
        state = dict(policy=self.policy, task=self.task, goal={"items": [{"acceptance": self.criteria}]})
        payload = dict(phase="reviewer", sources={"test_one.py": {"omitted": True}})
        with self.assertRaisesRegex(Closed, "complete frozen tests"):
            checks.add_contract(state, payload)
        payload["sources"]["test_one.py"] = {"content": tests["edits"][0]["content"]}
        checks.add_contract(state, payload)
        self.assertEqual(payload["retrieval"]["independent_checks"]["observed"], tests["checks"])
        self.policy["limits"]["context_bytes"] = 1000
        with self.assertRaisesRegex(Closed, "review context"):
            self.assemble()
