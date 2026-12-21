from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import tour


class TourTests(unittest.TestCase):
    def test_tour_runs_both_fixtures_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [str(tour.ROOT / "scripts" / "agentctl"), "tour"],
                cwd=directory,
                env={**os.environ, "TMPDIR": directory},
                text=True, capture_output=True, timeout=120,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(list(Path(directory).iterdir()), [])
        self.assertIn("Deterministic fixtures", result.stdout)
        self.assertIn("+def greet(", result.stdout)
        self.assertIn("COMPLETED", result.stdout)
        self.assertIn(".agent-control/architecture.md", result.stdout)
        self.assertIn("BLOCKED_POLICY", result.stdout)
        self.assertIn("proposal violated write authority", result.stdout)
        self.assertIn("Both outcomes verified", result.stdout)

    def test_unexpected_status_fails_the_command(self):
        result = {"label": "happy-path", "status": "BLOCKED_POLICY"}
        with patch.object(tour, "run_request", return_value=result) as run:
            with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                self.assertEqual(tour.main([]), 1)
            self.assertFalse(run.call_args.args[2].exists())
        self.assertIn("expected COMPLETED", err.getvalue())
        self.assertNotIn("Both outcomes verified", out.getvalue())

    def test_postmerge_checks_on_a_different_commit_do_not_count(self):
        result = {
            "goal_satisfied": True,
            "merge_sha": "merged",
            "evidence_directory": ".",
        }
        evidence = {
            "tested_sha": "other",
            "merge_sha": "merged",
            "passed": True,
            "controller_probes_passed": True,
        }
        with patch.object(tour, "scenario", return_value=result), redirect_stdout(StringIO()):
            with patch.object(tour, "load_json", return_value=evidence):
                with self.assertRaisesRegex(ValueError, "no verified merge"):
                    tour.show_merge(Path("."))

    def test_block_after_merge_is_not_a_success(self):
        result = {
            "label": "forbidden-path",
            "status": "BLOCKED_POLICY",
            "candidate_sha": None,
            "merge_sha": "unexpected",
        }
        with patch.object(tour, "run_request", return_value=result), redirect_stdout(StringIO()):
            with self.assertRaisesRegex(ValueError, "protected edit"):
                tour.show_block(Path("."))
