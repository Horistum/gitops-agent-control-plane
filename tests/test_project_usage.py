"""Accounting at the operator boundary, including reservations without a row."""
import copy
import re
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.controller import Controller
from agent_runtime.io import Closed, NotDispatched, Unavailable, atomic_json
from agent_runtime.project_status import usage_table
from agent_runtime.service import RunService
from agent_runtime.store import Store
from control_plane_core import fingerprint
from runtime_support import build_product, goal, policy, proposal


class ProjectUsageTests(unittest.TestCase):
    def make_run(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        product = root / "product"
        build_product(product)
        return Controller.start(root / "state", policy(product), goal(), trusted_local=True)

    def test_equal_reservations_report_unknown_and_not_dispatched_separately(self):
        for error, unknown, unsent in ((NotDispatched("spawn"), 0, 1), (Unavailable("timeout"), 1, 0)):
            with self.subTest(error=type(error)):
                engine = self.make_run()
                with patch.object(engine.reasoning, "execute", side_effect=error):
                    engine.tick()
                service = RunService(engine.root)
                report = service.usage()
                before = copy.deepcopy(report)
                out = usage_table(report)
                self.assertEqual(before, report)
                self.assertEqual(report["calls"], [])
                for label, count in (("Reserved calls", 1), ("Recorded calls", 0),
                                     ("Unknown outcomes", unknown), ("Not dispatched", unsent)):
                    self.assertEqual(re.findall(r"^" + label + r" +(\d+)$", out, re.M), [str(count)])

    def test_partial_values_and_zero_are_distinct_from_absence(self):
        engine = self.make_run()
        with patch.object(engine.reasoning, "execute", side_effect=lambda payload: {
                "result": proposal(payload), "usage": {"input_tokens": 0} if payload["phase"] == "discovery" else {}}):
            for _ in range(3):
                engine.tick()
        text = usage_table(RunService(engine.root).usage())
        self.assertIn("discovery | 1 | 0 | - | -", text)
        self.assertIn("architect | 1 | - | - | -", text)
        self.assertIn("Total | 2 | 0 (1/2) | - | -", text)

    def test_read_only_usage_rejects_replaced_consumed_receipt(self):
        engine = self.make_run()
        engine.tick()
        store = Store(engine.root)
        key, = store.state["receipts"]
        receipt = store.read_receipt(key)
        path = engine.root / "receipts" / (key + ".json")
        receipt["output"]["usage"] = {"input_tokens": 100}
        receipt["output_hash"] = fingerprint(receipt["output"])
        atomic_json(path, receipt)
        before = path.read_bytes()
        with self.assertRaisesRegex(Closed, "Consumed receipt"):
            RunService(engine.root).usage()
        self.assertEqual(before, path.read_bytes())
        for record in (None, {}, {"kind": "verify", "output_hash": receipt["output_hash"]}):
            store.state["receipts"][key] = record
            store.save()
            with self.assertRaisesRegex(Closed, "Consumed receipt"):
                RunService(engine.root).usage()
