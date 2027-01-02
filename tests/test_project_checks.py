"""Independent controls over disposable Git products using the public command path."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent_runtime import project_checks as checks
from agent_runtime.io import Closed, atomic_json, read_json
from agent_runtime.roles import role_step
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
        paths = state["policy"]["test_paths"]
        self.assertEqual(len(paths), 3)
        self.assertEqual(len(set(paths)), len(paths))
        for path in paths:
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

    def records(self, *, plan="stored", review_gap=False, propose_bad=False, review_bug=False, wrong_revision=False):
        case = self.case
        (case.product / "app.py").write_text("def value(record=None):\n    return 1\n")
        case.git("commit", "-qam", "Historical record reader")
        self.invoke(*case.setup, "--test-pattern", "test_base.py", "--tokens", "320000")
        self.primary = None
        self.review_gap = review_gap
        self.review_bug = review_bug
        self.wrong_revision = wrong_revision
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
                                  "    if record.get('total', n) != n:\n        return None\n"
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
                if self.review_bug:
                    self.assertEqual(check["unfixed_head"], self.review_head)
                    self.assertNotEqual(self.review_head, payload["task"]["head"])
                source = "from app import value\n"
                result["bindings"] = []
            result["probes"] = []
            for entry in check["required"]:
                kind = entry["kind"]
                variants = check.get(kind + "_variants", checks.VARIANTS[kind])
                result["probes"].append(dict(entry, helper="check_" + kind, base_failures=list(variants)))
                source += f"\ndef check_{kind}(case, variant):\n"
                if kind == "boundary":
                    source += "    case.assertEqual(value({'n': 0}), 0)\n"
                elif kind == "malformed":
                    source += ("    if variant == 'duplicate':\n"
                               "        case.assertEqual([value({'n': 3}) for _ in range(2)], [3, 3])\n"
                               "        return\n"
                               "    if variant == 'compatible':\n"
                               "        case.assertEqual(value({'n': 4}), 4)\n"
                               "        return\n"
                               "    record = {'missing': {}, 'wrong_type': {'n': '1'}, "
                               "'conflict': {'n': 2, 'total': 4}, 'invalid_value': {'n': -2}}[variant]\n"
                               "    case.assertIsNone(value(record))\n")
                elif self.wrong_revision:
                    # The unrelated negative passes both candidate implementations.
                    # Only the neighbor still fails on the unfixed candidate.
                    source += "    case.assertIsNone(value({'n': -2 if variant == 'revision' else False}))\n"
                else:
                    source += "    case.assertIsNone(value({'n': variant == 'revision'}))\n"
            if self.propose_bad and self.observed.count("tester") == 1:
                result["probes"].pop()
            edit["content"] = source
        if phase == "reviewer" and self.observed.count("reviewer") == 1 and (self.review_gap or self.review_bug):
            result["verdict"] = "fix"
            result["findings"] = [dict(kind="testing", severity="medium", description="Check boolean values.")]
            if self.review_bug:
                self.review_head = payload["task"]["head"]
                result["findings"].append(dict(kind="correctness", severity="medium",
                    description="isinstance accepts True. Reject boolean counts."))
            result["acceptance_evidence"][0]["status"] = "gap"
        elif self.review_bug and phase in ("reviewer", "architect_accept"):
            proof = check["reproduced"]
            self.assertEqual(proof["unfixed_head"], self.review_head)
            self.assertEqual(proof["omitted"], 0)
            prior = [identity for old in check.get("earlier_reproductions", []) for identity in old["failed"]]
            self.assertCountEqual([*prior, *proof["failed"]], [row["test_id"] for row in check["observed"]
                                                              if row["kind"] == "revision"])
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
        variants = ["boundary", "missing", "wrong_type", "invalid_value", "duplicate", "conflict",
                    "compatible", "revision", "neighbor"]
        self.assertEqual([r["variant"] for r in task["frozen_tests"]["checks"]], variants)
        self.assertEqual(len(task["independent_baseline"]["junit"]["failed_identities"]), len(variants) + 1)
        self.assertEqual(len(task["candidate_evidence"]["junit"]["executed_identities"]), len(variants) + 3)
        self.assertFalse(task.get("merge_sha"))
        self.invoke("approve", answer="approve")
        self.invoke("resume")
        self.assertEqual(self.state()["status"], "COMPLETED")
        self.invoke("export", "release/record")
        self.assertIn("type(n) is int", self.case.git("show", "release/record:app.py"))
        self.assertEqual(len(self.case.git("ls-tree", "-r", "--name-only", "release/record", "tests").splitlines()), 3)

    def test_revision_and_neighbor_reproduce_on_the_reviewed_candidate_before_approval(self):
        # A reviewer may classify the data boundary and report a concrete
        # defect in the same response. Both obligations must survive.
        self.records(plan="internal", review_bug=True)
        out = self.invoke(*self.args, answer="run", expected=2)
        self.assertIn("NEEDS_DECISION", out)
        state = self.state()
        task = state["task"]
        self.assertEqual(task["repairs"], 1)
        self.assertEqual(self.observed.count("developer"), 2)
        self.assertEqual(self.observed.count("tester"), 2)
        self.assertEqual(self.observed.count("reviewer"), 2)
        self.assertEqual(state["model_calls"], len(self.observed))
        proof, tests = task["repair_proof"], task["frozen_tests"]
        self.assertNotEqual(self.review_head, task["base"])
        self.assertEqual(proof["unfixed_head"], self.review_head)
        self.assertEqual(proof["test_hash"], tests["hash"])
        self.assertRegex(proof["receipt"], r"^[0-9a-f]{64}$")
        revision = [row for row in tests["checks"] if row["kind"] == "revision"]
        self.assertEqual([row["variant"] for row in revision], ["revision", "neighbor"])
        self.assertEqual([row["variant"] for row in tests["checks"] if row["kind"] == "malformed"],
                         ["missing", "wrong_type", "invalid_value", "duplicate", "conflict", "compatible"])
        self.assertCountEqual(proof["failed"], [row["test_id"] for row in revision])
        self.assertEqual(tests["edits"][0]["content"], self.primary)
        self.assertEqual(task["candidate_evidence"]["junit"]["failed_identities"], [])
        self.assertFalse(task.get("merge_sha"))
        self.invoke("approve", answer="approve")
        self.invoke("resume")
        final = self.state()
        self.assertEqual(final["status"], "COMPLETED")
        self.assertEqual(final["model_calls"], len(self.observed))

    def test_neighbor_failure_alone_cannot_validate_a_repair(self):
        self.records(review_bug=True, wrong_revision=True)
        self.invoke(*self.args, answer="run", expected=2)
        state = self.state()
        task = state["task"]
        self.assertEqual(state["status"], "BLOCKED_POLICY")
        self.assertEqual(self.observed.count("tester"), 3)
        self.assertEqual(self.observed.count("reviewer"), 1)
        self.assertIn("revision_not_reproduced", [row.get("kind") for row in task["feedback"]])
        self.assertEqual(len(task["frozen_tests"]["edits"]), 1)
        self.assertEqual(task["frozen_tests"]["edits"][0]["content"], self.primary)
        self.assertFalse(task.get("repair_proof"))
        self.assertFalse(task.get("merge_sha"))

    def repeated_review(self, *, reuse=False):
        self.records(review_bug=True)
        heads = []

        def another_defect(payload):
            phase = payload["phase"]
            if phase == "chief_plan":
                referral = payload["retrieval"]["architect_consultation"]
                self.assertEqual(referral["issue"]["kind"], "repeat_finding")
                self.assertEqual(referral["routes"]["fix"], "developer")
                return dict(result=dict(verdict="fix", summary="Respect the byte limit.",
                            requested_files=[], risk="low"), usage=dict(input_tokens=200, output_tokens=30))
            reply = self.reply(payload)
            if phase == "reviewer" and self.observed.count("reviewer") == 1:
                heads.append(self.review_head)
            if phase == "reviewer" and self.observed.count("reviewer") == 2:
                self.review_head = payload["task"]["head"]
                heads.append(self.review_head)
                reply["result"].update(verdict="fix", findings=[dict(kind="correctness", severity="medium",
                    description="Counts above 255 must be rejected.")])
                reply["result"]["acceptance_evidence"][0]["status"] = "gap"
            if phase == "developer" and self.observed.count("developer") == 3:
                region, = reply["result"]["replacements"]
                region["content"] = region["content"].replace("n >= 0", "0 <= n <= 255")
            if phase == "tester" and self.observed.count("tester") == 3:
                check = payload["retrieval"]["independent_checks"]
                self.assertEqual(len(check["frozen_paths"]), 2)
                self.assertTrue(all(payload["sources"][path]["content"] for path in check["frozen_paths"]))
                edit, = reply["result"]["edits"]
                self.assertNotIn(edit["path"], check["frozen_paths"])
                if not reuse:
                    edit["content"] = edit["content"].replace("variant == 'revision'",
                                                              "256 if variant == 'revision' else 257")
            return reply

        with patch("agent_runtime.reasoning.Reasoning.execute", side_effect=another_defect):
            self.invoke(*self.args, answer="run", expected=2)
        self.assertEqual(len(heads), 2)
        self.assertNotEqual(*heads)
        return heads

    def test_second_defect_cannot_reuse_proof_for_the_first_repair(self):
        heads = self.repeated_review(reuse=True)
        state = self.state()
        task = state["task"]
        self.assertEqual(len(task["frozen_tests"]["edits"]), 2)
        self.assertEqual(task["repair_proof"]["unfixed_head"], heads[0])
        self.assertEqual(self.observed.count("reviewer"), 2)
        self.assertEqual(self.observed.count("developer"), 3)
        self.assertEqual(self.observed.count("tester"), 3)
        self.assertEqual(state["status"], "BLOCKED_POLICY")
        self.assertNotIn("approval_required", task)

    def test_two_repairs_same_criterion_reproduce_and_retain_both_proofs(self):
        heads = self.repeated_review()
        state = self.state()
        task, policy = state["task"], state["policy"]
        self.assertEqual(state["status"], "NEEDS_DECISION", state.get("reason"))
        self.assertEqual(task["repairs"], 2)
        self.assertEqual(self.observed.count("reviewer"), 3)
        self.assertEqual(self.observed.count("developer"), 3)
        self.assertEqual(self.observed.count("tester"), 3)
        self.assertEqual(len(task["consultations"]), 1)
        frozen = task["frozen_tests"]
        self.assertEqual([e["path"] for e in frozen["edits"]], policy["test_paths"])
        self.assertFalse(checks.can_extend(policy, task))
        proofs = frozen["repair_proofs"]
        self.assertEqual([row["unfixed_head"] for row in proofs], heads)
        self.assertEqual(len(set(row["test_hash"] for row in proofs)), 2)
        self.assertTrue(set(proofs[0]["failed"]).isdisjoint(proofs[1]["failed"]))
        for change in (lambda suite: suite["repair_proofs"].pop(),
                       lambda suite: suite["repair_proofs"].reverse(),
                       lambda suite: suite["checks"].pop(),
                       lambda suite: suite["bindings"].pop(),
                       lambda suite: suite["edits"][1].update(content="changed")):
            corrupt = deepcopy(task)
            change(corrupt["frozen_tests"])
            with self.assertRaises(Closed):
                checks.check_observations(corrupt, state["goal"]["items"][0]["acceptance"],
                                          task["candidate_evidence"], policy=policy)
        # The second proof cannot replace the first reproduction receipt.
        path = self.project.root() / "receipts" / (proofs[0]["effect_id"] + ".json")
        backup = path.with_suffix(".offline")
        path.rename(backup)
        try:
            self.invoke("approve", answer="approve", expected=2)
            self.assertEqual(self.state(), state)
        finally:
            backup.rename(path)
        self.invoke("approve", answer="approve")
        self.invoke("resume")
        self.assertEqual(self.state()["status"], "COMPLETED")
        self.invoke("export", "release/repeated")
        for edit in frozen["edits"]:
            self.assertEqual(self.case.git("show", "release/repeated:" + edit["path"]), edit["content"].strip())

    def test_independent_reviewer_upgrades_data_requirement_without_source_rewrite(self):
        self.records(plan="internal")
        out = self.invoke(*self.args, answer="run", expected=2)
        self.assertIn("NEEDS_DECISION", out)
        self.assertEqual(self.observed.count("developer"), 1)
        self.assertEqual(self.observed.count("tester"), 2)
        self.assertIn("wrong_type", self.invoke("diff"))
        self.assertEqual(len(self.state()["task"]["frozen_tests"]["checks"]), 7)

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

    def test_architecture_repair_preserves_the_concrete_review_defect(self):
        self.policy["project_workflow"]["architect_consultation"] = "v1"
        self.policy["limits"]["repairs"] = 2
        self.policy["challenge"] = False
        for verdict, kinds in (("fix", ["architecture", "correctness"]), ("replan", ["correctness"])):
            with self.subTest(verdict=verdict):
                task = dict(self.task, phase="reviewer", head="b" * 40, risk="medium", repairs=0,
                            frozen_tests=self.assemble(), role_results={}, feedback=[],
                            completed_phases=["architect", "test_design", "developer", "tester"])
                response = dict(verdict=verdict, risk="medium", data_boundary="stored", summary="Invalid count",
                    acceptance_evidence=[dict(criterion_id="AC-1", status="gap")],
                    findings=[dict(kind=k, severity="medium", description="Boolean accepted.") for k in kinds])
                state = dict(policy=self.policy, task=task, goal=dict(risk_ceiling="medium"))
                engine = SimpleNamespace(policy=self.policy, task=task, state=state,
                    item=lambda: dict(acceptance=self.criteria), model=lambda *_: response)
                selected = task["revision_hunks"] = [{"path": "app.py", "new_start": 1, "new_end": 2}]
                with self.assertRaises(Closed):
                    role_step(engine)
                self.assertEqual(task.pop("revision_hunks"), selected)
                self.assertNotIn("supplement", task)
                role_step(engine)
                self.assertEqual(task["phase"], "architect")
                self.assertIn("supplement", task)
                self.assertEqual(task["supplement"]["unfixed_head"], task["head"])
                self.assertEqual(task["supplement"]["criteria"], ["AC-1"])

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
