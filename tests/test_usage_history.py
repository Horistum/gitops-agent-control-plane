"""Exercise the public project CLI against private, retained usage records."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.io import atomic_json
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

    def save_run(self, key, day, usage):
        root = self.project.home / "runs" / key
        root.mkdir(mode=0o700)
        request = {"run_id": key, "kind": "model", "payload": {"phase": "developer"}}
        output = {"usage": usage}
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
