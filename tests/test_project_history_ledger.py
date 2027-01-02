"""History-only behavior on legacy snapshots with a real, read-only token ledger."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.io import Closed, atomic_json
from agent_runtime.project import Project
from agent_runtime.project_cli import main
from agent_runtime.store import Store
from agent_runtime.token_budget import TokenBudget
from agent_runtime.usage import usage_report
from control_plane_core import fingerprint


class HistoryLedger(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(root / "state")))
        self.product = root / "checkout"
        self.product.mkdir()
        project = Project(self.product)
        project.home.parent.mkdir(parents=True, mode=0o700)
        atomic_json(project.settings, {"schema": 1})
        self.key = "a" * 32
        self.root = project.home / "runs" / self.key
        self.root.parent.mkdir(mode=0o700)
        self.root.mkdir(mode=0o700)
        policy = dict(product=str(self.product), publication=dict(kind="local"), execution=dict(kind="podman"),
                      auto_merge_ceiling="none", path_syntax="segments-v2", reasoning=dict(kind="codex"),
                      limits=dict(tokens=dict(total=50000, limits={}, output_reserve=2000, overhead=100)))
        self.state = dict(run_id=self.key, policy=policy, status="RUNNING", updated_at="2026-03-01T12:00:00Z",
                          model_calls=0, receipts={}, goal=dict(objective="PRIVATE_OBJECTIVE"))
        self.ledger = TokenBudget.for_run(self.root, self.state, create=True)

    def request(self, kind="model", turn=0):
        return dict(kind=kind, run_id=self.key, turn=turn, payload={"phase": "tester"} if kind == "model" else {})

    def consume(self, kind):
        request = self.request(kind, turn=1)
        identity = fingerprint(request)
        output = {"passed": True}
        if kind == "model":
            output = {"usage": dict(input_tokens=2, output_tokens=3)}
            self.ledger.reserve(identity, "tester", request)
            self.ledger.record(identity, output["usage"])
            self.state["model_calls"] += 1
        atomic_json(self.root / "receipts" / (identity + ".json"),
                    dict(request=request, output=output, output_hash=fingerprint(output)))
        entry = dict(kind=kind, output_hash=fingerprint(output))
        self.state["receipts"][identity] = entry
        return entry, request

    def inspect(self, *, code=0, standalone=False):
        atomic_json(self.root / "state.json", self.state)
        command = ["usage", "--run-id", self.key] if standalone else ["history", "--usage"]

        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.root.rglob("*") if p.is_file()}

        before = snapshot()
        outputs = []
        for flags in ([], ["--json"]):
            with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                status = main([*command, *flags, "--product", str(self.product)])
            self.assertEqual(status, code)
            self.assertEqual(snapshot(), before)
            self.assertNotIn("PRIVATE_", out.getvalue() + err.getvalue())
            self.assertNotIn("Traceback", err.getvalue())
            if code:
                self.assertEqual(out.getvalue(), "")
                self.assertIn("Stopped.", err.getvalue())
            else:
                self.assertEqual(err.getvalue(), "")
                outputs.append(out.getvalue())
        if not code:
            return outputs[0].splitlines(), json.loads(outputs[1])

    def test_requestless_unsent_before_during_and_after_admission(self):
        request = self.request()
        key = fingerprint(request)
        legacy = dict(kind="model", id=key, dispatch_state="not_started")
        self.state["model_calls"] = 1
        for status in ("absent", "pending", "released"):
            if status == "pending":
                self.ledger.reserve(key, "tester", request)
            if status == "released":
                self.ledger.release(key)
            for field in ("pending", "abandoned_effects"):
                with self.subTest(status=status, field=field):
                    for intent in (dict(legacy, request=request), legacy):
                        self.state[field] = intent if field == "pending" else [intent]
                        lines, data = self.inspect()
                        self.assertEqual(lines[-1], "Total - - 1 0 0 1 -")
                        self.assertEqual(data["totals"], dict(reserved_calls=1, recorded_calls=0,
                                         not_dispatched=1, unknown_outcomes=0, reported_tokens=None, partial=False))
                    report = usage_report(Store(self.root, state=self.state), history=True)["token_budget"]
                    self.assertEqual((report["reserved"], report["not_dispatched"], report["charged"]), (1, 1, 0))
                    self.assertEqual(set(report["by_role"]), set() if status == "absent" else {"tester"})
                    self.inspect(standalone=True, code=2)
                    del self.state[field]

    def test_unattributed_unsent_does_not_hide_other_receipt_or_unknown_charges(self):
        self.consume("model")
        self.state.update(model_calls=3, pending=dict(kind="model", id="b"*64, dispatch_state="not_started"),
                          abandoned_effects=[dict(kind="model", id="c"*64, dispatch_state="dispatched")])
        self.inspect(code=2)  # Missing uncertain reservation.
        self.ledger.reserve("c"*64, "tester", self.request(turn=2))
        lines, data = self.inspect()
        self.assertEqual(lines[-1], "Total - - 3 1 1 1 5 (partial)")
        self.assertEqual(data["totals"], dict(reserved_calls=3, recorded_calls=1, unknown_outcomes=1,
                                             not_dispatched=1, reported_tokens=5, partial=True))
        self.ledger.reserve("b"*64, "tester", self.request())
        self.ledger.record("b"*64, {"input_tokens": 0})
        self.inspect(code=2)  # The ledger now contradicts not_started even with a zero charge.

    def test_invalid_budget_evidence_remains_fatal_without_a_request(self):
        self.state.update(model_calls=1, pending=dict(kind="model", id="b"*64, dispatch_state="not_started"))
        self.inspect()
        path = self.ledger.path
        data = json.loads(path.read_bytes())
        data["checksum"] = "PRIVATE_CHECKSUM"
        atomic_json(path, data)
        self.inspect(code=2)
        path.unlink()
        self.inspect(code=2)

    def test_explicit_request_still_needs_a_matching_role(self):
        self.state["model_calls"] = 1
        for turn, phase in enumerate(("tester", None, "developer")):
            request = self.request(turn=turn)
            request["payload"] = {} if phase is None else {"phase": phase}
            key = fingerprint(request)
            self.ledger.reserve(key, "tester", request)
            for dispatch in ("not_started", "started", "dispatched"):
                intent = dict(kind="model", id=key, request=request, dispatch_state=dispatch)
                for field in ("pending", "abandoned_effects"):
                    with self.subTest(phase=phase, dispatch=dispatch, field=field):
                        self.state[field] = intent if field == "pending" else [intent]
                        self.inspect(code=0 if phase == "tester" else 2)
                        del self.state[field]

    def test_consumed_receipt_requires_settlement_but_open_receipt_can_precede_it(self):
        request = self.request()
        key = fingerprint(request)
        self.ledger.reserve(key, "tester", request)
        self.state.update(model_calls=1, pending=dict(kind="model", id=key, request=request,
                                                      dispatch_state="dispatched"))
        output = {"usage": dict(input_tokens=2, output_tokens=3)}
        atomic_json(self.root / "receipts" / (key + ".json"),
                    dict(request=request, output=output, output_hash=fingerprint(output)))
        self.ledger.check_run(self.state)
        _, before = self.inspect()
        self.assertEqual(before["totals"]["reported_tokens"], 5)
        self.assertTrue(self.ledger.pending(key))
        del self.state["pending"]
        self.state["receipts"][key] = dict(kind="model", output_hash=fingerprint(output))
        with self.assertRaises(Closed):
            self.ledger.check_run(self.state)
        self.inspect(code=2)
        self.ledger.record(key, output["usage"])
        self.assertEqual(self.inspect()[1], before)
        # A concurrent writer may already have reserved a later operation.
        later = self.request(turn=1)
        self.ledger.reserve(fingerprint(later), "tester", later)
        self.assertEqual(self.inspect()[1], before)

    def test_offset_ordering_before_limit_and_receipt_reads(self):
        self.state["updated_at"] = "2026-03-01T12:00:00+02:00"
        atomic_json(self.root / "state.json", self.state)
        self.ledger.path.unlink()  # The unselected older snapshot cannot be read as usage.
        for char, stamp in (("b", "2026-03-01T11:00:00Z"),
                            ("c", "2026-03-01 11:00:00.000000"),
                            ("d", "2026-03-01T06:00:00-05:00")):
            row = dict(self.state, run_id=char * 32, updated_at=stamp, goal=dict(objective="public"))
            folder = self.root.parent / row["run_id"]
            folder.mkdir(mode=0o700)
            TokenBudget.for_run(folder, row, create=True)
            atomic_json(folder / "state.json", row)
        for options in ([], ["--usage"]):
            for limit in (1, 3):
                with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                    code = main(["history", *options, "--product", str(self.product), "--json", "--limit", str(limit)])
                self.assertEqual(code, 0, err.getvalue())
                data = json.loads(out.getvalue())
                rows = data["runs"] if options else data
                self.assertEqual([row["run_id"] for row in rows], [char * 32 for char in "bcd"[:limit]])
                self.assertEqual(rows[0]["updated_at"], "2026-03-01T11:00:00Z")

    def test_calendar_boundaries_and_legacy_strings_have_deterministic_order(self):
        stamps = ("9999-12-31T23:59:59-05:00", "9999-12-31T23:59:59Z",
                  "0001-01-01T00:00:00Z", "0001-01-01T00:00:00+05:00", "old-z", "old-a")
        for char, stamp in zip("fedcba", stamps):
            folder = self.root.parent / (char * 32)
            folder.mkdir(mode=0o700, exist_ok=True)
            row = dict(self.state, run_id=folder.name, updated_at=stamp)
            row["policy"] = {k: v for k, v in row["policy"].items() if k != "limits"}
            atomic_json(folder / "state.json", row)
        project = Project(self.product)
        self.assertEqual(tuple(r["updated_at"] for r in project.history()), stamps)
        self.assertEqual(tuple(r["updated_at"] for r in project.history(usage=True, limit=4)), stamps[:4])
        with self.assertRaises(Closed):
            project.history(usage=True, limit=5)

    def test_optional_consumed_request_matches_original_canonical_identity(self):
        for kind in ("model", "verify"):
            entry, request = self.consume(kind)
            _, control = self.inspect()
            entry["request"] = request
            self.assertEqual(self.inspect()[1], control)
            for bad in (None, ["PRIVATE_REQUEST"], dict(request, turn=2), dict(request, turn=True)):
                with self.subTest(kind=kind, bad=bad):
                    entry["request"] = bad
                    self.inspect(code=2)
            entry["request"] = request
