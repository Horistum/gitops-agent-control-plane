"""One failed repair must not buy another plan or lose its remaining test path."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.git import GitRepository
from agent_runtime.io import Closed, canonical, digest
from agent_runtime.planning import replan_minimum
from agent_runtime.project_capacity import capacity, observed_cost
from agent_runtime.project_checks import request_extension
from agent_runtime.project_context import protect_delivery
from agent_runtime.project_forecast import print_remaining_forecast
from agent_runtime.project_history_cost import print_sample
from agent_runtime.project_repair_sources import repair_sources
from runtime_support import build_product
import test_project_autonomous as delivery
import test_project_context_report as reports


class RepairTests(unittest.TestCase):
    def setUp(self):
        fixture = delivery.AutonomousDelivery()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.runtime, self.task, self.policy = fixture.runtime, fixture.task, fixture.policy
        self.engine = self.runtime.engine
        self.state = self.runtime.state
        self.state.update(completed=[], model_calls=13)
        self.task.update(phase="developer", repairs=1, feedback=[dict(
            phase="reviewer", repair_target="developer", repair_counter="repairs",
            kind="coverage", findings=[dict(kind="security", severity="high",
                description="Check the permitted category values, see private.py")])])
        request_extension(self.policy, self.task, "Confirm invalid category is rejected", ["AC-1"])
        self.task["supplement"]["unfixed_head"] = self.task["head"]
        self.budget = self.runtime.ledger.report()

    def test_delivery_never_reserves_a_future_cycle_over_the_active_repair_lookup(self):
        self.state["model_calls"] = 13
        work = [("developer", 18000), ("tester", 23000), ("reviewer", 24000), ("architect_accept", 24000)]
        room = capacity(self.state, self.budget, work)
        self.assertGreaterEqual(room.optional_calls, 1)
        self.assertLessEqual(room.protected_calls, 2)
        self.assertGreaterEqual(room.optional_tokens, work[0][1])
        self.state["model_calls"] = 16
        self.assertEqual(capacity(self.state, self.budget, work).optional_calls, 0)
        self.assertEqual(self.runtime.view("developer")["retrieval"]["lookup_limit"], "calls")

    def test_repair_read_cannot_use_role_or_delivery_tokens(self):
        self.policy["limits"]["tokens"]["limits"] = {"developer": 35000}
        self.budget["by_role"]["developer"] = dict(remaining=35000)
        work = [("developer", 18000), ("tester", 23000), ("reviewer", 24000), ("architect_accept", 24000)]
        self.assertLess(capacity(self.state, self.budget, work).optional_tokens, 18000)
        self.policy["limits"]["tokens"]["limits"] = {}
        self.budget["remaining"] = sum(cost for _, cost in work) + 17999
        room = capacity(self.state, self.budget, work)
        self.assertLess(room.optional_tokens, 18000)

    def test_prior_review_cost_is_used_only_until_acceptance_has_samples(self):
        rows = {"reviewer": dict(reserved=3, not_dispatched=1, charged=68001)}
        self.assertEqual(observed_cost("architect_accept", 12000, rows), 34001)
        self.assertEqual(observed_cost("developer", 12000, rows), 12000)
        rows["architect_accept"] = dict(reserved=1, charged=21000)
        self.assertEqual(observed_cost("architect_accept", 12000, rows), 21000)
        self.assertEqual(observed_cost("architect_accept", 27000, rows), 27000)

    def test_earlier_speculative_reads_protect_a_measured_production_lookup(self):
        self.task.pop("supplement")
        self.task.update(repairs=0, context_rounds=1)
        self.state.update(model_calls=3)
        self.budget["by_role"]["developer"] = dict(reserved=2, charged=50000)
        room = capacity(self.state, self.budget, [
            ("test_design", 22000), ("developer", 14000), ("tester", 22000),
            ("reviewer", 22000), ("architect_accept", 22000)])
        self.assertEqual(room.repair_lookup, 25000)
        self.assertGreaterEqual(room.protected_tokens, room.repair_lookup)
        self.assertEqual(self.runtime.ledger.report()["reserved"], 0)

    def test_repair_reserve_uses_the_developer_cap_not_the_designer_cap(self):
        self.task.pop("supplement")
        self.task.update(repairs=0, context_rounds=1)
        self.state.update(model_calls=3)
        self.policy["limits"]["tokens"]["limits"] = {"test_design": 45000}
        self.budget["by_role"]["test_design"] = dict(remaining=45000)
        roles = [("test_design", 22000), ("developer", 14000), ("tester", 22000),
                 ("reviewer", 22000), ("architect_accept", 22000)]
        room = capacity(self.state, self.budget, roles)
        self.assertGreater(room.repair_lookup, 0)
        self.assertEqual(room.optional_tokens, 23000)
        self.assertLessEqual(room.protected_calls, room.extra_calls)
        self.assertLessEqual(room.protected_tokens, room.extra_tokens)

    def test_failed_attempt_does_not_quote_a_four_call_replan(self):
        self.state.update(status="FAILED", phase="await_human", diagnostic=dict(code="VERIFICATION_FAILED"))
        self.task.update(phase="await_human", resume_phase="developer")
        self.budget.update(charged=317600, remaining=132400)
        before = deepcopy(self.state)
        with redirect_stdout(StringIO()) as out:
            total = print_remaining_forecast(self.state, self.budget, None)
        text = out.getvalue()
        self.assertIn("hypothetical continuation only", text)
        self.assertIn("one pass | 4 calls", text)
        self.assertIn("fresh attempt | minimum calls 7 | available 7", text)
        self.assertIn("discovery -> architect -> test_design -> developer -> tester -> reviewer -> architect_accept", text)
        self.assertIn("no spare calls", text)
        self.assertIn("with context " + str(total), text)
        self.assertNotIn("private.py", text)
        self.assertEqual(self.state, before)
        with patch("agent_runtime.project_history_cost.Project") as project, \
                patch("agent_runtime.project_history_cost._sample", return_value=(400, 200)) as sample, \
                redirect_stdout(StringIO()) as out:
            project.return_value.history.return_value = [{"run_id": "previous"}]
            print_sample(self.state, 317600)
        self.assertEqual(len(sample.call_args.args[-1]), 7)
        self.assertIn("Historical replan estimate", out.getvalue())
        self.task.pop("supplement")
        self.assertEqual(replan_minimum(self.state), 6)
        self.state["owner_replans"] = {self.task["id"]: 2}
        with redirect_stdout(StringIO()) as out:
            print_remaining_forecast(self.state, self.budget, None)
        self.assertIn("replan unavailable", out.getvalue())

    def product(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "repo"
        build_product(root)
        pkg = root / "pkg"
        pkg.mkdir()
        (pkg / "app.py").write_text('def view(record):\n    return record["category"]\n')
        (pkg / "kinds.py").write_text('CATEGORIES = {"rain", "sun"}\n'
                                      'def accept(record):\n    return record["category"] in {"rain", "sun"}\n')
        (pkg / "writer.py").write_text('def write(record):\n    record.update(category="snow")\n')
        (pkg / "private.py").write_text('record.update(category="SECRET")\n')
        (pkg / "test_mock.py").write_text('record.update(category="TEST")\n')
        (root / "out.py").write_text('record.update(category="FOREIGN")\n')
        (pkg / "broken.py").write_text('record.update(category=broken syntax')
        repo = self.engine.repo = GitRepository(root, "main")
        repo.command("add", ".")
        repo.command("commit", "-m", "Define stored values")
        self.task.update(head=repo.resolve("HEAD"), working_set=["pkg/app.py"])
        self.task["supplement"]["unfixed_head"] = self.task["head"]
        (pkg / "writer.py").write_text('record.update(category="DIRTY")\n')
        self.policy["protected_paths"] = ["pkg/private.py"]
        content = '    return record["category"]\n'
        region = dict(id="c"*16, content=content, first_line=2, line_count=1,
                      path="pkg/app.py", whole_file=False, new_file=False)
        return dict(phase="developer", task={}, goal=self.state["goal"], sources={},
                    retrieval=dict(editable_regions=[region], context_followups_remaining=5))

    def test_candidate_declarations_are_small_optional_and_immutable(self):
        payload = self.product()
        rows = repair_sources(self.engine, payload)
        self.assertEqual(set(rows), {"pkg/kinds.py#L3-L3", "pkg/writer.py#L2-L2"})
        self.assertIn(b"snow", canonical(rows))
        self.assertNotIn(b"DIRTY", canonical(rows))
        self.assertNotIn(b"SECRET", canonical(rows))
        for query, row in rows.items():
            text = self.engine.repo.read(self.task["head"], query.split("#")[0])
            self.assertEqual(row["sha256"], digest(text))
            self.assertEqual(self.engine.repo.context(self.task["head"], [query], 4000)[query], row)
        self.policy["limits"]["context_files"] = 1
        self.assertEqual(len(repair_sources(self.engine, payload)), 1)
        self.policy["limits"]["context_bytes"] = 32
        self.assertEqual(repair_sources(self.engine, payload), {})

    def test_final_repair_turn_keeps_local_contract_without_buying_another_call(self):
        payload = self.product()
        self.state.update(model_calls=16)
        protect_delivery(self.engine, payload, {})
        self.assertEqual(payload["retrieval"]["context_followups_remaining"], 0)
        self.assertIn(b"snow", canonical(payload["sources"]))
        self.assertEqual(self.runtime.ledger.report()["reserved"], 0)

    def test_pending_replay_reuses_admitted_selection_and_reason(self):
        raw = self.product()
        first = deepcopy(raw)
        protect_delivery(self.engine, first, {})
        self.assertTrue(first["sources"])
        self.assertIn("lookup_limit", first["retrieval"])
        self.state.update(pending=dict(kind="model", request=dict(payload=first)), model_calls=20)
        replay = deepcopy(raw)
        protect_delivery(self.engine, replay, {})
        self.assertEqual(replay, first)
        first["retrieval"]["lookup_limit"] = "PRIVATE"
        with self.assertRaises(Closed):
            protect_delivery(self.engine, deepcopy(raw), {})

    def test_no_inference_from_model_paths_or_outside_eligible_repairs(self):
        raw = self.product()
        for key, value in (("repairs", 0), ("critical", True), ("risk", "high"),
                           ("requested_files", ["pkg/app.py"]), ("feedback", [])):
            with self.subTest(key=key):
                before = deepcopy(self.task)
                self.task[key] = value
                self.assertEqual(repair_sources(self.engine, raw), {})
                self.task.update(before)
                if key not in before:
                    del self.task[key]


class ObservedLimits(unittest.TestCase):
    def test_context_displays_a_closed_vocabulary_without_disclosing_messages(self):
        history = reports.ContextReportTests()
        history.setUp()
        self.addCleanup(history.doCleanups)
        history.call({}, retrieval={"lookup_limit": "measured", "context_followups_remaining": 0},
                     usage=dict(input_tokens=42, cached_input_tokens=37, output_tokens=2))
        self.assertIn("limited by observed delivery", history.invoke())
        self.assertEqual(json.loads(history.invoke("--json"))["calls"][0]["lookup_limit"], "measured")
        self.assertIn("All lookup tokens 44", history.invoke("--summary"))
        history.call({}, turn=1, retrieval={"lookup_limit": "PRIVATE"})
        self.assertIn("Invalid context limit", history.invoke(expected=2))
