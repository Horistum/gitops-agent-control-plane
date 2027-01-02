"""Public CLI accounting, selection and privacy checks on temporary local records."""
from contextlib import redirect_stderr, redirect_stdout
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


class HistoryUsageGaps(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(root), "XDG_STATE_HOME": str(root / "state"),
            "PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1",
        }, clear=True))
        self.product = root / "checkout"
        self.product.mkdir()
        project = Project(self.product)
        project.home.parent.mkdir(parents=True, mode=0o700)
        project.home.mkdir(mode=0o700)
        atomic_json(project.settings, {"schema": 1})
        self.runs = project.home / "runs"
        self.runs.mkdir(mode=0o700)
        self.valid = {
            "run_id": "a" * 32, "updated_at": "2026-04-04T10:00:00+00:00",
            "status": "RUNNING", "model_calls": 0, "receipts": {},
            "policy": {
                "product": str(self.product), "publication": {"kind": "local"},
                "execution": {"kind": "podman"}, "auto_merge_ceiling": "none",
                "path_syntax": "segments-v2", "reasoning": {"kind": "codex"},
            },
            "goal": {"objective": "PRIVATE_OBJECTIVE"},
        }
        self.save(self.valid)

    def save(self, state):
        folder = self.runs / state["run_id"]
        folder.mkdir(mode=0o700, exist_ok=True)
        atomic_json(folder / "state.json", state)

    def invoke(self, *flags, code=0, command=("history", "--usage")):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                status = main([*command, "--product", str(self.product), *flags])
            except SystemExit as exc:
                self.fail(f"CLI parser exited before inspection ({exc.code})")
        stdout, stderr = out.getvalue(), err.getvalue()
        self.assertEqual(status, code)
        self.assertNotIn("PRIVATE_", stdout + stderr)
        self.assertNotIn("Traceback", stderr)
        if code:
            self.assertEqual(stdout, "")
        else:
            self.assertEqual(stderr, "")
        return stdout

    def reject(self, **changes):
        self.save({**self.valid, **changes})
        for flags in ((), ("--json",)):
            with self.subTest(flags=flags):
                self.invoke(*flags, code=2)

    def intent(self, turn):
        req = {"kind": "model", "run_id": self.valid["run_id"], "turn": turn,
               "payload": {"phase": "developer"}}
        return {"id": fingerprint(req), "kind": "model", "request": req,
                "dispatch_state": "dispatched"}

    def recorded(self, char, day, status, *usages):
        row = dict(run_id=char * 32, updated_at=f"2026-04-{day:02d}T10:00:00+00:00", status=status)
        receipts = {}
        self.save({**self.valid, **row})
        for turn, usage in enumerate(usages):
            request = dict(kind="model", run_id=row["run_id"], turn=turn,
                           payload=dict(phase="tester", prompt="PRIVATE_PROMPT"))
            output = dict(provider=dict(model="PRIVATE_MODEL", estimated_tokens=82419))
            if usage is not None:
                output["usage"] = usage
            key, digest = fingerprint(request), fingerprint(output)
            receipts[key] = dict(kind="model", output_hash=digest)
            atomic_json(self.runs / row["run_id"] / "receipts" / (key + ".json"),
                        dict(request=request, output=output, output_hash=digest))
        self.save({**self.valid, **row, "model_calls": len(usages), "receipts": receipts})
        return row

    @staticmethod
    def counts(calls, tokens, partial=False):
        return dict(reserved_calls=calls, recorded_calls=calls, unknown_outcomes=0,
                    not_dispatched=0, reported_tokens=tokens, partial=partial)

    def test_select_union_and_limit_before_reading_receipts(self):
        excluded = self.recorded("d", 5, "FAILED", {"input_tokens": 91})
        first = self.recorded("a", 4, "RUNNING", dict(input_tokens=13, output_tokens=4,
                              cached_input_tokens=8, cache_write_input_tokens=3, reasoning_output_tokens=2))
        second = self.recorded("b", 3, "COMPLETED", {"input_tokens": 2, "output_tokens": 3})
        clipped = self.recorded("c", 3, "COMPLETED", {"output_tokens": 71})
        for row in (excluded, clipped):
            path, = (self.runs / row["run_id"] / "receipts").glob("*.json")
            path.write_text("PRIVATE_CORRUPT", encoding="utf-8")
        flags = ("--status", "COMPLETED", "--status", "RUNNING", "--status", "COMPLETED", "--limit", "2")
        self.assertEqual(json.loads(self.invoke(*flags, "--json")), {
            "runs": [{**first, **self.counts(1, 17)}, {**second, **self.counts(1, 5)}],
            "totals": self.counts(2, 22)})
        self.assertEqual(self.invoke(*flags).splitlines()[1:], [
            f"{first['run_id']} {first['updated_at']} RUNNING 1 1 0 0 17",
            f"{second['run_id']} {second['updated_at']} COMPLETED 1 1 0 0 5",
            "Total - - 2 2 0 0 22"])
        for status in ("FAILED", "COMPLETED"):
            self.invoke("--status", status, "--json", code=2)
            self.invoke("--status", status, code=2)

    def test_zero_missing_and_complementary_partial_observations(self):
        zero = self.recorded("a", 4, "COMPLETED", {"input_tokens": 0, "output_tokens": 0})
        missing = self.recorded("b", 3, "FAILED", None)
        split = self.recorded("c", 2, "RUNNING", {"input_tokens": 11}, {"output_tokens": 7})
        self.assertEqual(json.loads(self.invoke("--json")), {
            "runs": [{**zero, **self.counts(1, 0)}, {**missing, **self.counts(1, None, True)},
                     {**split, **self.counts(2, 18, True)}],
            "totals": self.counts(4, 18, True)})
        self.assertEqual(json.loads(self.invoke("--json", "--limit", "1"))["totals"], self.counts(1, 0))
        self.assertEqual(self.invoke().splitlines()[1:], [
            f"{zero['run_id']} {zero['updated_at']} COMPLETED 1 1 0 0 0",
            f"{missing['run_id']} {missing['updated_at']} FAILED 1 1 0 0 - (partial)",
            f"{split['run_id']} {split['updated_at']} RUNNING 2 2 0 0 18 (partial)",
            "Total - - 4 4 0 0 18 (partial)"])

    def test_empty_selection_and_unstarted_reservation(self):
        self.save({**self.valid, "model_calls": 1,
                   "pending": {**self.intent(1), "dispatch_state": "not_started"}})
        self.assertEqual(json.loads(self.invoke("--json", "--status", "RUN")),
                         {"runs": [], "totals": self.counts(0, None)})
        self.assertEqual(self.invoke("--status", "RUN").splitlines()[1:], ["Total - - 0 0 0 0 -"])
        self.assertEqual(json.loads(self.invoke("--json"))["totals"],
                         {**self.counts(0, None), "reserved_calls": 1, "not_dispatched": 1})
        self.assertEqual(self.invoke().splitlines()[-1], "Total - - 1 0 0 1 -")

    def test_allowed_status_and_real_timestamp(self):
        for status in ("RUNNING", "WAITING_EXTERNAL", "NEEDS_DECISION", "BLOCKED_POLICY",
                       "FAILED", "CANCELLED", "COMPLETED"):
            with self.subTest(status=status):
                self.save({**self.valid, "status": status, "updated_at": "2026-04-04T10:00:00.123456+00:00"})
                self.assertEqual(json.loads(self.invoke("--json"))["runs"][0]["status"], status)
                self.assertIn(status, self.invoke())

    def test_reviewer_newline(self):
        self.reject(status="RUNNING\nTotal PRIVATE_MARKER")

    def test_printable_column_injection(self):
        self.reject(status="RUNNING | PRIVATE_MARKER")

    def test_reviewer_bad_timestamp(self):
        self.reject(updated_at="PRIVATE_MARKER")

    def test_unknown_but_well_formed_status(self):
        self.reject(status="PRIVATE_MARKER")

    def test_invalid_offset_minutes(self):
        self.reject(updated_at="2026-04-04T10:00:00+00:60")

    def test_distinct_reservations(self):
        self.save({**self.valid, "model_calls": 2, "abandoned_effects": [self.intent(1)],
                   "pending": self.intent(2)})
        self.assertEqual(json.loads(self.invoke("--json"))["totals"]["unknown_outcomes"], 2)

    def test_same_reservation_cannot_be_pending_and_abandoned(self):
        intent = self.intent(1)
        self.reject(model_calls=2, abandoned_effects=[intent], pending=intent)

    def test_intent_does_not_match_its_id(self):
        intent = self.intent(1)
        intent["request"]["turn"] = 2
        self.reject(model_calls=1, pending=intent)

    def test_unresolved_request_shape_is_checked_independently_of_its_id(self):
        # Isolate each invalid field. A stale ID, a bad count or a damaged
        # receipt would reject the input before reaching the intended guard.
        for field in ("pending", "abandoned_effects"):
            for change in ({"payload": ["PRIVATE_PAYLOAD"]}, {"payload": {"phase": ["PRIVATE_PHASE"]}},
                           {"run_id": "b" * 32}, {"kind": "other"}, {"attempt": False}):
                with self.subTest(field=field, change=change):
                    intent = self.intent(1)
                    intent["request"].update(change)
                    intent["id"] = fingerprint(intent["request"])
                    self.reject(model_calls=1, **{field: intent if field == "pending" else [intent]})

    def test_valid_unresolved_request_and_legacy_absence_still_report(self):
        expected = {**self.counts(0, None, True), "reserved_calls": 1, "unknown_outcomes": 1}
        for field in ("pending", "abandoned_effects"):
            for legacy in (False, True):
                with self.subTest(field=field, legacy=legacy):
                    intent = self.intent(1)
                    if legacy:
                        del intent["request"]
                    self.save({**self.valid, "model_calls": 1,
                               field: intent if field == "pending" else [intent]})
                    result = json.loads(self.invoke("--json"))
                    self.assertEqual(result["totals"], expected)
                    self.assertEqual(len(result["runs"]), 1)
                    self.assertEqual(self.invoke().splitlines()[-1], "Total - - 1 0 1 0 - (partial)")

    def test_intent_identity_is_rejected_before_probing_even_an_absent_receipt(self):
        # A stale request or a miscount must not explain why this fails.
        self.recorded("a", 1, "RUNNING", {"input_tokens": 2, "output_tokens": 4})
        root = self.runs / self.valid["run_id"]
        snapshot = json.loads((root / "state.json").read_bytes())
        valid = dict(id="c" * 64, kind="model", dispatch_state="dispatched")
        for field in ("pending", "abandoned_effects"):
            def save(intent):
                self.save({**snapshot, "model_calls": 2,
                           field: intent if field == "pending" else [intent]})

            save(valid)
            self.assertEqual(json.loads(self.invoke("--json"))["totals"],
                             {**self.counts(1, 6, True), "reserved_calls": 2, "unknown_outcomes": 1})
            for name in ("../PRIVATE_PATH", "PRIVATE_STEM"):
                target = root / "receipts" / (name + ".json")
                save(dict(valid, id=name))
                for present in (False, True):
                    if present:
                        target.write_text("PRIVATE_BODY")
                    original_stat = Path.stat

                    def checked(path, *args, **kwargs):
                        self.assertNotEqual(path, target)
                        return original_stat(path, *args, **kwargs)

                    with self.subTest(field=field, name=name, present=present), patch.object(Path, "stat", checked):
                        self.invoke(code=2)
                        self.invoke("--json", code=2)
                    if present:
                        target.unlink()

    def test_invalid_dispatch_state(self):
        for state in ("invalid", [], None):
            with self.subTest(dispatch_state=state):
                self.reject(model_calls=1, pending={**self.intent(1), "dispatch_state": state})

    def test_historical_started_or_absent_dispatch_remains_unknown(self):
        for dispatch in ("started", None):
            with self.subTest(dispatch=dispatch):
                intent = self.intent(1)
                if dispatch is None:
                    del intent["dispatch_state"]
                else:
                    intent["dispatch_state"] = dispatch
                self.save({**self.valid, "model_calls": 1, "pending": intent})
                expected = {**self.counts(0, None, True), "reserved_calls": 1, "unknown_outcomes": 1}
                self.assertEqual(json.loads(self.invoke("--json"))["totals"], expected)
                self.assertEqual(self.invoke().splitlines()[-1], "Total - - 1 0 1 0 - (partial)")

    def consumed(self, kind, payload, output):
        request = dict(kind=kind, payload=payload, run_id=self.valid["run_id"])
        identity, checksum = fingerprint(request), fingerprint(output)
        atomic_json(self.runs / request["run_id"] / "receipts" / (identity + ".json"),
                    dict(request=request, output=output, output_hash=checksum))
        self.save(dict(self.valid, model_calls=int(kind == "model"),
                       receipts={identity: dict(kind=kind, output_hash=checksum)}))

    def test_rekeyed_receipt_payload_is_checked_even_for_non_model_calls(self):
        for kind in ("model", "verify"):
            with self.subTest(kind=kind):
                output = dict(passed=True)
                self.consumed(kind, {}, output)
                self.assertEqual(json.loads(self.invoke("--json"))["totals"]["recorded_calls"], int(kind == "model"))
                self.invoke()
                # Recompute both the filename and consumed key. The verify
                # case does not exercise any model-only usage handling.
                self.consumed(kind, ["PRIVATE_PAYLOAD"], output)
                for flags in ((), ("--json",)):
                    with self.subTest(flags=flags):
                        self.invoke(*flags, code=2)

    def test_codex_detail_checks_with_consistent_consumed_hashes(self):
        portable = dict(input_tokens=13, output_tokens=4, cached_input_tokens=7)
        data = dict(portable, reasoning_output_tokens=1)
        for valid, invalid in ((dict(usage=portable, provider={}), dict(usage=portable, provider=["PRIVATE_KEY"])),
                               (dict(usage=data), dict(usage=dict(data, reasoning_output_tokens=-1))),
                               (dict(usage=data), dict(usage={"reasoning_output_tokens": 1}))):
            with self.subTest(invalid=invalid):
                self.consumed("model", {}, valid)
                self.assertEqual(json.loads(self.invoke("--json"))["totals"], self.counts(1, 17))
                self.assertTrue(self.invoke().rstrip().endswith("1 1 0 0 17"))
                self.consumed("model", {}, invalid)
                for flags in ((), ("--json",)):
                    self.invoke(*flags, code=2)

    def test_verify_intent_cannot_carry_model_dispatch_or_a_malformed_payload(self):
        intent = dict(kind="verify", id="f" * 64)
        self.save(dict(self.valid, pending=intent))
        self.assertEqual(json.loads(self.invoke("--json"))["totals"], self.counts(0, None))
        self.reject(pending=dict(intent, dispatch_state="dispatched"))
        request = dict(kind="verify", run_id=self.valid["run_id"], payload=["PRIVATE_DATA"])
        self.reject(pending=dict(intent, request=request, id=fingerprint(request)))

    def test_selected_receipt_conflicts_with_not_started_dispatch(self):
        self.consumed("model", {}, dict(usage=dict(input_tokens=0, output_tokens=0)))
        intent = dict(kind="model", id=fingerprint(dict(kind="model", payload={}, run_id=self.valid["run_id"])))
        self.save(dict(self.valid, model_calls=1, pending=dict(intent, dispatch_state="dispatched")))
        self.assertEqual(json.loads(self.invoke("--json"))["totals"], self.counts(1, 0))
        self.reject(model_calls=1, pending=dict(intent, dispatch_state="not_started"))
        self.invoke("--run-id", self.valid["run_id"], command=("usage", "--repairs"), code=2)

    def test_all_or_nothing_after_limit(self):
        self.save({**self.valid, "run_id": "b" * 32, "updated_at": "2026-04-01T10:00:00+00:00",
                   "status": "RUNNING\nTotal PRIVATE_MARKER"})
        result = json.loads(self.invoke("--json", "--limit", "1"))
        self.assertEqual([row["run_id"] for row in result["runs"]], ["a" * 32])
        for flags in ((), ("--json",)):
            with self.subTest(flags=flags):
                self.invoke(*flags, code=2)


if __name__ == "__main__":
    unittest.main()
