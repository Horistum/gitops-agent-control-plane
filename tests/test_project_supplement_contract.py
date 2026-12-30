"""One focused tester request per review gap, bound to actual runner identities."""
from copy import deepcopy
from types import SimpleNamespace
import unittest

from agent_runtime import project_checks as checks
from agent_runtime.context import role_view
from agent_runtime.io import Closed
from agent_runtime.project_focus import focus_sources
from agent_runtime.reasoning import provider_request
from agent_runtime.recovery import pending_model_frame
from agent_runtime.roles import _reuse_frozen
from control_plane_core import fingerprint
from control_plane_core.schema import validate_instance


class SupplementContract(unittest.TestCase):
    def setUp(self):
        self.policy = {"limits": {"edit_bytes": 100000, "repairs": 2},
                       "test_paths": ["tests/test_original.py", "tests/test_extra.py"],
                       "project_workflow": {"independent_checks": checks.VERSION,
                                            "architect_consultation": "v1"}}
        self.criteria = [{"id": "AC-1", "kind": "behavior"}, {"id": "AC-2", "kind": "compatibility"}]
        self.item = dict(acceptance=self.criteria, description=(
            "Keep references to tests/test_original.py in this authored objective.\n"
            "Independent tests use unittest. Write tests/test_original.py. Bind test_original.Case:test_name."))
        self.goal = dict(items=[self.item])
        self.task = {"head": "b" * 40, "repairs": 0}
        self.engine = SimpleNamespace(policy=self.policy, task=self.task, item=lambda: self.item)
        self.freeze("stored")

    def freeze(self, boundary):
        self.task["check_boundaries"] = {"architect": boundary}
        probes = []
        source = ""
        for _, kind in sorted(checks.requirements(self.task, self.criteria)):
            probes.append(dict(criterion_id="AC-1", kind=kind, helper="check_" + kind, base_failures=[]))
            source += f"def check_{kind}(case, variant):\n    case.assertIsNone(read(cases[variant]))\n"
        proposal = {"edits": [dict(path="tests/test_original.py", delete=False, expected_sha256="", content=source)],
                    "bindings": [dict(criterion_id="AC-1", test_id="test_original.Case:test_change",
                                      mode="new_behavior")], "probes": probes}
        self.task["frozen_tests"] = checks.assemble(self.policy, self.task, self.criteria, proposal)

    def route(self, *kinds):
        findings = [dict(kind=kind, description=f"Untrusted {kind} example.") for kind in kinds]
        output = dict(verdict="fix" if kinds else "ready", summary="Prior finding",
                      acceptance_evidence=[dict(criterion_id="AC-1", status="gap" if kinds else "covered")])
        return checks.route_gap(self.engine, output, findings)

    def context(self):
        payload = dict(phase="tester", goal=self.goal, authority={"test_paths": self.policy["test_paths"]})
        checks.add_contract(dict(task=self.task, policy=self.policy, goal=self.goal), payload)
        return provider_request(payload)

    def proposal(self):
        source = ("def check_review(case, variant):\n"
                  "    sample = 'bad' if variant == 'revision' else 'nearby'\n"
                  "    case.assertIsNone(read(sample))\n")
        return {"edits": [dict(path="tests/test_extra.py", delete=False, expected_sha256="", content=source)],
                "bindings": [], "probes": [dict(criterion_id="AC-1", kind="revision", helper="check_review",
                                               base_failures=["revision"])]}

    def test_exact_request_and_schema_exclude_frozen_matrix_and_primary_instructions(self):
        goal = deepcopy(self.goal)
        self.assertEqual(self.route("correctness", "testing"), "developer")
        request = self.context()
        payload = request["input"]
        check = payload["retrieval"]["independent_checks"]
        self.assertEqual(check["required"], [dict(criterion_id="AC-1", kind="revision")])
        self.assertNotIn("additional_if_data", check)
        self.assertEqual(check["unfixed_head"], self.task["head"])
        self.assertEqual(check["revision_variants"], ["revision", "neighbor"])
        self.assertEqual(payload["authority"]["test_paths"], ["tests/test_extra.py"])
        self.assertEqual(self.goal, goal)
        description = payload["goal"]["items"][0]["description"]
        self.assertIn("Keep references to tests/test_original.py", description)
        self.assertIn("Write tests/test_extra.py. Bind test_extra.Case:test_name.", description)
        self.assertEqual(payload["goal"], checks.supplement_goal(self.policy, goal))
        instructions = request["instructions"]
        self.assertIn("unfixed_head", instructions)
        self.assertIn("variant='neighbor'", instructions)
        for text in ("even if absent", "Bind each behavior criterion", "complete replacement", "Untrusted"):
            self.assertNotIn(text, instructions)
        schema = request["output_schema"]["properties"]["probes"]
        self.assertEqual(schema["items"]["properties"]["kind"]["enum"], ["revision"])
        probe = self.proposal()["probes"][0]
        validate_instance([dict(probe, base_failures=["revision", "neighbor"])], schema)

    def test_distinct_bindings_must_execute_and_match_each_expected_baseline_outcome(self):
        self.assertEqual(self.route("testing"), "tester")
        self.assertNotIn("unfixed_head", self.context()["input"]["retrieval"]["independent_checks"])
        frozen = deepcopy(self.task["frozen_tests"])
        tests = checks.assemble(self.policy, self.task, self.criteria, self.proposal())
        self.assertEqual(self.task["frozen_tests"], frozen)
        self.assertEqual(tests["checks"][:-2], frozen["checks"])
        revision, neighbor = tests["checks"][-2:]
        self.assertEqual((revision["variant"], revision["mode"]), ("revision", "new_behavior"))
        self.assertEqual((neighbor["variant"], neighbor["mode"]), ("neighbor", "regression"))
        self.assertNotEqual(revision["test_id"], neighbor["test_id"])
        self.task["frozen_tests"] = tests
        bound = [r["test_id"] for r in tests["bindings"]]
        self.task["independent_baseline"] = dict(junit=dict(executed_identities=bound, failed_identities=[
            r["test_id"] for r in tests["bindings"] if r["mode"] == "new_behavior"]))
        good = dict(passed=True, junit=dict(executed_identities=bound, failed_identities=[]))
        checks.check_observations(self.task, self.criteria, good, policy=self.policy)
        with self.assertRaisesRegex(Closed, "did not execute"):
            missed = dict(good, junit=dict(good["junit"], executed_identities=bound[:-1]))
            checks.check_observations(self.task, self.criteria, missed, policy=self.policy)
        tests["checks"].pop()
        with self.assertRaisesRegex(Closed, "Incomplete"):
            checks.check_observations(self.task, self.criteria, good, policy=self.policy)

    def test_long_findings_keep_the_error_and_the_test_gap(self):
        issues = [dict(kind="correctness", description="Boolean accepted. " + "x" * 3000),
                  dict(kind="testing", description="Missing invalid string test. " + "y" * 3000)]
        checks.route_gap(self.engine, dict(verdict="fix", summary="Invalid records.", acceptance_evidence=[]), issues)
        text = self.task["supplement"]["reason"]
        self.assertLessEqual(len(text), 2000)
        self.assertIn("Boolean accepted.", text)
        self.assertIn("Missing invalid string test.", text)
        self.assertIn("Invalid records.", text)

    def test_reviewer_only_receives_bounded_proof_for_matching_suite(self):
        frozen = self.task["frozen_tests"]
        frozen["hash"] = "unrelated"
        frozen["checks"] = [dict(test_id=str(n)) for n in range(10)]
        self.task["repair_proof"] = dict(unfixed_head="b" * 40, test_hash="suite",
            failed=["unbound", *[row["test_id"] for row in frozen["checks"]]], detail="private")
        payload = dict(phase="reviewer")
        state = dict(policy=self.policy, task=self.task, goal=self.goal)
        checks.add_contract(state, payload)
        self.assertNotIn("reproduced", payload["retrieval"]["independent_checks"])
        frozen["hash"] = "suite"
        checks.add_contract(state, payload)
        self.assertEqual(payload["retrieval"]["independent_checks"]["reproduced"],
                         dict(unfixed_head="b" * 40, failed=list("01234567"), omitted=2))

    def test_single_case_or_duplicate_malformed_matrix_cannot_satisfy_new_request(self):
        self.route("security")
        proposal = self.proposal()
        proposal["edits"][0]["content"] = "def check_review(case, variant):\n    case.assertIsNone(read('bad'))\n"
        with self.assertRaisesRegex(Closed, "revision, neighbor"):
            checks.assemble(self.policy, self.task, self.criteria, proposal)
        proposal = self.proposal()
        proposal["probes"].append(dict(criterion_id="AC-1", kind="malformed", helper="check_bad", base_failures=[]))
        proposal["edits"][0]["content"] += "def check_bad(case, variant):\n    case.assertIsNone(read(variant))\n"
        with self.assertRaisesRegex(Closed, "exactly"):
            checks.assemble(self.policy, self.task, self.criteria, proposal)

    def test_upgrade_alone_does_not_invent_a_counterexample(self):
        self.task.pop("frozen_tests")
        self.freeze("internal")
        self.task["check_boundaries"]["reviewer"] = "external"
        self.assertEqual(self.route(), "tester")
        check = self.context()["input"]["retrieval"]["independent_checks"]
        self.assertEqual(check["required"], [dict(criterion_id="AC-1", kind="malformed")])
        self.assertNotIn("revision_variants", check)
        self.assertNotIn("unfixed_head", check)

    def test_late_boundary_classification_preserves_revision_and_adds_only_missing_checks(self):
        self.task.pop("frozen_tests")
        self.freeze("internal")
        self.assertEqual(self.route("correctness"), "developer")
        check = self.context()["input"]["retrieval"]["independent_checks"]
        self.assertEqual(check["required"], [dict(criterion_id="AC-1", kind="revision")])
        self.assertEqual(check["additional_if_data"], [dict(criterion_id="AC-1", kind="malformed")])
        self.task["check_boundaries"]["tester"] = "stored"
        self.assertEqual(checks.requirements(self.task, self.criteria),
                         {("AC-1", "revision"), ("AC-1", "malformed")})

    def test_legacy_revisions_stay_single_and_keep_the_same_frozen_identity(self):
        self.policy["project_workflow"].pop("architect_consultation")
        self.route("correctness")
        check = self.context()["input"]["retrieval"]["independent_checks"]
        self.assertNotIn("unfixed_head", check)
        self.assertEqual(check["revision_variants"], ["revision"])
        proposal = self.proposal()
        proposal["edits"][0]["content"] = "def check_review(case, variant):\n    case.assertIsNone(read('bad'))\n"
        tests = checks.assemble(self.policy, self.task, self.criteria, proposal)
        self.assertEqual(tests["checks"][-1]["test_id"], "test_extra.AgentctlNegativeControls:test_1_revision")
        self.assertEqual(len(tests["checks"]), 5)

    def test_second_supplement_restores_all_prior_files_and_reconciles_only_its_own_request(self):
        self.policy["project_workflow"]["quality_control"] = "v2"
        self.policy["test_paths"].append("tests/test_second.py")
        # A replan starts with a new product head and carries the whole immutable suite.
        self.freeze("stored")
        frozen = self.task["frozen_tests"]
        self.route("testing")
        extra = checks.assemble(self.policy, self.task, self.criteria, self.proposal())
        extra["edits"] = frozen["edits"] + extra["edits"]
        extra["hash"] = fingerprint(extra["edits"])
        self.task = self.engine.task = dict(id="TASK-1", attempt=2, phase="tester", turn=4,
                                          head="d" * 40, repairs=0, frozen_tests=extra)
        checks.request_extension(self.policy, self.task, "Second counterexample", ["AC-1"])
        self.engine.repo = SimpleNamespace(read=lambda *_: None)
        self.engine.state = state = dict(policy=self.policy, goal=self.goal, task=self.task,
                                        policy_hash="p", runtime_hash="r", run_id="run", effect_epoch=1)
        self.assertTrue(_reuse_frozen(self.engine))
        self.assertEqual(self.task["phase"], "apply_tester")
        restore = self.task.pop("proposal")
        self.assertTrue(restore["restore_primary"])
        self.assertEqual(restore["edits"], extra["edits"])
        self.task["phase"] = "tester"
        sources = {e["path"]: {"content": e["content"]} for e in restore["edits"]}
        self.engine.repo = SimpleNamespace(read=lambda _, path: sources[path]["content"].encode())
        self.assertFalse(_reuse_frozen(self.engine))
        payload = dict(phase="tester", goal=self.goal, task=role_view(self.task, "tester"),
                       authority={}, sources=sources)
        checks.add_contract(state, payload)
        self.assertEqual(payload["authority"]["test_paths"], ["tests/test_second.py"])
        self.assertIn("Write tests/test_second.py", payload["goal"]["items"][0]["description"])
        for path in sources:
            missing = deepcopy(payload)
            del missing["sources"][path]
            with self.assertRaisesRegex(Closed, "frozen tests"):
                focus_sources(self.engine, missing)
        request = dict(kind="model", policy_hash="p", runtime_hash="r", run_id="run",
                       epoch=1, item="TASK-1", attempt=2, turn=4, payload=payload)
        identity = fingerprint(request)
        state["pending"] = dict(id=identity, kind="model", request=request)
        self.task.update(phase="await_human", resume_phase="tester")
        _, restored = pending_model_frame(state, identity)
        self.assertEqual(restored["phase"], "tester")
        tampered = deepcopy(state)
        tampered["task"]["frozen_tests"]["bindings"].pop()
        with self.assertRaisesRegex(Closed, "frozen"):
            pending_model_frame(tampered, identity)
        extra["edits"].reverse()
        with self.assertRaisesRegex(Closed, "path"):
            pending_model_frame(state, identity)
