"""Offline public CLI coverage for history selection, output, privacy and side effects."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from weakref import WeakSet

from agent_runtime.project import Project
from control_plane_core import fingerprint


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "agentctl"

# In a separate process, audit the Python CLI as well as running the shell
# launcher in black-box tests. No credentials or real project state are used.
AUDIT = r"""
import os, sys
sys.path.insert(0, sys.argv.pop(1))
def observe(event, args):
    if event == 'open':
        if not (args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)):
            return
    elif not (event.startswith(('socket.', 'subprocess.', 'os.exec', 'os.spawn')) or
              event in ('os.system', 'os.posix_spawn', 'os.fork', 'os.mkdir', 'os.remove',
                        'os.rmdir', 'os.rename', 'os.link', 'os.symlink', 'os.chmod', 'os.utime')):
        return
    os.write(2, ('Unexpected side effect ' + event).encode())
    os._exit(91)
sys.addaudithook(observe)
from agent_runtime.project_cli import main
sys.exit(main())
"""


class HistoryContract(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="history review ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.product = self.root / "no Git checkout"
        self.product.mkdir()
        state = self.root / "state"
        key = hashlib.sha256(os.fsencode(self.product)).hexdigest()
        self.home = state / "agentctl" / key
        self.runs = self.home / "runs"
        for directory in (state, self.home.parent, self.home, self.runs):
            directory.mkdir(mode=0o700)
        (self.home / "project.json").write_text('{"schema":1}', encoding="utf-8")
        self.env = dict(HOME=str(self.root), XDG_STATE_HOME=str(state),
                        PATH=os.pathsep.join((str(Path(sys.executable).parent), "/usr/bin", "/bin")),
                        LC_ALL="C.UTF-8", PYTHONDONTWRITEBYTECODE="1")
        self.policy = {"product": str(self.product), "publication": {"kind": "local"},
                       "execution": {"kind": "podman"}, "auto_merge_ceiling": "none",
                       "path_syntax": "segments-v2"}
        self.a = self.add("a", "2026-12-01T10:00:00+00:00", "COMPLETED", "oldest")
        self.c = self.add("c", "2026-12-02T10:00:00.001000+00:00", "COMPLETED", "tie C")
        self.b = self.add("b", "2026-12-02T10:00:00.001000+00:00", "COMPLETED",
                          "Žluťoučký 🐟\n'quoted'\t" + "x" * 170 + " FULL END")
        self.d = self.add("d", "2026-12-03T10:00:00+00:00", "RUNNING", "newest")
        self.order = [self.d, self.b, self.c, self.a]

    def add(self, char, timestamp, status, objective):
        row = dict(run_id=char * 32, updated_at=timestamp, status=status, objective=objective)
        folder = self.runs / row["run_id"]
        folder.mkdir(mode=0o700)
        state = dict(run_id=row["run_id"], updated_at=timestamp, status=status,
                     policy=self.policy, goal={"objective": objective, "other": "PRIVATE"},
                     diagnostic={"text": "PRIVATE"}, receipts={})
        (folder / "state.json").write_text(json.dumps(state), encoding="utf-8")
        return row

    def snapshot(self):
        return {str(p.relative_to(self.root)): (p.lstat().st_mode, p.lstat().st_mtime_ns,
                p.read_bytes() if p.is_file() else None) for p in self.root.rglob("*")}

    def invoke(self, *args, success=True, audit=False):
        before = self.snapshot()
        cmd = [sys.executable, "-BIS", "-c", AUDIT, str(ROOT)] if audit else [str(CLI)]
        result = subprocess.run([*cmd, "history", "--product", str(self.product), *args],
                                cwd=self.product, env=self.env, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(self.snapshot(), before, "History changed private state or checkout")
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("unrecognized arguments", result.stderr,
                         "A parser rejection of an unknown option is not a valid test of its value")
        self.assertNotIn("PRIVATE", result.stdout + result.stderr)
        if success:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertGreater(result.returncode, 0, result.stderr)
            self.assertNotEqual(result.returncode, 91, result.stderr)
            self.assertEqual(result.stdout, "", "Invalid input must not emit partial data")
        return result.stdout

    def as_json(self, *args, **kwargs):
        raw = self.invoke("--json", *args, **kwargs)
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            self.fail("history --json did not emit a JSON document")

    @staticmethod
    def text(rows):
        return "".join(f"{r['run_id']} {r['updated_at']} {r['status']} {r['objective'][:160]!r}\n"
                       for r in rows)

    def test_default_text_order_and_truncation(self):
        self.assertEqual(self.invoke(), self.text(self.order))

    def test_json_exact_fields_full_objective_and_ties(self):
        self.assertEqual(self.as_json(), self.order)

    def test_filter_before_limit_and_tie_break(self):
        self.assertEqual(self.as_json("--limit", "2", "--status", "COMPLETED"), [self.b, self.c])
        self.assertEqual(self.invoke("--status", "COMPLETED", "--limit", "1"), self.text([self.b]))

    def test_limit_with_no_filter(self):
        self.assertEqual(self.as_json("--limit", "1"), [self.d])
        self.assertEqual(self.invoke("--limit", "100"), self.text(self.order))
        self.assertEqual(self.as_json("--limit", str(10**80)), self.order)

    def test_limit_retains_only_the_top_rows_but_reads_every_identity(self):
        # Track live objectives, avoiding timing or platform-specific byte thresholds.
        class Objective(str):
            pass

        for key in "9876543210":
            self.add(key, self.d["updated_at"], "RUNNING", key)
        with patch.dict(os.environ, self.env):
            project = Project(self.product)
        original = project._run
        live, seen = WeakSet(), set()

        def observe(key):
            self.assertNotIn(key, seen)
            seen.add(key)
            root, state = original(key)
            value = Objective(state["goal"]["objective"])
            state["goal"]["objective"] = value
            live.add(value)
            # At most the two selected rows plus transient iteration references.
            self.assertLessEqual(len(live), 5)
            return root, state

        with patch.object(project, "_run", observe):
            rows = project.history(limit=2, status="RUNNING")
        self.assertEqual(seen, {p.name for p in self.runs.iterdir()})
        self.assertEqual([row["run_id"] for row in rows], ["0" * 32, "1" * 32])

    def test_status_only_and_no_matches(self):
        self.assertEqual(self.as_json("--status", "RUNNING"), [self.d])
        self.assertEqual(self.as_json("--status", "FAILED"), [])
        self.assertEqual(self.invoke("--status", "FAILED"), "")

    def test_exact_status_does_not_match_a_prefix_or_another_case(self):
        for status in ("RUN", "running"):
            with self.subTest(status=status):
                self.assertEqual(self.as_json("--status", status), [])

    def test_reject_invalid_limits(self):
        for limit in ("0", "-1", "1.5", "text", ""):
            with self.subTest(value=limit):
                self.invoke("--limit", limit, success=False)

    def test_empty_project(self):
        self.runs.rename(self.home / "archived")
        self.assertEqual(self.invoke(), "")
        self.assertEqual(self.as_json(), [])
        self.runs.mkdir(mode=0o700)
        self.assertEqual(self.as_json(), [])

    def test_checks_run_identity_before_filter(self):
        (self.runs / self.a["run_id"]).rename(self.runs / ("f" * 32))
        self.invoke("--status", "RUNNING", "--json", success=False)

    def test_checks_project_before_limit(self):
        path = self.runs / self.a["run_id"] / "state.json"
        state = json.loads(path.read_bytes())
        state["policy"]["product"] = str(self.root / "foreign")
        path.write_text(json.dumps(state), encoding="utf-8")
        self.invoke("--limit", "1", success=False)

    def test_rejects_non_private_run(self):
        (self.runs / self.a["run_id"]).chmod(0o755)
        self.invoke("--json", success=False)

    def test_rejects_run_symlink(self):
        folder = self.runs / self.a["run_id"]
        folder.rename(self.root / "outside")
        folder.symlink_to(self.root / "outside", target_is_directory=True)
        self.invoke("--json", success=False)

    def test_existing_run_directory_guards(self):
        for directory in (self.home.parent, self.home, self.runs, self.runs / self.a["run_id"]):
            with self.subTest(directory=directory.name):
                directory.chmod(0o755)
                try:
                    self.invoke(success=False)
                finally:
                    directory.chmod(0o700)

    def test_default_inspection_without_writes_processes_or_network(self):
        self.invoke(audit=True)

    def test_cli_inspection_without_writes_processes_or_network(self):
        self.assertEqual(self.as_json("--limit", "1", audit=True), [self.d])

    def test_usage_receipt_inspection_without_writes_processes_or_network(self):
        run = self.runs / self.d["run_id"]
        request = dict(kind="model", run_id=run.name, turn=1, payload=dict(phase="tester", prompt="PRIVATE"))
        output = dict(usage=dict(input_tokens=6, output_tokens=3, cached_input_tokens=5))
        key, digest = fingerprint(request), fingerprint(output)
        (run / "receipts").mkdir(mode=0o700)
        (run / "receipts" / (key + ".json")).write_text(json.dumps(
            dict(request=request, output=output, output_hash=digest)), encoding="utf-8")
        state = json.loads((run / "state.json").read_bytes())
        state.update(model_calls=1, receipts={key: dict(kind="model", output_hash=digest)})
        (run / "state.json").write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(self.as_json("--usage", "--limit", "1", audit=True)["totals"]["reported_tokens"], 9)
        self.assertIn("Total - - 1 1 0 0 9", self.invoke("--usage", "--limit", "1", audit=True))
