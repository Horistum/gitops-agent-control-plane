"""Operational storage bounds, immutable attempt records and effect replay."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from agent_runtime.actions import action
from agent_runtime.backup import backup, restore
from agent_runtime.controller import Controller
from agent_runtime.io import Closed, atomic_json, read_json
from agent_runtime.store import Store
from agent_runtime.usage import usage_report
from runtime_support import InProcessProvider, build_product, goal, policy


class RunStorageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "run"

    def store(self):
        result = Store(self.root, {"run_id": "run", "effect_epoch": 1,
                                  "runtime_hash": "runtime", "policy_hash": "policy",
                                  "model_calls": 0, "policy": {"limits": {"model_calls": 1}},
                                  "pending": None, "archive": []})
        result.save()
        return result

    def test_legacy_attempts_move_on_save_and_do_not_rewrite_on_subsequent_ticks(self):
        store = self.store()
        expected = [{"id": str(i), "evidence": "receipt" * 1000} for i in range(4)]
        atomic_json(store.path, {**store.state, "archive": expected})
        legacy = Store(self.root)
        self.assertEqual(legacy.state["archive"], expected)
        with patch("agent_runtime.store.MAX_STATE_BYTES", 1000):
            legacy.save()
            self.assertLess(store.path.stat().st_size, 1000)
            self.assertEqual(len(read_json(store.path)["archive_v1"]), 4)
            restored = Store(self.root)
            self.assertEqual(restored.state["archive"], expected)
            with patch("agent_runtime.archive.atomic_json", side_effect=AssertionError("rewrote history")):
                restored.save()

    def test_bad_index_or_missing_moved_or_modified_attempt_stops_loading(self):
        store = self.store()
        store.state["archive"] = [{"id": "a"}, {"id": "b"}]
        store.save()
        saved = read_json(store.path)
        refs = saved["archive_v1"]
        for invalid in ({"archive_v1": refs[::-1]}, {"archive_v1": ["../x"]},
                        {"archive": []}, {"run_id": "other"}):
            atomic_json(store.path, {**saved, **invalid})
            with self.assertRaises(Closed):
                Store(self.root)
        atomic_json(store.path, saved)
        item = self.root / "archive" / (refs[0] + ".json")
        atomic_json(item, {"id": "wrong"})
        with self.assertRaisesRegex(Closed, "provenance"):
            Store(self.root)
        item.unlink()
        with self.assertRaisesRegex(Closed, "Missing archived"):
            Store(self.root)

    def test_state_limit_counts_newline_and_preserves_last_good_checkpoint(self):
        store = self.store()
        before = store.path.read_bytes()
        with patch("agent_runtime.store.MAX_STATE_BYTES", len(before) - 1):
            with self.assertRaisesRegex(Closed, "size budget"):
                store.save()
        self.assertEqual(before, store.path.read_bytes())
        self.assertEqual(Store(self.root).state, store.state)
        with patch("agent_runtime.store.MAX_STATE_BYTES", len(before)):
            store.save()
            self.assertEqual(Store(self.root).state, store.state)

    def test_interrupted_archive_publish_reuses_blob_and_keeps_old_checkpoint(self):
        store = self.store()
        store.state["archive"].append({"id": "new"})
        with patch("agent_runtime.store.atomic_json", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                store.save()
        self.assertEqual(Store(self.root).state["archive"], [])
        self.assertEqual(len(list((self.root / "archive").glob("*.json"))), 1)
        with patch("agent_runtime.archive.atomic_json", side_effect=AssertionError("rewrote blob")):
            store.save()
        self.assertEqual(Store(self.root).state["archive"], [{"id": "new"}])

    def test_archive_headroom_checked_before_dispatch(self):
        store = self.store()
        store.state["archive"].append({"id": "previous"})
        store.save()
        restored = Store(self.root)
        perform = Mock()
        with patch.multiple("agent_runtime.archive", MAX_ATTEMPT_BYTES=100, MAX_ARCHIVE_BYTES=100):
            with self.assertRaisesRegex(Closed, "archive headroom"):
                restored.effect("model", {}, perform)
        perform.assert_not_called()
        self.assertEqual(restored.state, Store(self.root).state)

    def test_no_reservation_or_dispatch_without_request_and_state_headroom(self):
        store = self.store()
        perform = Mock()
        for limit in ({"MAX_RECEIPT_BYTES": 800}, {"MAX_STATE_BYTES": 2048}):
            with patch.multiple("agent_runtime.store", **limit), self.assertRaises(Closed):
                store.effect("model", {"phase": "discovery", "body": "x" * 500}, perform)
            self.assertIsNone(store.state["pending"])
            self.assertEqual(store.state["model_calls"], 0)
            self.assertEqual(Store(self.root).state, store.state)
        perform.assert_not_called()

    def test_terminal_oversize_verification_receipt_replays_after_crash(self):
        store = self.store()
        perform = Mock(return_value={"passed": True, "junit": "x" * 4000})
        store.after_receipt = Mock(side_effect=InterruptedError)
        with patch("agent_runtime.store.MAX_RECEIPT_BYTES", 2048):
            with self.assertRaises(InterruptedError):
                store.effect("verify", {}, perform)
            recovered = Store(self.root)
            failure = recovered.effect("verify", {}, perform)
            self.assertEqual(failure["verification_error"]["code"], "VERIFICATION_RESULT_TOO_LARGE")
            self.assertNotIn("passed", failure)
            self.assertIsNone(recovered.state["pending"])
            self.assertEqual(recovered.read_receipt(recovered.last_effect_id)["output"], failure)
            perform.assert_called_once()

    def test_large_provider_response_is_counted_once_and_never_accepted(self):
        store = self.store()
        perform = Mock(return_value={"result": "x" * 4000})
        with patch("agent_runtime.store.MAX_RECEIPT_BYTES", 2048):
            for _ in range(2):
                with self.assertRaisesRegex(Closed, "durable receipt limit"):
                    store.effect("model", {"phase": "discovery"}, perform)
                self.assertIsNone(store.state["pending"])
                store.save()
                store = Store(self.root)
            report = usage_report(store)
            self.assertEqual((report["reserved_calls"], report["protocol_errors"]), (1, 1))
            self.assertEqual(report["unknown_outcomes"], 0)
            perform.assert_called_once()

    def test_backup_restore_preserves_external_attempts_across_items(self):
        product = self.root.parent / "product"
        build_product(product, two=True)
        engine = Controller.start(self.root, policy(product), goal(two=True), trusted_local=True)
        engine.reasoning = InProcessProvider()
        for _ in range(40):
            if engine.tick()["completed"] == ["TASK-1"]:
                break
        self.assertEqual(engine.state["completed"], ["TASK-1"])
        action(self.root, "pause")
        output = self.root.parent / "backup.zip"
        with patch("agent_runtime.backup.MAX_MANIFEST_BYTES", 1), self.assertRaises(Closed):
            backup(self.root, output)
        self.assertFalse(output.exists())
        backup(self.root, output)
        target = self.root.parent / "restored"
        restore(output, target)
        restored = Controller(target, reasoning=InProcessProvider())
        self.assertEqual(restored.state["archive"], Store(self.root).state["archive"])
        action(target, "continue")
        for _ in range(40):
            if restored.tick()["status"] != "RUNNING":
                break
        self.assertEqual(restored.state["status"], "COMPLETED")
        self.assertEqual(restored.state["completed"], ["TASK-1", "TASK-2"])
