"""Public context inspection from retained snapshots. No provider, Git or checkout data."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from control_plane_core import fingerprint
from agent_runtime.io import atomic_json
from agent_runtime.project import Project
from agent_runtime.project_cli import main
from agent_runtime.store import Store


class ContextReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.product = self.root / "no Git"
        self.product.mkdir()
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(self.root / "state")))
        project = Project(self.product)
        self.key = "a" * 32
        run = project.home / "runs" / self.key
        for directory in (project.home.parent, project.home, run.parent, run):
            directory.mkdir(mode=0o700, parents=True)
        atomic_json(project.settings, {"schema": 1})
        atomic_json(project.current, {"run": self.key})
        policy = {"product": str(self.product), "publication": {"kind": "local"},
                  "execution": {"kind": "podman"}, "auto_merge_ceiling": "none",
                  "path_syntax": "segments-v2", "limits": {"model_calls": 24}}
        self.store = Store(run, dict(run_id=self.key, policy=policy, policy_hash="historical",
                                     runtime_hash="old", effect_epoch=1, model_calls=0,
                                     task=dict(id="TASK-1", attempt=1, turn=0, phase="tester")))
        self.store.save()

    def call(self, sources, *, turn=0, role="tester", verdict="need_context", ask=(),
             omitted=(), retrieval=None, error=False, usage=None):
        task = self.store.state["task"]
        task["turn"] = turn
        payload = dict(phase=role, task=dict(task, context_rounds=turn), sources=sources,
                       goal="PRIVATE GOAL", omitted_paths=list(omitted), retrieval=retrieval or {})
        response = dict(verdict=verdict, requested_files=list(ask), requested_searches=["PRIVATE SEARCH"],
                        summary="PRIVATE SUMMARY", edits=[] if verdict != "ready" else [{"content": "PRIVATE"}])
        output = {"protocol_error": "PRIVATE ERROR"} if error else {"result": response, "provider": {"name": "PRIVATE"}}
        if usage is not None:
            output["usage"] = usage
        self.store.effect("model", payload, lambda _: output)
        self.store.save()
        return self.store.last_effect_id

    def snapshot(self):
        return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in self.root.rglob("*")}

    def invoke(self, *args, expected=0):
        before = self.snapshot()
        with patch("subprocess.Popen", side_effect=AssertionError("external command")), \
                patch("socket.socket", side_effect=AssertionError("network")), \
                redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            code = main(["context", "--product", str(self.product), *args])
        text = out.getvalue() + err.getvalue()
        self.assertEqual(code, expected, text)
        self.assertNotIn("PRIVATE", text)
        self.assertEqual(before, self.snapshot())
        return text

    def test_lookup_cost_and_blank_only_return_do_not_count_cache_twice(self):
        blob = "a" * 64
        self.call({"a.py#L1-L1": dict(content="a\n", sha256=blob, excerpt=dict(start=1, end=1)),
                   "a.py#L4-L4": dict(content="é", sha256=blob, excerpt=dict(start=4, end=4))},
                  role="developer", ask=["a.py"], usage=dict(input_tokens=20, cached_input_tokens=15,
                                                              output_tokens=2))
        self.call({"a.py": dict(content="a\n\n\né", sha256=blob)}, turn=1, role="developer",
                  verdict="ready", retrieval={"synthesis_turn": True})
        first, last = json.loads(self.invoke("--json"))["calls"]
        self.assertEqual(first["lookup_result"], dict(new_bytes=2, new_blank_bytes=2, searches_with_hits=0))
        self.assertEqual(last["repeated_source_bytes"], 4)
        text = self.invoke("--role", "developer")
        self.assertIn("lookup tokens 22 | next input new bytes 2 | of which blank lines 2", text)
        self.assertIn("synthesis turn", text)
        self.assertIn("no new nonblank lines 1", self.invoke("--summary"))

    def test_lookup_returns_are_not_inferred_across_retries_or_unconfirmed_turns(self):
        self.call({}, ask=["app.py"])
        self.store.state["effect_epoch"] += 1
        self.call({}, turn=1)
        self.call({}, turn=2, error=True)
        self.call({}, turn=3, role="developer")
        self.call({}, turn=4, retrieval={"test_correction": {"text": "PRIVATE"}}, verdict="ready")
        calls = json.loads(self.invoke("--json"))["calls"]
        for i in (0, 1, 3):
            self.assertIsNone(calls[i]["lookup_result"])
        self.assertEqual(self.invoke().count("no confirmed adjacent return"), 3)
        self.assertIn("proposed test corrections 0", self.invoke())

    def test_retained_attempts_show_only_paths_and_distinguish_input_from_next_request(self):
        self.call({"old.py": {"content": "PRIVATE"}}, role="test_design", verdict="ready")
        self.store.state["task"].update(attempt=2)
        self.store.state["effect_epoch"] += 1
        self.call({"fixture.py": {"content": "PRIVATE"}, "empty.py": {"content": ""},
                   "big.py": {"omitted": True}, "none": {"missing": True}, "bin": {"binary": True}},
                  ask=["fixture.py", "app.py#L1-L5"], omitted=["slot.py"])
        self.store.state["task"]["search_results"] = {"PRIVATE SEARCH": {"matches": [{"path": "app.py"}]}}
        self.call({"app.py#L1-L5": {"content": "č", "excerpt": {"start": 1, "end": 1}}},
                  turn=1, verdict="blocked", retrieval={"context_followups_remaining": 0,
                                                       "stalled": True, "final_test_turn": True})
        self.store.state["task"] = None
        self.store.save()
        all_rows = json.loads(self.invoke("--json"))["calls"]
        self.assertEqual([r["attempt"] for r in all_rows], [1, 2, 2])
        args = ["--run-id", self.key, "--role", "tester"]
        first, last = json.loads(self.invoke(*args, "--json"))["calls"]
        self.assertEqual(first["full"], ["empty.py", "fixture.py"])
        self.assertEqual(first["omitted"], ["big.py", "slot.py"])
        self.assertEqual(first["missing"], ["none"])
        self.assertEqual(first["binary"], ["bin"])
        self.assertEqual(first["requested_files"], ["fixture.py", "app.py#L1-L5"])
        self.assertEqual(first["requested_searches"], 1)
        self.assertEqual(first["already_supplied"], ["fixture.py"])
        self.assertEqual(last["dropped"], ["empty.py", "fixture.py"])
        self.assertEqual(last["excerpts"], ["app.py#L1-L5"])
        self.assertEqual(last["source_bytes"], len("č".encode()))
        self.assertEqual(last["verdict"], "blocked")
        self.assertEqual(last["followups_remaining"], 0)
        text = self.invoke(*args)
        for expected in ("fixture.py", "requested files", "searches with hits 1 of 1", "excerpts", "omitted", "stalled",
                         "blocked", "final test turn", "proposed test edits 0"):
            self.assertIn(expected, text)
        self.assertNotIn("old.py", text)

    def test_summary_lists_only_structured_chief_routes_and_measured_bytes(self):
        issue = dict(role="reviewer", kind="repeat_finding", reason="PRIVATE")
        self.call({}, role="chief_plan", verdict="fix", retrieval=dict(
            architect_consultation=dict(issue=issue, routes={"fix": "developer"})))
        self.call({}, role="reviewer", turn=1, verdict="ready", retrieval=dict(
            delivery_compaction=dict(level="repair", saved_bytes=6520, raw="PRIVATE")))
        decision, review = json.loads(self.invoke("--json"))["calls"]
        self.assertEqual(decision["consultation"], dict(role="reviewer", trigger="repeat_finding",
                                                       target="developer"))
        self.assertEqual(review["compaction"], dict(level="repair", saved_bytes=6520))
        summary = self.invoke("--summary")
        self.assertIn("repeat_finding | recorded fix -> developer", summary)
        self.assertIn("6520 | token savings unmeasured", summary)

    def test_invalid_compaction_and_chief_action_cannot_inject_diagnostic_text(self):
        self.call({}, role="chief_plan", verdict="PRIVATE", retrieval=dict(
            architect_consultation=dict(issue=dict(role="tester", kind="blocked"),
                                         routes={"PRIVATE": "tester"})))
        self.assertIn("Invalid chief consultation", self.invoke("--json", expected=2))

    def test_invalid_compaction_does_not_print_untrusted_byte_counts(self):
        self.call({}, role="tester", retrieval=dict(delivery_compaction=dict(level="repair", saved_bytes=True)))
        self.assertIn("Invalid delivery compaction", self.invoke("--summary", expected=2))

    def test_architect_final_turn_shows_only_adjustment_counts_and_original_request(self):
        self.call({"app.py": {"content": "PRIVATE"}}, role="architect", ask=["app.py#L1-L500"])
        self.call({"app.py": {"content": "PRIVATE"}}, role="architect", turn=1, verdict="ready",
                  retrieval=dict(final_architect_turn=True, stalled=True, context_followups_remaining=0,
                                 excerpt_adjustments=dict(split=1, rejected=0, extra="PRIVATE")))
        before, final = json.loads(self.invoke("--role", "architect", "--json"))["calls"]
        self.assertEqual(before["requested_files"], ["app.py#L1-L500"])
        self.assertFalse(before["final_architect_turn"])
        self.assertTrue(final["final_architect_turn"])
        self.assertEqual(final["split_ranges"], 1)
        text = self.invoke("--role", "architect")
        self.assertIn("final architect turn | stalled", text)
        self.assertIn("prior ranges split 1 | rejected 0", text)

    def test_unsettled_replacement_and_saved_but_not_consumed_do_not_claim_success(self):
        self.call({}, error=True)
        state = self.store.state
        def fail(_):
            raise RuntimeError("fixture")
        payload = dict(task=dict(state["task"]), phase="tester", sources={})
        with self.assertRaises(RuntimeError):
            self.store.effect("model", payload, fail)
        state["abandoned_effects"] = [state.pop("pending")]
        state["effect_epoch"] += 1
        self.store.after_receipt = fail
        with self.assertRaises(RuntimeError):
            self.call({}, turn=1, verdict="ready")
        rows = json.loads(self.invoke("--json"))["calls"]
        self.assertEqual([row["status"] for row in rows], ["protocol_error", "abandoned_unknown", "saved"])
        self.assertIsNone(rows[1]["edits"])
        self.assertEqual(rows[2]["edits"], 1)
        key = state["pending"]["id"]
        (self.store.root / "receipts" / (key + ".json")).unlink()
        self.assertIn("pending_unknown", self.invoke())
        state["pending"]["dispatch_state"] = "not_started"
        self.store.save()
        self.assertIn("not_dispatched", self.invoke())

    def test_summary_is_path_free_and_preserves_partial_observations_per_attempt(self):
        self.store.state["policy"]["reasoning"] = {"kind": "codex"}
        self.call({"path-secret": {"content": "á"}}, usage={"input_tokens": 0, "output_tokens": 6,
                                                              "reasoning_output_tokens": 2})
        self.call({}, turn=1, verdict="ready", usage={"output_tokens": 3})
        self.store.state["task"]["attempt"] += 1
        self.call({}, usage={})
        text = self.invoke("--summary", "--role", "tester")
        self.assertIn("1 | tester | 2 | 1 | 0 | 0 | 2 | 0* | 9 | -", text)
        self.assertIn("2 | tester | 1 | 1 | 0 | 0 | 0 | - | - | -", text)
        self.assertNotIn("path-secret", text)
        self.assertNotIn("reasoning_output_tokens", self.invoke("--json"))

    def test_control_characters_and_secret_values_are_not_rendered(self):
        self.call({}, ask=["\x1b[2J", "danger\nPRIVATE", "AUTH_TOKEN=PRIVATE", "test\u202epy"])
        row, = json.loads(self.invoke("--json"))["calls"]
        self.assertEqual(row["requested_files"][0], "[invalid path]")
        self.assertNotIn("\u202e", self.invoke())

    def test_long_lists_are_abbreviated_only_in_the_terminal(self):
        names = [f"file{i:02}.py" for i in range(24)]
        self.call({name: {"content": ""} for name in names})
        self.assertIn("use --json for more", self.invoke())
        self.assertNotIn(names[-1], self.invoke())
        row, = json.loads(self.invoke("--json"))["calls"]
        self.assertEqual(row["full"], names)
        self.assertEqual(json.loads(self.invoke("--role", "discovery", "--json"))["calls"], [])

    def test_reject_rehashed_consumed_receipt_even_when_role_filtered_out(self):
        identity = self.call({}, role="developer")
        receipt = self.store.read_receipt(identity)
        receipt["output"]["result"]["verdict"] = "ready"
        receipt["output_hash"] = fingerprint(receipt["output"])
        atomic_json(self.store.root / "receipts" / (identity + ".json"), receipt)
        self.assertIn("Consumed receipt", self.invoke("--role", "tester", expected=2))
