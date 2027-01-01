"""Offline acceptance checks supplied as Python source inside the product container.

Build synthetic retained runs without importing their implementation. Only each
short-lived CLI subprocess imports product code. Never forward its output.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


MARKER = "INTERNAL_MARKER_A85"
FIELDS = ("reserved_calls", "recorded_calls", "unknown_outcomes", "not_dispatched", "reported_tokens")
DRIVER = """
import os, sys
sys.path.insert(0, sys.argv.pop(1))
forbidden = set(filter(None, sys.argv.pop(1).split(',')))
def audit(event, args):
    if event == 'open':
        path, _, flags = args
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            os._exit(91)
        if isinstance(path, (str, bytes)) and any('/'+run+'/receipts/' in os.fsdecode(path) for run in forbidden):
            os._exit(92)
    elif event.startswith(('socket.', 'subprocess.', 'os.exec', 'os.spawn')) or event in (
            'os.system', 'os.posix_spawn', 'os.fork', 'os.mkdir', 'os.remove', 'os.rename',
            'os.rmdir', 'os.link', 'os.symlink', 'os.chmod', 'os.utime'):
        os._exit(93)
sys.addaudithook(audit)
from agent_runtime.project_cli import main
try:
    code = main()
except SystemExit:
    os._exit(94)  # A parser rejection is never evidence of validation.
sys.exit(code)
"""


def fingerprint(data):
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def metrics(reserved, recorded, unknown, unsent, tokens, partial=False):
    return dict(zip(FIELDS, (reserved, recorded, unknown, unsent, tokens)), partial=partial)


class HistoryChecks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        self.product = home / "checkout"
        state = home / "state"
        key = hashlib.sha256(os.fsencode(self.product)).hexdigest()
        self.runs = state / "agentctl" / key / "runs"
        for directory in (self.product, state, self.runs.parent.parent, self.runs.parent, self.runs):
            directory.mkdir(mode=0o700)
        (self.runs.parent / "project.json").write_text('{"schema":1}', encoding="utf-8")
        self.env = dict(HOME=str(home), XDG_STATE_HOME=str(state), PATH=os.defpath, LC_ALL="C.UTF-8")
        self.hidden = set()

    def save(self, run, **changes):
        path = self.runs / run["run_id"] / "state.json"
        path.write_text(json.dumps({**run, **changes}), encoding="utf-8")

    def consume(self, run, request, output):
        identity, check = fingerprint(request), fingerprint(output)
        run["receipts"][identity] = dict(kind=request["kind"], output_hash=check)
        receipt = dict(request=request, output=output, output_hash=check)
        path = self.runs / run["run_id"] / "receipts" / (identity + ".json")
        path.write_text(json.dumps(receipt), encoding="utf-8")
        return identity

    def add(self, char, day, status, *usages):
        key = char * 32
        directory = self.runs / key / "receipts"
        directory.parent.mkdir(mode=0o700)
        directory.mkdir(mode=0o700)
        policy = dict(product=str(self.product), publication=dict(kind="local"), execution=dict(kind="podman"),
                      auto_merge_ceiling="none", path_syntax="segments-v2", reasoning=dict(kind="codex"))
        run = dict(run_id=key, status=status, updated_at=f"2026-03-{day:02d}T12:00:00+00:00",
                   policy=policy, goal=dict(objective=MARKER), model_calls=len(usages), receipts={})
        for turn, usage in enumerate(usages):
            request = dict(kind="model", run_id=key, turn=turn, payload=dict(phase="tester", prompt=MARKER))
            output = dict(provider=dict(model=MARKER, estimated_tokens=923471))
            if usage is not None:
                output["usage"] = usage
            self.consume(run, request, output)
        self.save(run)
        return run

    def cli(self, flags, code):
        command = [sys.executable, "-BIS", "-c", DRIVER, str(Path.cwd()), ",".join(sorted(self.hidden)),
                   "history", "--product", str(self.product), "--usage", *flags]
        process = subprocess.run(command, cwd=self.product, env=self.env, stdin=subprocess.DEVNULL,
                                 capture_output=True, text=True, timeout=12)
        self.assertEqual(process.returncode, code)
        self.assertNotIn(MARKER, process.stderr + process.stdout)
        self.assertNotIn("PRIVATE_CANARY", process.stderr + process.stdout)
        self.assertNotIn("Traceback", process.stderr)
        if code:
            self.assertEqual(process.stdout, "")
        else:
            self.assertEqual(process.stderr, "")
        return process.stdout

    def reject(self, *flags):
        self.cli(flags, 2)
        self.cli([*flags, "--json"], 2)

    def check(self, selected, total, *flags):
        rows = [{**{k: run[k] for k in ("run_id", "updated_at", "status")}, **counts}
                for run, counts in selected]
        raw = self.cli([*flags, "--json"], 0)
        try:
            doc = json.loads(raw)
        except json.JSONDecodeError:
            self.fail("Invalid JSON output")
        # Compare canonical JSON to distinguish integers, zero, booleans and null.
        self.assertEqual(json.dumps(doc, sort_keys=True), json.dumps(dict(runs=rows, totals=total), sort_keys=True))
        text = self.cli(flags, 0)
        self.assertNotIn("923471", text)
        self.assertEqual(re.findall(r"\b[a-f0-9]{32}\b", text), [row["run_id"] for row in rows])
        self.assertNotRegex(text, r"\b[a-f0-9]{64}\b")
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        self.assertGreaterEqual(len(lines), len(rows) + 1)
        for line, row in zip(lines[-len(rows)-1:], [*rows, total]):
            if row is total:
                self.assertRegex(line, r"(?i)\btotal\b")
            else:
                for key in ("run_id", "updated_at", "status"):
                    self.assertIn(row[key], line)
                    line = line.replace(row[key], "")
            values = [str(row[k]) if row[k] is not None else "-" for k in FIELDS]
            self.assertEqual(re.findall(r"(?<!\w)(?:[0-9]+|-)(?!\w)", line)[-5:], values)
            self.assertEqual("partial" in line.lower() or "*" in line, row["partial"])

    def test_selected_receipts_and_binding(self):
        excluded = self.add("d", 5, "FAILED", {"input_tokens": 70})
        first = self.add("a", 4, "RUNNING", dict(input_tokens=13, output_tokens=4, cached_input_tokens=8,
                                                reasoning_output_tokens=1, cache_write_input_tokens=3))
        second = self.add("b", 3, "COMPLETED", dict(input_tokens=0, output_tokens=0))
        clipped = self.add("c", 3, "COMPLETED", dict(input_tokens=73))
        for run in (excluded, clipped):
            path, = (self.runs / run["run_id"] / "receipts").glob("*.json")
            path.write_text(MARKER, encoding="utf-8")
            self.hidden.add(run["run_id"])
        flags = ("--status", "COMPLETED", "--status", "RUNNING", "--status", "COMPLETED", "--limit", "2")
        self.check([(first, metrics(1, 1, 0, 0, 17)), (second, metrics(1, 1, 0, 0, 0))],
                   metrics(2, 2, 0, 0, 17), *flags)
        self.check([], metrics(0, 0, 0, 0, None), "--status", "RUN")
        self.save(excluded, run_id="e"*32)
        self.reject(*flags)
        self.save(excluded)
        self.hidden.clear()
        self.reject("--status", "FAILED")
        # A non-model receipt avoids the model-only payload access later in
        # accounting. Keep all hashes, filenames and reservations consistent.
        request = dict(kind="verify", run_id=first["run_id"], payload={})
        identity = self.consume(first, request, dict(passed=True))
        self.save(first)
        counts = metrics(1, 1, 0, 0, 17)
        self.check([(first, counts)], counts, "--status", "RUNNING")
        del first["receipts"][identity]
        (self.runs / first["run_id"] / "receipts" / (identity + ".json")).unlink()
        self.consume(first, dict(request, payload=[MARKER]), dict(passed=True))
        self.save(first)
        self.reject("--status", "RUNNING")

    def test_partial(self):
        split = self.add("a", 3, "RUNNING", {"input_tokens": 11}, {"output_tokens": 7})
        absent = self.add("b", 2, "COMPLETED", None)
        unsent = self.add("c", 1, "FAILED")
        self.save(unsent, model_calls=1, pending=dict(kind="model", id="a"*64, dispatch_state="not_started"))
        self.check([(split, metrics(2, 2, 0, 0, 18, True)), (absent, metrics(1, 1, 0, 0, None, True)),
                    (unsent, metrics(1, 0, 0, 1, None))], metrics(4, 3, 0, 1, 18, True))

    def test_selected_metadata(self):
        run = self.add("a", 1, "RUNNING")
        zero = metrics(0, 0, 0, 0, None)
        self.check([(run, zero)], zero)
        run["updated_at"] = "2026-03-01T12:00:00.005315+00:00"
        self.save(run)
        self.check([(run, zero)], zero)
        for key, bad in (("status", MARKER), ("updated_at", MARKER),
                         ("status", "RUNNING\nTotal PRIVATE_CANARY"), ("status", "PRIVATE_CANARY"),
                         ("updated_at", "2026-02-31T12:00:00+00:00")):
            self.save(run, **{key: bad})
            self.reject()

    def test_legacy_and_binding(self):
        run = self.add("a", 1, "RUNNING")
        request = dict(kind="model", run_id=run["run_id"], payload=dict(phase="tester"))
        valid = dict(id=fingerprint(request), kind="model", request=request)
        unknown = metrics(1, 0, 1, 0, None, True)
        for intent in (valid, dict(valid, dispatch_state="started"), dict(id="d"*64, kind="model")):
            self.save(run, model_calls=1, pending=intent)
            self.check([(run, unknown)], unknown)
        foreign = dict(request, run_id="b"*32)
        malformed = dict(request, payload=[MARKER])
        for bad in (dict(id="z"*64, kind="model"), dict(valid, id="c"*64),
                    dict(valid, request=foreign, id=fingerprint(foreign)),
                    dict(valid, request=malformed, id=fingerprint(malformed)),
                    dict(valid, dispatch_state=MARKER)):
            self.save(run, model_calls=1, pending=bad)
            self.reject()


if __name__ == "__main__":
    names = unittest.defaultTestLoader.getTestCaseNames(HistoryChecks)
    cases = {HistoryChecks(name): name for name in names}
    result = unittest.TestResult()
    unittest.TestSuite(cases).run(result)
    if not cases or result.errors or result.skipped or result.testsRun != len(cases):
        # A driver failure or timeout cannot authorize a product repair.
        raise SystemExit(2)
    if not result.wasSuccessful():
        if sys.argv[1:] == ["--identify"]:
            # Only fixed method names from this driver may leave the container.
            failed = {test for test, _ in result.failures}
            for name in sorted(cases[test] for test in failed if test in cases):
                print(name)
        raise SystemExit(1)
    print("HISTORY_CHECKS_PASSED")
