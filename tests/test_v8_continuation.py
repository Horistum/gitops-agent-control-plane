"""Old two-auditor journals, new private Git, real accounting and simulated Codex."""
from contextlib import ExitStack
import fcntl
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.io import Unavailable
from agent_runtime.store import Store
from experiments.v8 import cli, common, continuation, sessions, trial
import test_v8_experiment as fixtures


def snapshot(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and ".git" not in p.parts}


class ContinuationTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.demo = fixtures.ExperimentTests()
        self.demo.setUp()
        stack.callback(self.demo.doCleanups)
        home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        old, new = home / "gitops-codex49-v8", home / "gitops-codex49-v8-1"
        old.mkdir(mode=0o700)
        new.mkdir(mode=0o700)
        (old / ".lock").touch(mode=0o600)
        product = self.demo.run.product
        for path, lines in [("entry.py", 970), ("checks.py", 600), (fixtures.SOURCE, 640),
                            ("service.py", 210), ("view.py", 145)]:
            with (product / path).open("a") as out:
                out.write("# comment\n" * lines)
        # A real inventory fills the first-turn byte allowance. A tiny inventory
        # paired with production-size usage would exaggerate learned CLI overhead.
        archive = product.joinpath(*["previous_release_" * 9 for _ in range(5)])
        archive.mkdir(parents=True)
        for n in range(6):
            (archive / f"module_{n}.py").touch()
        common.git(product, "add", ".")
        common.git(product, "commit", "-qm", "Overlapping requests")
        base = common.git(product, "rev-parse", "HEAD")
        for module in (common, sessions, trial, continuation, fixtures.investigation, fixtures.report,
                       fixtures.probes, fixtures.delivery):
            stack.enter_context(patch.object(module, "BASE", base))
        self.old = trial.Trial(old, old / "controller", continuation.ORIGINAL)
        self.new = trial.Trial(new, new / "controller", "b"*40)
        common.fresh_copy(product, self.old.product, base)
        meta = common.read(self.demo.run.ready)
        policy = trial.configuration(self.old.product, meta["codex"], meta["image"], common.DELIVERY_LIMIT)
        meta.update(base=base, program=self.old.program, policy=common.digest(policy))
        common.save(self.old.ready, meta)
        common.save(old / "baseline.json", common.read(self.demo.root / "baseline.json"))
        trial.TokenBudget(old / "budget.json", 320000, trial.ROLE_LIMITS, scope=common.digest(meta),
                          overhead=10000, output_reserve=2000)
        self.old.bootstrap(False)
        index = sessions.SourceIndex(sessions.GitRepository(product, common.BRANCH), base)
        for role in sessions.AUDITS:
            store = sessions.session(self.old, role, {}, create=True)
            usage = ([(13500, 200), (13850, 210), (15400, 840)] if role == "audit_a" else
                     [(12250, 100), (13900, 150), (14700, 400)])
            for turn, (inputs, outputs) in enumerate(usage):
                payload = sessions.payload_for(index, role, {}, sessions.transcript(store), legacy=True)
                files = ["entry.py", "checks.py"] if not turn else [
                    "service.py", fixtures.SOURCE, "view.py", "checks.py"]
                if turn and role == "audit_b":
                    files.insert(0, "entry.py")
                result = dict(summary="private-" + role, verdict="need_context", requested_searches=[],
                              requested_files=files, requested_facts=[], hypotheses=[])
                if turn == 2:
                    result.update(requested_files=[], verdict="blocked")
                    if role == "audit_a":
                        result.update(verdict="ready", hypotheses=[fixtures.CLAIM])
                output = dict(result=result, usage=dict(input_tokens=inputs, output_tokens=outputs,
                              cached_input_tokens=8704 if turn == 1 else 0))
                with sessions.registered(role):
                    store.effect("model", payload, lambda _: output)
                store.state["task"]["turn"] += 1
                store.save()
        self.confirm = stack.enter_context(patch.object(continuation, "confirm"))
        self.provider = self.demo.provider
        self.original = snapshot(old)

    def command(self, *args):
        cli.execute(self.new, cli.arguments(args))

    def test_isolated_import_supplement_and_real_downstream_selection(self):
        self.command("import-v8")
        self.assertEqual(self.new.budget.report()["charged"], 85500)
        self.assertEqual(self.new.budget.report()["by_role"]["audit_b"]["remaining"], 19500)
        with self.assertRaises(SystemExit):
            self.command("import-v8")
        with self.assertRaises(SystemExit):
            self.command("draft")
        self.command("supplement", "--only", "B")
        self.assertFalse(self.confirm.called)
        self.assertFalse(self.provider.payloads)
        self.assertFalse((self.new.audit / "audit_b_supplement").exists())
        self.command("inspect", "--details")
        self.assertIn("omitted " + fixtures.SOURCE, self.demo.log.getvalue())
        with self.assertRaises(SystemExit):
            self.command("supplement", "--only", "A", "--send")
        self.command("supplement", "--only", "B", "--send")
        self.confirm.assert_called_once()
        self.command("supplement", "--only", "B", "--send")
        self.command("audit", "--only", "B")
        payload, = self.provider.payloads
        self.assertEqual(set(payload["sources"]), {"checks.py", fixtures.SOURCE})
        self.assertTrue(all(v.get("content") for v in payload["sources"].values()))
        self.assertNotIn("private-audit_a", json.dumps(payload))
        self.assertNotIn(fixtures.CLAIM["title"], json.dumps(payload))
        self.assertEqual(payload["context_followups_remaining"], 0)
        self.assertEqual(self.new.budget.report()["charged"], 85500 + 1290)
        for command in ("draft", "verify", "oppose", "plan"):
            self.command(command)
        self.assertEqual(set(self.provider.payloads[-1]["cases"]), {"A1", "B1"})
        self.command("decide", "--as-planned")
        for command in ("approve-plan", "develop", "diff", "approve", "resume", "report"):
            self.command(command)
        report = common.read(self.new.home / "comparison.json")
        self.assertEqual(report["comparison"]["v8_audits"]["recorded"], 7)
        self.assertEqual(report["carried"]["charged"], 85500)
        self.assertEqual(report["supplements"], ["audit_b_supplement"])
        self.assertEqual(report["budget"]["recorded"], 6 + len(self.provider.payloads))
        self.assertEqual(snapshot(self.old.home), self.original)

    def test_cancellation_and_rate_limit_cannot_spend_twice(self):
        self.command("import-v8")
        self.confirm.side_effect = SystemExit("declined")
        with self.assertRaises(SystemExit):
            self.command("supplement", "--only", "B", "--send")
        self.assertEqual(self.provider.payloads, [])
        self.confirm.side_effect = None
        self.provider.failure = True
        with self.assertRaises(Unavailable):
            self.command("supplement", "--only", "B", "--send")
        self.assertEqual(self.new.budget.report()["unknown"], 1)
        self.new.cooldown.clock = lambda: 10**12
        with self.assertRaises(SystemExit):
            self.command("supplement", "--only", "B", "--send")
        with self.assertRaises(SystemExit):
            self.command("audit", "--only", "B", "--one", "--retry-unknown")
        self.assertEqual(len(self.provider.payloads), 1)
        self.assertEqual(snapshot(self.old.home), self.original)

    def test_crash_after_receipt_recovers_without_second_generation(self):
        self.command("import-v8")
        original = Store._settle_model
        def crash(store, key, result):
            original(store, key, result)
            raise KeyboardInterrupt
        with patch.object(Store, "_settle_model", crash), self.assertRaises(KeyboardInterrupt):
            self.command("supplement", "--only", "B", "--send")
        self.command("supplement", "--only", "B", "--send")
        self.assertEqual(len(self.provider.payloads), 1)
        self.assertEqual(self.new.budget.report()["recorded"], 7)
        self.assertEqual(self.confirm.call_count, 1)
        self.assertEqual(snapshot(self.old.home), self.original)

    def test_busy_or_inconsistent_source_cannot_be_imported(self):
        with (self.old.home / ".lock").open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            with self.assertRaises(SystemExit):
                self.command("import-v8")
        path = self.old.home / "budget.json"
        ledger = common.read(path)
        next(iter(ledger["entries"].values()))["usage"]["input_tokens"] += 1
        del ledger["checksum"]
        common.save(path, dict(ledger, checksum=common.digest(ledger)))
        with self.assertRaisesRegex(SystemExit, "ledger disagree"):
            self.command("import-v8")
        self.assertFalse(self.new.ready.exists())
        self.assertEqual(self.provider.payloads, [])
