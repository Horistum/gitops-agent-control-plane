"""Codex CLI token accounting from turn.completed through durable observations."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.actions import action
from agent_runtime.backup import backup, restore
from agent_runtime.controller import Controller
from agent_runtime.io import Closed, canonical
from agent_runtime.reasoning import Reasoning
from agent_runtime.service import RunService
from agent_runtime.store import Store
from agent_runtime.usage import codex_usage, usage_report, validate_usage
from runtime_support import build_product, goal, policy, proposal


PORTABLE = {"input_tokens": 157, "cached_input_tokens": 120, "output_tokens": 40}
DETAILS = {"cache_write_input_tokens": 11, "reasoning_output_tokens": 17}
# JSONL Usage in openai/codex rust-v0.153.4, codex-rs/exec/src/exec_events.rs.
CLI_USAGE = {**PORTABLE, **DETAILS}


def completed(argv, *, data, usage=CLI_USAGE, **kwargs):
    payload = json.loads(data)["input"]
    output = Path(argv[argv.index("--output-last-message") + 1])
    output.write_bytes(canonical(proposal(payload)))
    event = {"type": "turn.completed", "usage": usage}
    return subprocess.CompletedProcess(argv, 0, canonical(event) + b"\n", b"")


class CodexUsageTests(unittest.TestCase):
    def start(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        product = root / "product"
        build_product(product)
        config = policy(product)
        config["reasoning"] = {"kind": "codex", "argv": [sys.executable], "model": "",
                               "codex_home": str(root / "test-home"), "timeout": 30}
        with patch.object(Reasoning, "preflight"):
            return Controller.start(root / "run", config, goal(), trusted_local=True)

    def test_completed_discovery_is_counted_once_and_resumes_at_baseline(self):
        engine = self.start()
        with patch("agent_runtime.reasoning.run", side_effect=completed) as dispatch:
            status = engine.tick()
            self.assertEqual((status["status"], status["phase"]), ("RUNNING", "baseline"))
            service = RunService(engine.root)
            usage = service.usage()
            self.assertEqual(usage["reserved_calls"], 1)
            self.assertEqual(usage["recorded_calls"], 1)
            self.assertEqual(usage["unknown_outcomes"], 0)
            self.assertEqual(usage["reported_tokens"], PORTABLE)
            self.assertEqual(usage["calls"][0]["usage"], PORTABLE)
            self.assertEqual(usage["calls"][0]["provider"]["codex_usage_details"], DETAILS)
            self.assertEqual(service.explain()["usage"]["reported_tokens"], PORTABLE)
            receipt = engine.store.read_receipt(usage["calls"][0]["effect_id"])
            self.assertEqual(receipt["output"]["usage"], PORTABLE)
            self.assertEqual(Controller.resume(engine.root).tick()["phase"], "architect")
            self.assertEqual(dispatch.call_count, 1)

    def test_recovered_stream_preserves_final_usage_and_inert_warning(self):
        engine = self.start()
        def reconnect(argv, **kwargs):
            final = completed(argv, **kwargs)
            final.stdout = (b'{"type":"error","message":"HTTP 429"}\n'
                            b'{"type":"item.completed","item":{"type":"error","severity":"warning"}}\n'
                            + final.stdout)
            return final
        with patch("agent_runtime.reasoning.run", side_effect=reconnect) as dispatch:
            self.assertEqual(engine.tick()["phase"], "baseline")
        dispatch.assert_called_once()
        self.assertEqual(RunService(engine.root).usage()["reported_tokens"], PORTABLE)

    def test_new_and_unknown_tool_families_stop_a_data_only_session(self):
        client = Reasoning({"kind": "codex", "argv": ["codex"], "model": "",
                            "codex_home": "/unused", "timeout": 30})
        for name in ("tool_call", "image_generation", "unreviewed_item"):
            item = {"type": "item.started", "item": {"type": name}}
            with self.subTest(item=name), patch("agent_runtime.reasoning.run",
                    return_value=subprocess.CompletedProcess([], 0, canonical(item), b"")):
                with self.assertRaisesRegex(Closed, "Unexpected effect/tool"):
                    client.execute({"phase": "discovery"})

    def test_legacy_receipt_survives_inspection_backup_and_restore_without_rewrite(self):
        engine = self.start()
        def legacy(payload):
            return {"result": proposal(payload), "usage": dict(CLI_USAGE), "provider": {}}
        with patch.object(engine.reasoning, "execute", side_effect=legacy):
            self.assertEqual(engine.tick()["phase"], "baseline")
        identity, = engine.state["receipts"]
        relative = Path("receipts") / (identity + ".json")
        original = (engine.root / relative).read_bytes()
        service = RunService(engine.root)
        report = service.usage()
        self.assertEqual(report["reported_tokens"], PORTABLE)
        self.assertEqual(report["calls"][0]["provider"]["codex_usage_details"], DETAILS)
        self.assertEqual(service.explain()["usage"]["unknown_outcomes"], 0)
        action(engine.root, "pause")
        archive, restored = engine.root.parent / "run.zip", engine.root.parent / "restored"
        backup(engine.root, archive)
        restore(archive, restored)
        for root in (engine.root, restored):
            self.assertEqual((root / relative).read_bytes(), original)
            self.assertEqual(usage_report(Store(root))["calls"], report["calls"])
        altered = json.loads(original)
        altered["output"]["usage"]["reasoning_output_tokens"] += 1
        (restored / relative).write_bytes(canonical(altered))
        with self.assertRaisesRegex(Closed, "provenance or content"):
            RunService(restored).usage()

    def test_extensions_do_not_relax_portable_command_or_worker_contracts(self):
        with self.assertRaises(Closed):
            validate_usage(CLI_USAGE)
        for reasoning in ({"kind": "command"}, {"kind": "codex", "worker": {}}):
            engine = self.start()
            with patch.object(engine.reasoning, "execute", side_effect=lambda payload: {
                    "result": proposal(payload), "usage": CLI_USAGE}):
                engine.tick()
            engine.state["policy"]["reasoning"] = reasoning
            with self.assertRaisesRegex(Closed, "supported token counters"):
                usage_report(engine.store)

    def test_legacy_three_counters_missing_usage_and_zero_are_distinct(self):
        for counters in ({}, PORTABLE, {"input_tokens": 0}):
            self.assertEqual(codex_usage(counters, {}), (counters, {}))
        zeros = dict.fromkeys(CLI_USAGE, 0)
        self.assertEqual(codex_usage(zeros, {}), (dict.fromkeys(PORTABLE, 0),
                         {"codex_usage_details": dict.fromkeys(DETAILS, 0)}))

    def test_invalid_cli_usage_records_protocol_error_without_poisoning_accounting(self):
        engine = self.start()
        with patch("agent_runtime.reasoning.run", side_effect=lambda *a, **k: completed(
                *a, usage={**CLI_USAGE, "reasoning_output_tokens": True}, **k)):
            engine.tick()
        usage = RunService(engine.root).usage()
        self.assertEqual(usage["protocol_errors"], 1)
        self.assertEqual(usage["calls_without_usage"], 1)
        self.assertEqual(usage["unknown_outcomes"], 0)
        self.assertFalse(usage["calls"][0]["usage"])

    def test_bad_values_and_unknown_fields_stay_invalid(self):
        for counters in (None, [], DETAILS, {**CLI_USAGE, "future": 1},
                         {**CLI_USAGE, "cached_input_tokens": 158},
                         *({**CLI_USAGE, field: bad} for field in CLI_USAGE
                           for bad in (-1, 10**12 + 1, False, 1.5, "12", None))):
            with self.subTest(counters=counters), self.assertRaises(Closed):
                codex_usage(counters, {})
