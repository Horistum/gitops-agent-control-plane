"""Offline system test: real local Git, role contracts, journaling and owner gates.

The fake CLI consumes the actual request. A simulated container boundary emits
observations for a trusted toy fixture only. No submitted program is executed.
"""
from contextlib import ExitStack, redirect_stdout
import io
import json
from pathlib import Path
import subprocess as sp
import sys
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

from agent_runtime.io import Closed, Unavailable, canonical
from agent_runtime.reasoning import Reasoning
from agent_runtime.verification import Verification
from experiments.v8 import cli, common, delivery, investigation, probes, report, sessions, trial
from experiments.v8.checks import CLI_PROBE, HOLDOUT, RUNNER, CHECKS
from runtime_support import build_product, proposal


SOURCE = "agent_runtime/example.py"
CLAIM = dict(title="Unexpected value", source=SOURCE, anchor="return 1",
             audit_decision="propose", reason="Explicit specification",
             failure="Returns one", behavior="Return two", reproduction="Call value()",
             compatibility="Keep integer return type.")
CHECK = dict(id="A1", verdict="ready", summary="Compare the value", kind="bug",
             program="from agent_runtime.example import value\ndef observe(case): return {'n': case*value()}",
             control_input="0", test_input="1", control_expected='{"n":0}', prediction='{"n":1}',
             test_expected='{"n":2}', invariant="Twice the multiplier", semantic="The value determines the product")


class SyntheticCLI:
    def __init__(self):
        self.payloads = []
        self.failure = False
        self.blocked = False
        self.bad_anchor = False

    def __call__(self, argv, *, data, **kwargs):
        assert "exec" in argv and "--ephemeral" in argv and "--ignore-rules" in argv
        payload = json.loads(data)["input"]
        self.payloads.append(payload)
        role = payload["phase"]
        if self.failure:
            return sp.CompletedProcess(argv, 1, b'{"type":"error","message":"429 rate limit"}\n', b"")
        result = dict(summary="private-" + role, verdict="ready", requested_searches=[],
                      requested_files=[], requested_facts=[])
        if role in sessions.AUDITS:
            if not payload["sources"]:
                result.update(verdict="need_context", requested_searches=["value"], requested_files=[SOURCE],
                              hypotheses=[])
            else:
                result.update(hypotheses=[dict(CLAIM, anchor="invented", audit_decision="dismiss")
                                          if self.bad_anchor and role == "audit_b" else CLAIM])
        elif role == "probe":
            result["checks"] = [dict(CHECK, verdict="blocked", program="") if self.blocked else CHECK]
        elif role == "opponent":
            result["reviews"] = [dict(id=k, source=SOURCE, quote="return 1", analysis="Trace the public value",
                                      recommendation="reopen" if self.blocked else "uphold")
                                 for k in payload["cases"]]
            result["counterchecks"] = [CHECK] if self.blocked else []
        else:
            result = proposal(payload)
            if role == "test_design":
                result["scenarios"] = [dict(criterion_id=c["id"], description="Call the public function")
                                       for c in payload["criteria"]]
            if role == "tester":
                result["edits"][0]["path"] = common.TEST_PREFIX + "1_example.py"
                result["edits"][0]["content"] = """import unittest
from agent_runtime.example import value
class TASK1(unittest.TestCase):
    def test_value(self):
        self.assertEqual(value(), 2)
    def test_type(self):
        self.assertIs(type(value()), int)
"""
                result["bindings"] = [dict(criterion_id="AC-1-1-1", test_id="TASK1:test_value", mode="new_behavior"),
                                      dict(criterion_id="AC-1-1-2", test_id="TASK1:test_type", mode="regression")]
        Path(argv[argv.index("--output-last-message")+1]).write_bytes(canonical(result))
        usage = dict(input_tokens=1234, cached_input_tokens=45, output_tokens=56)
        return sp.CompletedProcess(argv, 0, canonical(dict(type="turn.completed", usage=usage)), b"")


def fixture_container(argv, root):
    program = argv[4]
    value = 2 if "return 2" in (root / SOURCE).read_text() else 1
    if program == RUNNER:
        suite = ET.Element("testsuite")
        for i in range(79):
            ET.SubElement(suite, "testcase", classname="Baseline", name=f"test_{i}")
        if list(root.glob(common.TEST_SCOPE)):
            ET.SubElement(suite, "testcase", classname="TASK1", name="test_type")
            behavior = ET.SubElement(suite, "testcase", classname="TASK1", name="test_value")
            if value != 2:
                ET.SubElement(behavior, "failure").text = "AssertionError"
        (root / "results").mkdir(exist_ok=True)
        ET.ElementTree(suite).write(root / "results/codex49-v8.xml")
        return sp.CompletedProcess(argv, int(bool(suite.findall(".//failure"))), b"", b"")
    if program == CLI_PROBE:
        return sp.CompletedProcess(argv, 0, b"ROLE_AUDIT_OK\n", b"")
    if program == HOLDOUT:
        return sp.CompletedProcess(argv, 0, canonical(dict.fromkeys(CHECKS, True)), b"")
    assert program == probes.OBSERVER and argv[5] == CHECK["program"]
    return sp.CompletedProcess(argv, 0, canonical(dict(value={"n": value*int(argv[6])}, calls=["fixture"])), b"")


class ExperimentTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        product = self.root / "product"
        build_product(product)
        (product / "agent_runtime").mkdir()
        (product / SOURCE).write_text("def value():\n    return 1\n")
        common.git(product, "add", SOURCE)
        common.git(product, "commit", "-qm", "Example")
        common.git(product, "branch", "-m", common.BRANCH)
        self.base = common.git(product, "rev-parse", "HEAD")
        for module in (common, trial, sessions, investigation, probes, delivery, report):
            stack.enter_context(patch.object(module, "BASE", self.base))
        self.run = trial.Trial(self.root, self.root, "a"*40)
        self.run.inputs.mkdir()
        image = "local/python@sha256:" + "1"*64
        policy = trial.configuration(product, sys.executable, image, common.DELIVERY_LIMIT)
        proof = dict(passed=True)
        common.save(self.run.home / "baseline.json", proof)
        meta = dict(program=self.run.program, base=self.base, objective=common.OBJECTIVE, image=image,
                    codex=sys.executable, seed="seed", policy=common.digest(policy), total=320000,
                    baseline=common.digest(proof))
        common.save(self.run.ready, meta)
        trial.TokenBudget(self.root/"budget.json", 320000, trial.ROLE_LIMITS,
                          overhead=10000, output_reserve=2000, scope=common.digest(meta))
        self.provider = SyntheticCLI()
        self.log = stack.enter_context(redirect_stdout(io.StringIO()))
        stack.enter_context(patch("agent_runtime.reasoning.run", side_effect=self.provider))
        stack.enter_context(patch.object(Reasoning, "preflight"))
        stack.enter_context(patch.object(Verification, "preflight"))
        stack.enter_context(patch.object(Verification, "command", side_effect=fixture_container))
        self.confirm = stack.enter_context(patch("experiments.v8.sessions.confirm"))
        stack.enter_context(patch("experiments.v8.delivery.confirm"))
        stack.enter_context(patch("experiments.v8.investigation.confirm"))

    def command(self, *args):
        cli.execute(self.run, cli.arguments(args))

    def test_blind_audits_shared_check_local_git_and_cli_approval(self):
        self.command("audit")
        a, a2, b, b2 = self.provider.payloads
        self.assertEqual((a["sources"], b["sources"]), ({}, {}))
        self.assertEqual(a["inventory"], b["inventory"])
        self.assertNotIn("private-audit_a", str((b, b2)))
        self.assertNotIn("private-audit_b", str((a, a2)))
        self.assertNotIn("table_shape", str(self.provider.payloads))
        self.assertEqual(investigation.audits(self.run)[1], {"A1": ["A1", "B1"]})
        self.command("draft")
        self.assertEqual(list(self.provider.payloads[-1]["cases"]), ["A1"])
        self.command("verify")
        with self.assertRaises(SystemExit):
            self.command("decide", "--as-planned")
        self.command("oppose")
        self.assertEqual(set(self.provider.payloads[-1]["cases"]), {"A1", "B1"})
        self.command("plan")
        self.assertEqual(len(self.provider.payloads), 6)
        with self.assertRaises(SystemExit):
            self.command("decide", "--ids", "B1", "--reason", "No evidence transfer")
        self.command("decide", "--as-planned")
        with self.assertRaises(SystemExit):
            self.command("develop")
        self.command("approve-plan")
        self.command("develop")
        state = self.run.engine().state
        self.assertEqual(state["status"], "NEEDS_DECISION", self.log.getvalue())
        with self.assertRaises(SystemExit):
            self.command("approve")
        with self.assertRaises(SystemExit):
            self.command("report")
        count = len(self.provider.payloads)
        self.command("diff")
        self.command("approve")
        self.command("resume")
        self.command("report")
        self.command("inspect", "--probes", "--details")
        self.assertEqual(count, len(self.provider.payloads))
        output = common.read(self.root / "comparison.json")
        self.assertEqual(output["budget"]["charged"], count*(1234+56))
        self.assertEqual(output["selected_targets_met"], ["A1"])
        self.assertNotEqual(output["revision"], self.base)
        self.assertEqual(common.git(self.run.product, "rev-parse", "HEAD"), self.base)

    def test_rejected_check_gets_opposition_and_separate_measurement(self):
        self.provider.blocked = True
        for step in ("audit", "draft", "verify", "oppose"):
            self.command(step)
        self.assertEqual(self.provider.payloads[-1]["cases"]["A1"]["disposition"], "defer")
        self.command("plan")
        cases = investigation.assessment(self.run)
        self.assertTrue(cases["A1"]["eligible"])
        self.assertFalse(cases["A1"]["recommended"])
        with self.assertRaises(SystemExit):
            self.command("decide", "--ids", "A1")
        self.command("decide", "--none")
        self.command("report")
        self.assertEqual(common.read(self.root/"comparison.json")["revision"], self.base)
        with self.assertRaises(SystemExit):
            self.command("decide", "--ids", "A1", "--reason", "too late")

    def test_rate_limit_restart_and_only_explicit_replacement(self):
        self.run.cooldown.clock = lambda: 10
        self.provider.failure = True
        with self.assertRaises(Unavailable):
            self.command("audit", "--only", "A")
        self.provider.failure = False
        with self.assertRaises(Closed):
            self.command("audit", "--only", "B")
        self.run.cooldown.clock = lambda: 10000
        with self.assertRaises(SystemExit):
            self.command("audit", "--only", "A")
        self.assertEqual(len(self.provider.payloads), 1)
        self.command("audit", "--only", "B", "--one")
        self.command("audit", "--only", "A", "--one", "--retry-unknown")
        self.confirm.assert_called_once()
        self.assertEqual(len(self.provider.payloads), 3)
        self.command("audit")
        budget = self.run.budget.report()
        self.assertEqual((budget["unknown"], budget["recorded"]), (1, 4))
        self.assertGreater(budget["estimated_tokens"], 0)


    def test_prepare_checks_both_parents_and_tree_before_running_baseline(self):
        product = self.run.product
        common.git(product, "checkout", "-qb", "candidate")
        (product / "new").write_text("candidate")
        common.git(product, "add", "new")
        common.git(product, "commit", "-qm", "Second parent")
        candidate = common.git(product, "rev-parse", "HEAD")
        common.git(product, "checkout", "-q", common.BRANCH)
        common.git(product, "merge", "--no-ff", "-qm", "V5", candidate)
        tip = common.git(product, "rev-parse", "HEAD")
        old = self.root / "previous"
        bare = old / "state/product.git"
        bare.parent.mkdir(parents=True)
        common.git(self.root, "clone", "-q", "--bare", str(product), str(bare))
        work = self.root / "new"
        work.mkdir()
        run = trial.Trial(work, self.root, "b"*40)
        with ExitStack() as stack:
            for field, value in dict(BASE=tip, PARENT=candidate, FIRST_PARENT=self.base, PREVIOUS=old,
                                     LOGIN=self.root).items():
                stack.enter_context(patch.object(trial, field, value))
            stack.enter_context(patch.object(trial.shutil, "which", return_value=sys.executable))
            original_command = common.command

            def command(*args):
                if args[0] == "podman":
                    return "local/python@sha256:" + "1"*64
                if args[0] == sys.executable:
                    return "synthetic"
                return original_command(*args)

            stack.enter_context(patch.object(trial, "command", side_effect=command))
            real_run = sp.run
            stack.enter_context(patch.object(sp, "run", side_effect=lambda argv, **kw:
                sp.CompletedProcess(argv, 0) if argv[0] == "podman" else real_run(argv, **kw)))
            with patch.object(trial, "PARENT", self.base), self.assertRaises(SystemExit):
                run.bootstrap(True)
            self.assertFalse(run.product.exists())
            run.bootstrap(True)
            run.bootstrap(False)
            self.assertEqual(common.git(run.product, "rev-parse", "HEAD"), tip)
            self.assertEqual(common.git(bare, "rev-parse", "HEAD"), tip)
            self.assertFalse(common.git(run.product, "remote"))
            self.assertEqual(run.budget.report()["charged"], 0)
            self.assertEqual(self.provider.payloads, [])

    def test_ledger_rollback_is_detected_before_next_investigator(self):
        ledger = self.root / "budget.json"
        previous = ledger.read_bytes()
        self.command("audit", "--only", "A")
        ledger.write_bytes(previous)
        with self.assertRaises(Closed):
            self.command("audit", "--only", "B")
        self.assertEqual(len(self.provider.payloads), 2)

    def test_unknown_delivery_requires_separate_owner_action_and_replacement(self):
        for step in ("audit", "draft", "verify", "oppose", "plan"):
            self.command(step)
        self.command("decide", "--as-planned")
        self.command("approve-plan")
        self.provider.failure = True
        self.run.cooldown.clock = lambda: 5
        self.command("develop", "--one")
        self.assertEqual(self.run.engine().state["status"], "BLOCKED_POLICY")
        self.provider.failure = False
        with self.assertRaises(Closed):
            self.command("retry-delivery")
        self.run.cooldown.clock = lambda: 5000
        count = len(self.provider.payloads)
        self.command("retry-delivery")
        self.assertEqual(len(self.provider.payloads), count)
        self.command("develop", "--one")
        self.assertEqual(len(self.provider.payloads), count+1, self.log.getvalue())
        self.assertEqual(self.run.budget.report()["unknown"], 1)
        self.assertEqual(self.run.engine().state["phase"], "baseline")

    def test_bad_anchor_is_deferred_to_opposition_without_blocking_a_valid_case(self):
        self.provider.bad_anchor = True
        for step in ("audit", "draft", "verify", "oppose", "plan"):
            self.command(step)
        self.assertEqual(list(self.provider.payloads[-2]["cases"]), ["A1"])
        self.assertEqual(self.provider.payloads[-1]["cases"]["B1"]["disposition"], "defer")
        cases = investigation.assessment(self.run)
        self.assertTrue(cases["A1"]["recommended"])
        self.assertFalse(cases["B1"]["eligible"])
        self.assertEqual(cases["B1"]["review"]["id"], "B1")
