"""Exercise the public project CLI against private, retained usage records."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.io import atomic_json, read_json
from agent_runtime.project import Project
from agent_runtime.project_cli import main
from control_plane_core import fingerprint


class HistoricalUsageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        env = patch.dict(os.environ, XDG_STATE_HOME=str(root / "state"))
        env.start()
        self.addCleanup(env.stop)
        product = root / "product"
        product.mkdir()
        self.project = Project(product)
        self.project.home.parent.mkdir(mode=0o700, parents=True)
        atomic_json(self.project.settings, {"schema": 1})
        (self.project.home / "runs").mkdir(mode=0o700)
        self.older, self.current = "a" * 32, "b" * 32
        self.save_run(self.older, "01", {"input_tokens": 13, "cached_input_tokens": 8, "output_tokens": 4})
        self.save_run(self.current, "02", {"input_tokens": 0})
        atomic_json(self.project.current, {"run": self.current})
        self.run = self.project.home / "runs" / self.current
        self.state = read_json(self.run / "state.json")

    def save_run(self, key, day, usage):
        root = self.project.home / "runs" / key
        root.mkdir(mode=0o700)
        request = {"run_id": key, "kind": "model", "attempt": 1, "epoch": 1,
                   "payload": {"phase": "developer", "task": {}, "sources": {}}}
        output = {"usage": usage, "result": {"verdict": "ready"}}
        identity = fingerprint(request)
        atomic_json(root / "receipts" / (identity + ".json"),
                    {"request": request, "output": output, "output_hash": fingerprint(output)})
        policy = {"product": str(self.project.product), "publication": {"kind": "local"},
                  "execution": {"kind": "podman"}, "auto_merge_ceiling": "none", "path_syntax": "segments-v2"}
        atomic_json(root / "state.json", {
            "run_id": key, "policy": policy, "model_calls": 1, "status": "COMPLETED",
            "goal": {"objective": "Review usage"}, "updated_at": f"2026-03-{day}T08:30:00+00:00",
            "receipts": {identity: {"kind": "model", "output_hash": fingerprint(output)}},
        })

    def invoke(self, *args):
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(main([*args, "--product", str(self.project.product)]), 0)
        return out.getvalue()

    def assert_blocked(self, *, commands=("usage",), **changes):
        atomic_json(self.run / "state.json", {**self.state, **changes})
        def snapshot():
            return {p: (p.lstat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                    for p in self.run.rglob("*")}
        before = snapshot()
        for command in commands:
            for args in ([], ["--json"]):
                with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                    code = main([command, "--product", str(self.project.product), *args])
                self.assertEqual(code, 2)
                self.assertEqual(out.getvalue(), "")
                self.assertNotIn("PRIVATE", err.getvalue())
                self.assertNotIn("Traceback", err.getvalue())
        self.assertEqual(before, snapshot())

    def test_strict_counters_and_structural_metadata(self):
        for field, value in (("model_calls", True), ("model_calls", 1.0), ("revision", -1),
                             ("ci_wait_seconds", False), ("completed", {}), ("human_actions", [None]),
                             ("receipts", []), ("abandoned_effects", {}), ("abandoned_effects", [None]),
                             ("pending", []), ("pending", {})):
            with self.subTest(field=field, value=value):
                self.assert_blocked(**{field: value})

    def test_intents_are_distinct_bound_reservations_in_both_reports(self):
        baseline = json.loads(self.invoke("context", "--json"))
        self.assertEqual([row["verdict"] for row in baseline["calls"]], ["ready"])
        key, = self.state["receipts"]
        record = read_json(self.run / "receipts" / (key + ".json"))
        row = dict(id=key, kind="model", request=record["request"])
        for invalid in (row, dict(row, id="../PRIVATE/" + key)):
            with self.subTest(invalid=invalid):
                self.assert_blocked(pending=invalid, commands=("usage", "context"))
        for invalid in (dict(row, id="c" * 64), dict(row, id="c" * 64, request=None),
                        dict(id="d" * 64, kind="model", dispatch_state="PRIVATE")):
            with self.subTest(invalid=invalid):
                self.assert_blocked(pending=invalid, model_calls=2, commands=("usage", "context"))
        self.assert_blocked(receipts={}, pending=dict(id=key, kind="verify"), model_calls=0)
        pending = dict(id="c" * 64, kind="model")
        self.assert_blocked(pending=pending, abandoned_effects=[pending], model_calls=3)

    def test_historical_pending_without_request_and_durable_pending_are_distinct(self):
        key, = self.state["receipts"]
        atomic_json(self.run / "state.json", {**self.state, "receipts": {}, "model_calls": 4,
                    "pending": dict(kind="model", id=key), "abandoned_effects": [
                        dict(kind="model", id="a" * 64),
                        dict(kind="model", id="b" * 64, dispatch_state="started"),
                        dict(kind="model", id="c" * 64, dispatch_state="not_started")]})
        report = json.loads(self.invoke("usage", "--json"))
        self.assertEqual([report[k] for k in ("recorded_calls", "unknown_outcomes", "not_dispatched")],
                         [1, 2, 1])
        self.assertEqual(report["calls"][0]["effect_id"], key)
        self.assertEqual(report["token_observations"]["input_tokens"], 1)

    def test_invalid_receipt_metadata_rejected_even_with_matching_hashes(self):
        policy = dict(self.state["policy"], reasoning={"kind": "codex"})
        for request_changes, output_changes in (
                ({"item": ["PRIVATE"]}, {}), ({"attempt": True}, {}),
                ({"payload": {"phase": {"PRIVATE": 1}}}, {}), ({}, {"provider": ["PRIVATE"]}),
                ({}, {"protocol_error": {"PRIVATE": 1}}),
                ({}, {"provider": {"codex_usage_details": {"reasoning_output_tokens": True}}}),
                ({}, {"provider": {"codex_usage_details": {"PRIVATE": 2}}}),
                ({}, {"provider": {"codex_usage_details": {"reasoning_output_tokens": 2}},
                      "usage": {"output_tokens": 8, "reasoning_output_tokens": 1}})):
            request = {"kind": "model", "run_id": self.current, "payload": {"phase": "tester"},
                       **request_changes}
            output = {"usage": {"output_tokens": 1}, **output_changes}
            key, digest = fingerprint(request), fingerprint(output)
            atomic_json(self.run / "receipts" / (key + ".json"),
                        {"request": request, "output": output, "output_hash": digest})
            with self.subTest(request=request, output=output):
                self.assert_blocked(receipts={key: dict(kind="model", output_hash=digest)}, policy=policy)

    def test_symlinked_directory_and_dangling_intent_are_not_valid_evidence(self):
        folder = self.run / "receipts"
        alias = folder / ("d" * 64 + ".json")
        alias.symlink_to(self.run / "PRIVATE")
        self.assert_blocked(pending=dict(kind="model", id="d" * 64), model_calls=2)
        folder.rename(self.run / "PRIVATE")
        folder.symlink_to(self.run / "PRIVATE", target_is_directory=True)
        self.assert_blocked(commands=("usage", "context"))

    def test_historical_totals_are_isolated_from_the_current_run(self):
        history = self.invoke("history")
        self.assertIn(self.older, history)
        self.assertIn(self.current, history)
        self.assertRegex(self.invoke("usage", "--run-id", self.older), r"(?m)^Reported tokens +17$")
        self.assertRegex(self.invoke("usage"), r"(?m)^Reported tokens +0 \(partial\)$")

    def test_text_inspection_preserves_receipts_and_structured_output(self):
        def contents():
            return {p: p.read_bytes() for p in self.project.home.rglob("*") if p.is_file()}
        before = contents()
        args = ("usage", "--run-id", self.older)
        structured = self.invoke(*args, "--json")
        self.assertEqual(json.loads(structured)["reported_tokens"],
                         {"input_tokens": 13, "cached_input_tokens": 8, "output_tokens": 4})
        self.invoke(*args)
        self.assertEqual(self.invoke(*args, "--json"), structured)
        self.assertEqual(contents(), before)
