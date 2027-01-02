"""Measured planning, evidence and budget views on the local project workflow."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from control_plane_core import fingerprint

from agent_runtime.context import role_view
from agent_runtime.contracts import response_schema, validate_configuration
from agent_runtime.io import Closed, canonical, digest
from agent_runtime.project_compaction import compact, restore
from agent_runtime.project_context_report import _summary
from agent_runtime.project_handoff import quality_handoff, shared_sources
from agent_runtime.project_history_cost import print_sample
from agent_runtime.prompts import PROJECT_PROFILE
from agent_runtime.reasoning import provider_request
from agent_runtime.store import Store
from agent_runtime.usage import usage_report
import test_project_checks as fixtures


def blob(text):
    return dict(content=text, sha256=digest(text.encode()))


class Views(unittest.TestCase):
    def setUp(self):
        self.policy = dict(project_workflow=dict(delivery_economy="v1", quality_control="v2"),
                           reasoning=dict(kind="codex"), allowed_paths=["pkg/api.py"],
                           limits=dict(context_files=24, context_bytes=100000),
                           test_paths=["tests/test_extra.py"], protected_paths=[], path_syntax="segments-v2")
        self.task = dict(head="a" * 40, base="b" * 40, spec_hash="c" * 64, risk="medium")
        self.engine = SimpleNamespace(policy=self.policy, task=self.task,
                                      goal=dict(objective="Add --active to list_records using parse_record"))

    def test_owner_named_sibling_reopened_only_with_room_and_authority(self):
        path = "pkg/protocol.py"
        called = []

        def context(head, paths, limit):
            called.append((head, paths, limit))
            return {path: blob("def parse_record(): pass\n")}

        self.engine.repo = SimpleNamespace(context=context)
        payload = dict(phase="architect", sources={"pkg/api.py": blob("from .protocol import parse_record\n")})
        self.assertIn(path, shared_sources(self.engine, payload))
        self.assertEqual(called, [(self.task["head"], [path], 8000)])
        with patch.dict(self.task, working_set=["pkg/api.py"]):
            self.assertIn(path, shared_sources(self.engine, dict(payload, phase="tester")))
        for flags in (dict(critical=True), dict(risk="high"), dict(context_rounds=1),
                      dict(requested_files=["one"]), dict(supplement={"reason": "repair"})):
            with patch.dict(self.task, flags):
                self.assertEqual(shared_sources(self.engine, payload), {})
        with patch.dict(self.policy, protected_paths=[path]):
            self.assertEqual(shared_sources(self.engine, payload), {})
        with patch.dict(self.policy["limits"], context_files=1):
            self.assertEqual(shared_sources(self.engine, payload), {})
        for text in ("from .protocol import other\n", "from ..protocol import parse_record\n",
                     "from .protocol import parse_record\nfrom .other import parse_record\n", "bad syntax!"):
            payload["sources"]["pkg/api.py"] = blob(text)
            self.assertEqual(shared_sources(self.engine, payload), {})
        self.assertEqual(len(called), 2)

    def test_repeated_plan_retains_callers_and_anchors_without_widening_writes(self):
        path = "pkg/api.py"
        text = ("import os\n\ndef unrelated():\n" + "    # unrelated helper\n" * 490 +
                "    return None\n\ndef _valid(value):\n    return value > 0\n"
                "\ndef list_records(value):\n    return _valid(value)\n"
                "\ndef parser(cli):\n    cli.add_argument('--active')\n")
        known = dict(sha256=digest(text.encode()), observed_sha256=digest(text.encode()))
        previous = dict(sources={path: known}, entries=[])
        self.task.update(context_rounds=1, requested_files=["pkg/helper.py"])
        full = dict(phase="architect", retrieval=dict(context_followups_remaining=1, edit_protocol="regions/v1"),
                    sources={path: blob(text), "pkg/helper.py": blob("def read(): pass")}, memory={})
        original = deepcopy(full)
        view = compact(self.engine, full, previous, None)
        self.assertEqual(original, full)
        self.assertLess(len(canonical(provider_request(view))), 0.6 * len(canonical(provider_request(full))))
        self.assertEqual(view["sources"]["pkg/helper.py"], full["sources"]["pkg/helper.py"])
        rendered = str(view["sources"])
        for expression in ("def _valid", "def list_records", "--active"):
            self.assertIn(expression, rendered)
        self.assertNotIn("def unrelated", rendered)
        for part in view["sources"].values():
            if "excerpt" in part:
                a, b = part["excerpt"]["start"], part["excerpt"]["end"]
                self.assertEqual(part["content"], "".join(text.splitlines(True)[a - 1:b]))
                self.assertEqual(part["sha256"], known["sha256"])
        replay = deepcopy(full)
        restore(self.engine, replay, previous, None, view["retrieval"]["delivery_compaction"])
        self.assertEqual(view, replay)
        with patch.dict(self.policy, project_workflow=dict(quality_control="v2")):
            from agent_runtime.project_navigation import planning_repeats
            planning_repeats(self.engine, full, previous)
            self.assertEqual(full, original)
        for record, change in [(full["retrieval"], dict(context_followups_remaining=0)),
                               (self.task, dict(requested_files=[path + "#L1-L5"])),
                               (known, dict(observed_sha256="d" * 64)), (self.task, dict(critical=True))]:
            with patch.dict(record, change):
                candidate = compact(self.engine, full, previous, None)
                if candidate:
                    self.assertEqual(candidate["sources"][path], full["sources"][path])

    def test_final_reviewer_can_require_repairs_but_cannot_buy_another_read(self):
        payload = dict(phase="reviewer", retrieval=dict(delivery_economy="v1", context_followups_remaining=0))
        fields = response_schema(payload)["properties"]
        self.assertEqual(set(fields["verdict"]["enum"]), {"fix", "replan", "ready", "blocked"})
        self.assertEqual(fields["requested_files"]["maxItems"], 0)
        payload["retrieval"].pop("delivery_economy")
        self.assertIn("need_context", response_schema(payload)["properties"]["verdict"]["enum"])

    def test_exact_passing_evidence_is_grouped_without_erasing_tests_or_diagnostics(self):
        task = self.task
        bindings = [dict(criterion_id="AC-1", mode="new_behavior", test_id=f"suite.Run:test_{i}")
                    for i in range(22)]
        edits = [dict(path="tests/test_extra.py", content="test")]
        frozen = dict(edits=edits, bindings=bindings, hash=fingerprint(edits))
        task.update(frozen_tests=frozen, proposed_tests=deepcopy(frozen))
        new = dict(head=task["head"], base=task["base"], spec_hash=task["spec_hash"], passed=True,
                   junit=dict(executed_identities=[b["test_id"] for b in bindings]))
        old = dict(new, head="e" * 40, passed=False,
                   junit=dict(failed_identities=[b["test_id"] for b in bindings], details={"one": "assertion"}))
        result = dict(baseline_receipt_hash=fingerprint(old), candidate_receipt_hash=fingerprint(new),
                      rows=[dict(b, passed=True, baseline_head=old["head"], candidate_head=new["head"])
                            for b in bindings], passed=True)
        task.update(acceptance=result, independent_baseline=old, candidate_evidence=new)
        original = deepcopy(task)

        def project(profile=PROJECT_PROFILE):
            payload = dict(phase="reviewer", retrieval=dict(codex_profile=profile), task=role_view(task, "reviewer"))
            quality_handoff(self.engine, payload)
            return payload["task"]

        full, small = project(None), project()
        self.assertEqual(task, original)
        self.assertLess(len(canonical(small)), len(canonical(full)) * 0.65)
        self.assertEqual(small["independent_baseline"], full["independent_baseline"])
        self.assertEqual(small["acceptance"]["frozen_hash"], fingerprint(edits))
        self.assertEqual(small["acceptance"]["passed_by_criterion_and_mode"]["AC-1"]["new_behavior"],
                         [b["test_id"] for b in bindings])
        for record, change in ((new, dict(head="f" * 40)), (old, dict(spec_hash="0" * 64)),
                               (frozen, dict(hash="x")), (result["rows"][0], dict(passed=False))):
            with patch.dict(record, change):
                self.assertIn("rows", project()["acceptance"])

    def test_lookup_tokens_and_repeat_share_have_independent_denominators(self):
        row = dict(status="recorded", role="tester", attempt=1, source_bytes=50, repeated_source_bytes=20,
                   verdict="need_context", usage=dict(input_tokens=42, cached_input_tokens=20, output_tokens=8))
        with redirect_stdout(StringIO()) as out:
            _summary([row, dict(row, usage=dict(input_tokens=4)), dict(row, verdict="ready")])
        self.assertIn(" | 40.0 | 54*", out.getvalue())


class HistoricalEstimate(unittest.TestCase):
    def test_same_checkout_completed_receipts_are_advisory_only(self):
        case = fixtures.ProjectChecks()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.records()
        preview = case.invoke(*case.args, "--dry-run")
        self.assertIn("Recovery target | repairs 2 | chief advice 1", preview)
        self.assertIn("Protected from optional lookups", preview)
        case.invoke(*case.args, answer="run", expected=2)
        case.invoke("approve", answer="approve")
        case.invoke("resume")
        root = case.project.root()
        state = case.state()
        report = usage_report(Store(root))
        actual = sum(report["reported_tokens"][key] for key in ("input_tokens", "output_tokens"))
        self.assertEqual(state["status"], "COMPLETED")
        config = deepcopy(state["policy"])
        del config["project_workflow"]["quality_control"]
        with self.assertRaisesRegex(Closed, "requires quality"):
            validate_configuration(config, state["goal"])
        current = dict(state, completed=[], task=None, status="RUNNING", run_id="a" * 32)
        before = (root / "state.json").read_bytes()

        def sample():
            with redirect_stdout(StringIO()) as out:
                print_sample(current, 100)
            return out.getvalue()

        with patch("agent_runtime.reasoning.Reasoning.execute", side_effect=AssertionError):
            text = sample()
            self.assertIn(f"reported tokens {actual} to {actual}", text)
            self.assertNotIn(state["goal"]["objective"], text)
            with patch.dict(current["policy"], allowed_paths=["elsewhere"]):
                self.assertEqual(sample(), "")
            with patch.dict(current, pending={"kind": "model"}):
                self.assertEqual(sample(), "")
            with patch("agent_runtime.project_history_cost.usage_report", return_value=dict(report, unknown_outcomes=1)):
                self.assertEqual(sample(), "")
            with patch("agent_runtime.project_history_cost.usage_report", side_effect=Closed("PRIVATE")):
                self.assertNotIn("PRIVATE", sample())
        self.assertEqual((root / "state.json").read_bytes(), before)
