"""Reproduce the observed late-arrival and null/partial cases with a trusted CLI peer."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from agent_runtime import PROFILE
from scripts.history_trials.run import production_driver


# Run real Store and usage_report in a fresh process. Only this small consumer
# varies, so the two checks exercise actual file visibility and accounting.
CLI = '''
import os
import json
from pathlib import Path
import sys
from .store import Store
from .io import Closed
from .usage import usage_report


class Reader(Store):
    def __init__(self, path):
        super().__init__(path)
        self.unsent = set()
        for intent in self.state.get("abandoned_effects", []) + [self.state.get("pending")]:
            if intent and intent["dispatch_state"] == "not_started":
                key = intent["id"]
                if (path / "receipts" / (key + ".json")).exists():
                    raise Closed("early")
                self.unsent.add(key)

    def read_receipt(self, key):
        if key in self.unsent:
            raise Closed("late")
        return super().read_receipt(key)


def main():
    directory, = (Path(os.environ["XDG_STATE_HOME"]) / "agentctl").glob("*/runs")
    rows = []
    for path in directory.iterdir():
        try:
            store = Reader(path)
            state = store.state
            if "--status" in sys.argv and state["status"] != sys.argv[sys.argv.index("--status")+1]:
                continue
            report = usage_report(store)
        except Closed:
            print("Stopped.", file=sys.stderr)
            return 2
        fields = ("input_tokens", "output_tokens")
        counters = ("reserved_calls", "recorded_calls", "unknown_outcomes", "not_dispatched")
        row = {key: state[key] for key in ("run_id", "updated_at", "status")}
        row.update({name: report[name] for name in counters})
        counts = report["token_observations"]
        values = [report["reported_tokens"][name] for name in fields if counts[name]]
        row["reported_tokens"] = sum(values) if values else None
        row["partial"] = bool(row["unknown_outcomes"]) or any(counts[f] < row["recorded_calls"] for f in fields)
        rows.append(row)
    rows.sort(key=lambda r: r["updated_at"], reverse=True)
    total = {name: sum(r[name] for r in rows) for name in counters}
    values = [r["reported_tokens"] for r in rows if r["reported_tokens"] is not None]
    total.update(reported_tokens=sum(values) if values else None, partial=any(r["partial"] for r in rows))
    if "--json" in sys.argv:
        print(json.dumps(dict(runs=rows, totals=total)))
    else:
        for r in rows + [total]:
            prefix = ["Total"] if r is total else [r[k] for k in ("run_id", "updated_at", "status")]
            tokens = r["reported_tokens"]
            marker = r["partial"]
            print(*prefix, *(r[k] for k in counters), tokens if tokens is not None else "-", "partial" if marker else "")
    return 0
'''


class CliPeer(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        package = self.root / "agent_runtime"
        package.mkdir()
        repo = Path(__file__).resolve().parents[1]
        (package / "__init__.py").write_text(
            f"import sys\nsys.path.append({str(repo)!r})\n__path__.append({str(repo / 'agent_runtime')!r})\n"
            f"PROFILE = {PROFILE!r}\n")
        self.cli = package / "project_cli.py"
        self.driver = production_driver()

    def check(self, name, source, code):
        self.cli.write_text(source)
        result = subprocess.run([sys.executable, "-IBS", "-c", self.driver.script, "--identify", "--only", name],
                                cwd=self.root, capture_output=True, timeout=100, text=True)
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.stdout, {0: "HISTORY_SUBSET_PASSED " + name + "\n", 1: name + "\n", 2: ""}[code])


class OfflineChecks(CliPeer):
    def test_isolated_late_visibility_guard_and_unavailable_injection(self):
        name = "test_late_receipt"
        self.check(name, CLI, 0)
        self.check(name, CLI.replace('raise Closed("late")', 'pass'), 1)
        # A wrapper that never calls the pinned entry point cannot prove a difference.
        self.check(name, CLI.replace('report = usage_report(store)',
                                     'report = usage_report(store) if not sys.getprofile() else None'), 2)

    def test_missing_partial_marker_on_null_is_detected_in_each_text_position(self):
        self.check("test_partial", CLI, 0)
        for condition in ("r is total", "r is not total"):
            mutation = CLI.replace('marker = r["partial"]',
                                   f'marker = r["partial"] and (tokens is not None or {condition})')
            self.check("test_partial", mutation, 1)
