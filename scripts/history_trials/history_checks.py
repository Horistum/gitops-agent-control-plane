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
# Only identifiers cross the container boundary. The controller looks up its
# own messages, never text or exception details from the candidate.
DIAGNOSTICS = {
    "test_selected_receipts_and_binding": "Select before reading receipts. Check IDs and totals.",
    "test_verify_payload": "Consumed verify requires object payload.",
    "test_consumed_requests": "Match consumed model/verify requests by fingerprint, including false vs 0.",
    "test_partial": "Show - and partial for unknown/no counters on row and Total.",
    "test_not_started": "Requestless not_started is unsent.",
    "test_budgeted_unsent": "Check usage_report and TokenBudget.observed. Requestless not_started is unsent. Validate ledger.",
    "test_selected_metadata": "Check status and date. Allow fractional UTC.",
    "test_decision_status": "Allow NEEDS_DECISION. Pause is a flag.",
    "test_legacy_and_binding": "Missing/started is unknown. Check hash and run.",
    "test_requestless": "Model id and kind alone mean unknown.",
    "test_intent_payload": "Allow absent requests, reject null or list payloads.",
    "test_verify_intent": "Verify requires object payload and no dispatch_state.",
    "test_saved_intent": "Check requestless durable receipts and kind.",
    "test_codex_details": "Reject detail-only Codex usage, invalid counts and providers.",
    "test_unsent_receipt": "No receipts for not_started.",
    "test_late_receipt": "Late receipt at usage_report entry (pending or abandoned). Reject not_started, count started once.",
}
DRIVER = """
import os, sys
sys.path.insert(0, sys.argv.pop(1))
forbidden = set(filter(None, sys.argv.pop(1).split(',')))
late = sys.argv.pop(1)
stage = os.path.join(os.environ['HOME'], 'staged.json')
publishing = False
published = False
def audit(event, args):
    if event == 'open':
        path, _, flags = args
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            os._exit(91)
        if isinstance(path, (str, bytes)) and any('/'+run+'/receipts/' in os.fsdecode(path) for run in forbidden):
            os._exit(92)
    elif publishing and event == 'os.rename' and args == (stage, late, -1, -1):
        return
    elif event.startswith(('socket.', 'subprocess.', 'os.exec', 'os.spawn')) or event in (
            'os.system', 'os.posix_spawn', 'os.fork', 'os.mkdir', 'os.remove', 'os.rename',
            'os.rmdir', 'os.link', 'os.symlink', 'os.chmod', 'os.utime'):
        os._exit(93)
sys.addaudithook(audit)
from agent_runtime.project_cli import main
if late:
    from agent_runtime.usage import usage_report
    def publish(frame, event, arg):
        global publishing, published
        if event == 'call' and frame.f_code is usage_report.__code__:
            if published or os.path.lexists(late):
                os._exit(95)
            publishing = True
            try:
                os.replace(stage, late)
                published = True
            finally:
                publishing = False
    sys.setprofile(publish)
try:
    code = main()
except SystemExit:
    os._exit(94)  # A parser rejection is never evidence of validation.
if late and not published:
    os._exit(95)
sys.exit(code)
"""


def canonical(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def fingerprint(data):
    return hashlib.sha256(canonical(data)).hexdigest()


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
        self.late = None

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
        late = ""
        if self.late:
            target, data = self.late
            target.unlink(missing_ok=True)
            late = str(target)
            stage = Path(self.env["HOME"]) / "staged.json"
            stage.write_bytes(data)
        command = [sys.executable, "-BIS", "-c", DRIVER, str(Path.cwd()), ",".join(sorted(self.hidden)),
                   late, "history", "--product", str(self.product), "--usage", *flags]
        process = subprocess.run(command, cwd=self.product, env=self.env, stdin=subprocess.DEVNULL,
                                 capture_output=True, text=True, timeout=12)
        if late and (process.returncode not in (0, 2) or not target.is_file()
                     or target.read_bytes() != data or stage.exists()):
            raise RuntimeError("Late receipt injection unavailable")
        self.assertEqual(process.returncode, code)
        self.assertNotIn(MARKER, process.stderr + process.stdout)
        self.assertNotIn("PRIVATE_CANARY", process.stderr + process.stdout)
        self.assertNotIn("Traceback", process.stderr)
        if code:
            self.assertEqual(process.stdout, "")
            self.assertNotIn(self.env["HOME"], process.stderr)
            self.assertNotRegex(process.stderr, r"[a-f0-9]{64}")
            if late:
                self.assertIn("Stopped.", process.stderr)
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

    def test_verify_payload(self):
        first = self.add("a", 4, "RUNNING", dict(input_tokens=13, output_tokens=4))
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

    def test_consumed_requests(self):
        run = self.add("a", 1, "COMPLETED")
        for kind in ("model", "verify"):
            payload = dict(phase="tester") if kind == "model" else {}
            request = dict(kind=kind, run_id=run["run_id"], payload=payload, turn=0)
            output = dict(usage=dict(input_tokens=2, output_tokens=3)) if kind == "model" else dict(passed=True)
            identity = self.consume(run, request, output)
            run["receipts"][identity]["request"] = request
        run["model_calls"] = 1
        self.save(run)
        counts = metrics(1, 1, 0, 0, 5)
        self.check([(run, counts)], counts)
        for entry in run["receipts"].values():
            # Keep the original file, identity, kind, output hash and counts.
            request = entry["request"]
            for bad in (None, [MARKER], dict(request, turn=1), dict(request, turn=False)):
                entry["request"] = bad
                self.save(run)
                self.reject()
            entry["request"] = request

    def test_partial(self):
        split = self.add("a", 3, "RUNNING", {"input_tokens": 11}, {"output_tokens": 7})
        absent = self.add("b", 2, "COMPLETED", None)
        self.check([(split, metrics(2, 2, 0, 0, 18, True)), (absent, metrics(1, 1, 0, 0, None, True))],
                   metrics(3, 3, 0, 0, 18, True))
        missing = metrics(1, 1, 0, 0, None, True)
        self.check([(absent, missing)], missing, "--status", "COMPLETED")
        unknown = self.add("c", 1, "FAILED")
        self.save(unknown, model_calls=1, pending=dict(kind="model", id="a"*64, dispatch_state="dispatched"))
        count = metrics(1, 0, 1, 0, None, True)
        self.check([(unknown, count)], count, "--status", "FAILED")

    def test_not_started(self):
        unsent = self.add("c", 1, "FAILED")
        self.save(unsent, model_calls=1, pending=dict(kind="model", id="a"*64, dispatch_state="not_started"))
        counts = metrics(1, 0, 0, 1, None)
        self.check([(unsent, counts)], counts)
        split = self.add("a", 3, "RUNNING", {"input_tokens": 11}, {"output_tokens": 7})
        absent = self.add("b", 2, "COMPLETED", None)
        self.check([(split, metrics(2, 2, 0, 0, 18, True)), (absent, metrics(1, 1, 0, 0, None, True)),
                    (unsent, metrics(1, 0, 0, 1, None))], metrics(4, 3, 0, 1, 18, True))

    def test_budgeted_unsent(self):
        """A not_started snapshot may precede, hold or have released its reservation."""
        settings = dict(total=50000, limits={}, output_reserve=2000, overhead=100)
        ledgers, runs = {}, []

        def reserve(key, status, usage):
            # The reservation binds the provider input, not the effect envelope.
            provider_input = dict(effect_id=key, phase="tester")
            return dict(role="tester", request_hash=fingerprint(provider_input),
                        size=len(canonical(provider_input)), status=status,
                        output_reserve=settings["output_reserve"], usage=usage)

        for field in ("pending", "abandoned_effects"):
            for status in (None, "pending", "not_dispatched"):
                run = self.add("abcdef"[len(runs)], 6 - len(runs), "RUNNING")
                run["policy"]["limits"] = dict(tokens=settings)
                run["model_calls"] = 1
                request = dict(kind="model", run_id=run["run_id"], payload=dict(phase="tester"))
                key = fingerprint(request)
                intent = dict(kind="model", id=key, dispatch_state="not_started", request=request)
                run[field] = intent if field == "pending" else [intent]
                document = dict(schema=1, policy=dict(settings, scope=run["run_id"]), entries={})
                if status:
                    document["entries"][key] = reserve(key, status, {})
                document["checksum"] = fingerprint(document)
                path = self.runs / run["run_id"] / "token-budget.json"
                ledgers[path] = canonical(document) + b"\n"
                path.write_bytes(ledgers[path])
                runs.append((run, intent))
        counts = metrics(1, 0, 0, 1, None)
        for legacy in (False, True):
            for run, intent in runs:
                if legacy:
                    del intent["request"]
                self.save(run)
            self.check([(run, counts) for run, _ in runs], metrics(6, 0, 0, 6, None))
            self.assertEqual({p: p.read_bytes() for p in ledgers}, ledgers)

        # A requestless unsent reservation must not suppress a settled call.
        mixed, _ = runs[1]
        usage = dict(input_tokens=2, output_tokens=3)
        request = dict(kind="model", run_id=mixed["run_id"], payload=dict(phase="tester"), turn=1)
        key = self.consume(mixed, request, dict(usage=usage))
        path = self.runs / mixed["run_id"] / "token-budget.json"
        document = json.loads(ledgers[path])
        del document["checksum"]
        document["entries"][key] = reserve(key, "recorded", usage)
        document["checksum"] = fingerprint(document)
        ledgers[path] = canonical(document) + b"\n"
        path.write_bytes(ledgers[path])
        self.save(mixed, model_calls=2)
        self.check([(run, metrics(2, 1, 0, 1, 5) if run is mixed else counts) for run, _ in runs],
                   metrics(7, 1, 0, 6, 5))
        self.assertEqual({p: p.read_bytes() for p in ledgers}, ledgers)
        # A legacy projection must still open and validate the original ledger.
        for path in (next(iter(ledgers)), next(reversed(ledgers))):
            bad = json.loads(ledgers[path])
            if bad["entries"]:
                # An internally valid ledger can contradict an unsent intent.
                del bad["checksum"]
                entry, = bad["entries"].values()
                entry["status"] = "recorded"
                bad["checksum"] = fingerprint(bad)
                path.write_bytes(canonical(bad) + b"\n")
                self.reject()
                bad = json.loads(ledgers[path])
            bad["checksum"] = "0"*64
            path.write_bytes(canonical(bad) + b"\n")
            self.reject()
            path.unlink()
            self.reject()
            path.write_bytes(ledgers[path])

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

    def test_decision_status(self):
        run = self.add("a", 1, "NEEDS_DECISION")
        zero = metrics(0, 0, 0, 0, None)
        for status in ("NEEDS_DECISION", "WAITING_EXTERNAL", "BLOCKED_POLICY", "CANCELLED"):
            run["status"] = status
            self.save(run)
            self.check([(run, zero)], zero)
        for status in ("WAITING_HUMAN", "AWAITING_HUMAN", "PAUSED"):
            self.save(run, status=status)
            self.reject()

    def test_requestless(self):
        run = self.add("a", 1, "RUNNING")
        unknown = metrics(1, 0, 1, 0, None, True)
        intent = dict(id="d"*64, kind="model")
        for change in (dict(pending=intent), dict(abandoned_effects=[intent])):
            self.save(run, model_calls=1, **change)
            self.check([(run, unknown)], unknown)

    def test_legacy_and_binding(self):
        run = self.add("a", 1, "RUNNING")
        request = dict(kind="model", run_id=run["run_id"], payload=dict(phase="tester"))
        valid = dict(id=fingerprint(request), kind="model", request=request)
        unknown = metrics(1, 0, 1, 0, None, True)
        for intent in (valid, dict(valid, dispatch_state="started")):
            self.save(run, model_calls=1, pending=intent)
            self.check([(run, unknown)], unknown)
        foreign = dict(request, run_id="b"*32)
        for bad in (dict(id="z"*64, kind="model"), dict(valid, id="c"*64),
                    dict(valid, request=foreign, id=fingerprint(foreign)),
                    dict(valid, dispatch_state=MARKER)):
            self.save(run, model_calls=1, pending=bad)
            self.reject()

    def test_intent_payload(self):
        run = self.add("a", 1, "RUNNING")
        request = dict(kind="model", run_id=run["run_id"], payload=dict(phase="tester"))
        intent = dict(id=fingerprint(request), kind="model", request=request)
        unknown = metrics(1, 0, 1, 0, None, True)
        self.save(run, model_calls=1, pending=intent)
        self.check([(run, unknown)], unknown)
        malformed = dict(request, payload=[MARKER])
        for bad in (dict(intent, request=None), dict(intent, request=malformed, id=fingerprint(malformed))):
            self.save(run, model_calls=1, pending=bad)
            self.reject()

    def test_verify_intent(self):
        run = self.add("a", 1, "RUNNING")
        request = dict(kind="verify", run_id=run["run_id"], payload={})
        intent = dict(id=fingerprint(request), kind="verify", request=request)
        zero = metrics(0, 0, 0, 0, None)
        self.save(run, pending=intent)
        self.check([(run, zero)], zero)
        malformed = dict(request, payload=[MARKER])
        for bad in (dict(intent, dispatch_state="dispatched"),
                    dict(intent, request=malformed, id=fingerprint(malformed))):
            self.save(run, pending=bad)
            self.reject()

    def test_saved_intent(self):
        run = self.add("a", 1, "RUNNING", dict(input_tokens=2, output_tokens=3))
        identity, = run["receipts"]
        intent = dict(kind="model", id=identity)
        full = metrics(1, 1, 0, 0, 5)
        for change in (dict(pending=intent), dict(abandoned_effects=[intent])):
            self.save(run, receipts={}, **change)
            self.check([(run, full)], full)
        self.save(run, receipts={}, pending=dict(intent, kind="verify"))
        self.reject()

    def test_codex_details(self):
        run = self.add("a", 1, "RUNNING")
        request = dict(kind="model", run_id=run["run_id"], payload=dict(phase="tester"))
        valid = dict(input_tokens=4, output_tokens=2, reasoning_output_tokens=1)
        self.consume(run, request, dict(usage=valid))
        self.save(run, model_calls=1)
        full = metrics(1, 1, 0, 0, 6)
        self.check([(run, full)], full)
        for output in (dict(usage=dict(reasoning_output_tokens=1)), dict(usage=valid, provider=[MARKER]),
                       dict(usage=dict(valid, reasoning_output_tokens=-1)),
                       dict(usage=dict(valid, cache_write_input_tokens=True))):
            self.consume(run, request, output)
            self.save(run, model_calls=1)
            self.reject()

    def test_unsent_receipt(self):
        run = self.add("a", 1, "RUNNING")
        request = dict(kind="model", run_id=run["run_id"], payload=dict(phase="tester"))
        identity = self.consume(run, request, dict(usage=dict(input_tokens=0, output_tokens=0)))
        run["receipts"].clear()
        intent = dict(kind="model", id=identity, request=request, dispatch_state="dispatched")
        recorded = metrics(1, 1, 0, 0, 0)
        self.save(run, model_calls=1, pending=intent)
        self.check([(run, recorded)], recorded)
        self.save(run, model_calls=1, pending=dict(intent, dispatch_state="not_started"))
        self.reject()

    def test_late_receipt(self):
        """Publish after the snapshot, precisely before the second existence check."""
        run = self.add("a", 1, "RUNNING", dict(input_tokens=13, output_tokens=4))
        identity, = run["receipts"]
        path = self.runs / run["run_id"] / "receipts" / (identity + ".json")
        data = path.read_bytes()
        run["receipts"].clear()
        recorded = metrics(1, 1, 0, 0, 17)
        unsent = metrics(1, 0, 0, 1, None)
        for field in ("pending", "abandoned_effects"):
            self.late = None
            initial = dict(kind="model", id=identity, request=json.loads(data)["request"],
                           dispatch_state="not_started")
            self.save(run, **{field: initial if field == "pending" else [initial]})
            path.unlink()
            self.check([(run, unsent)], unsent)
            path.write_bytes(data)
            self.reject()
            self.late = path, data
            for dispatch in ("started", "dispatched", "not_started"):
                intent = dict(kind="model", id=identity, request=json.loads(data)["request"],
                              dispatch_state=dispatch)
                self.save(run, **{field: intent if field == "pending" else [intent]})
                if dispatch == "not_started":
                    self.reject()
                else:
                    self.check([(run, recorded)], recorded)


def main(args):
    names = unittest.defaultTestLoader.getTestCaseNames(HistoryChecks)
    if sorted(DIAGNOSTICS) != names:
        return 2
    marker = "HISTORY_CHECKS_PASSED"
    if args[:2] == ["--identify", "--only"]:
        names = args[2:]
        if not names or names != sorted(set(names)) or not set(names) <= DIAGNOSTICS.keys():
            return 2
        marker = "HISTORY_SUBSET_PASSED " + " ".join(names)
    elif args not in ([], ["--identify"]):
        return 2
    cases = {HistoryChecks(name): name for name in names}
    result = unittest.TestResult()
    unittest.TestSuite(cases).run(result)
    if (not cases or result.errors or result.skipped or result.testsRun != len(cases)
            or result.expectedFailures or result.unexpectedSuccesses):
        # A driver failure or timeout cannot authorize a product repair.
        return 2
    if not result.wasSuccessful():
        failed = {test for test, _ in result.failures}
        if not failed or not failed <= cases.keys():
            return 2
        if args:
            # Only fixed method names from this driver may leave the container.
            for name in sorted(cases[test] for test in failed):
                print(name)
        return 1
    print(marker)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
