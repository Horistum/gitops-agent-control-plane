"""Small exact replacements, with a real Git run and a local structured peer."""
import copy
import subprocess
import unittest

from control_plane_core.schema import SchemaValidationError, validate_instance
from agent_runtime.authorization import work_binding
from agent_runtime.contracts import ROLE_SCHEMAS, SCOPED_SCHEMAS
from agent_runtime.git import RejectedEdit
from agent_runtime.io import Closed, digest
from agent_runtime.project_edits import (active_regions, bind_regions, editable_regions, materialize,
                                         prepare_changes, region_sources, scoped_provider)
from agent_runtime.project_restore import source_hunks
from agent_runtime.reasoning import provider_request
from agent_runtime.store import Store
from runtime_support import proposal
import test_project_context as fixtures


class Snapshots:
    def __init__(self, base, head=None):
        self.snapshots = {"base": base, "head": head or base}

    def read(self, revision, path):
        return self.snapshots[revision].get(path)

    def changed(self, base, head):
        return {p for p in self.snapshots[base] if self.read(base, p) != self.read(head, p)}


LIMITS = {"edit_bytes": 100000, "context_bytes": 48000}


def planned(files, anchors):
    repo = Snapshots(files)
    sources = {path: {"sha256": digest(data), "observed_sha256": digest(data)} for path, data in files.items()}
    task = {"head": "base", "working_set": sorted(anchors), "memory": {"architect": {"sources": sources}}}
    output = {"working_set": task["working_set"],
              "anchors": [dict(path=p, original=line) for p, rows in anchors.items() for line in rows]}
    task["edit_regions"] = bind_regions(repo, task, output)
    return repo, task


def replace(row, content, delete=False):
    return {"id": row["id"], "content": content, "delete_file": delete}


class RegionTests(unittest.TestCase):
    def test_exact_mixed_line_endings_non_ascii_new_empty_and_deleted_files(self):
        old = "keep\r\nα\r\nunchanged\nreplace\nend"
        repo, task = planned({"p": old.encode(), "gone": b"bye", "empty": b""},
                             {"p": ["replace", "α\n"], "gone": ["bye"], "added": [""], "empty": [""]})
        regions = editable_regions(repo, task, active_regions(repo, task), 100)
        fresh, empty, gone, first, last = regions
        edits, _ = materialize(repo, task, [replace(last, ""), replace(first, "β\r\nγ\r\n"),
                                     replace(gone, "", True), replace(empty, "hello"), replace(fresh, "")], LIMITS)
        self.assertEqual([e["path"] for e in edits], ["added", "empty", "gone", "p"])
        self.assertEqual(edits[-1]["content"], "keep\r\nβ\r\nγ\r\nunchanged\nend")
        self.assertEqual(edits[-1]["expected_sha256"], digest(old.encode()))
        self.assertEqual(edits[0]["expected_sha256"], "")
        self.assertEqual(edits[1]["expected_sha256"], digest(b""))
        self.assertTrue(edits[2]["delete"])

    def test_refuse_nonunique_partial_oversized_overlapping_and_unobserved_anchors(self):
        for anchors in ([""], [" a"], ["a"], ["b", "b"], ["a\nb", "b\na"], ["\n".join(["a"] * 41)]):
            with self.subTest(anchors=anchors), self.assertRaises(Closed):
                planned({"p": b"a\nb\na\n"}, {"p": anchors})
        repo, task = planned({"p": b"a\nb\n"}, {"p": ["b"]})
        plan = {"working_set": ["p"], "anchors": [{"path": "p", "original": "b"}]}
        sources = task["memory"]["architect"]["sources"]
        sources["p#L1-L1"] = dict(sources.pop("p"), excerpt={"start": 1, "end": 1})
        with self.assertRaisesRegex(Closed, "Read the planned"):
            bind_regions(repo, task, plan)
        sources["p#L1-L1"]["excerpt"]["end"] = 2
        self.assertEqual(bind_regions(repo, task, plan), task["edit_regions"])

    def test_anchor_may_span_adjacent_verified_windows_but_not_gaps_or_different_sources(self):
        repo, task = planned({"p": b"a\nb\nc\nd\n"}, {"p": ["b\nc"]})
        plan = dict(working_set=["p"], anchors=[dict(path="p", original="b\nc")])
        sources = task["memory"]["architect"]["sources"]
        blob = sources.pop("p")["sha256"]
        sources["p#L3-L4"] = dict(sha256=blob, observed_sha256=digest(b"c\nd\n"), excerpt=dict(start=3, end=4))
        first = dict(sha256=blob, observed_sha256=digest(b"a\nb\n"), excerpt=dict(start=1, end=2))
        for path, row in [("p#L1-L1", dict(first, excerpt=dict(start=1, end=1))),
                          ("p#L1-L2", dict(first, sha256="stale")),
                          ("p#L1-L2", dict(sha256=blob, omitted=True, excerpt=dict(start=1, end=2))),
                          ("other#L1-L2", first)]:
            sources[path] = row
            with self.subTest(path=path), self.assertRaisesRegex(Closed, "Read the planned"):
                bind_regions(repo, task, plan)
            del sources[path]
        sources["p#L1-L2"] = first
        self.assertEqual(bind_regions(repo, task, plan), task["edit_regions"])

    def test_unknown_stale_repeated_noop_or_escape_refused_before_any_native_write(self):
        repo, task = planned({"x": b"left\nright\n"}, {"x": ["left"]})
        row, = editable_regions(repo, task, active_regions(repo, task), 100)
        good = replace(row, "new\n")
        for values in ([], [replace(row, "new")], [replace(row, "", True)], [good, good],
                       [replace(row, "left\n")], [dict(good, id="c" * 16)]):
            with self.subTest(values=values), self.assertRaises(Closed):
                materialize(repo, task, values, LIMITS)
        task["head"] = "head"
        with self.assertRaisesRegex(Closed, "stale"):
            materialize(repo, task, [good], LIMITS)
        with self.assertRaises(SchemaValidationError):
            validate_instance({"edits": []}, SCOPED_SCHEMAS["developer"])

    def test_repair_uses_post_edit_coordinates_and_only_selected_changes(self):
        repo, task = planned({"f": b"one\nuntouched\nthree\nlast"}, {"f": ["one", "three"]})
        regions = editable_regions(repo, task, active_regions(repo, task), 100)
        replacements = [replace(regions[0], "first\nsecond\n"), replace(regions[1], "")]
        _, updated, _ = prepare_changes(repo, task, {"replacements": replacements}, LIMITS)
        task["current_regions"] = {"head": "head", "spans": updated}
        task["head"] = "head"
        repo.snapshots["head"] = {"f": b"first\nsecond\nuntouched\nlast"}
        spans = active_regions(repo, task)
        self.assertEqual([(s["start"], s["end"]) for s in spans], [(0, 2), (3, 3)])
        task["revision_hunks"] = [{"path": "f", "new_start": 3, "new_end": 3}]
        row, = editable_regions(repo, task, active_regions(repo, task), 100)
        self.assertEqual(row["content"], "")
        (edit,), _, selected = prepare_changes(repo, task, {"replacements": [replace(row, "three\n")]}, LIMITS)
        self.assertEqual(selected[0]["new_end"], 4)
        self.assertEqual(edit["content"], "first\nsecond\nuntouched\nthree\nlast")
        task["revision_hunks"][0].update(new_start=2)
        with self.assertRaises(RejectedEdit):
            active_regions(repo, task)
        task.pop("current_regions")
        repo.snapshots["head"] = {"f": b"one\nDRIFT\nthree\nlast"}
        with self.assertRaises(RejectedEdit):
            active_regions(repo, task)

    def test_equal_neighbors_never_widen_a_repair(self):
        repo, task = planned({"x": b"a\nb\nc\n"}, {"x": ["a", "c"]})
        a, c = editable_regions(repo, task, active_regions(repo, task), 100)
        edits, updated, _ = prepare_changes(repo, task, {"replacements": [
            replace(a, "b\n"), replace(c, "d\n")]}, LIMITS)
        repo.snapshots["head"] = {"x": edits[0]["content"].encode()}
        task.update(head="head", current_regions={"head": "head", "spans": updated})
        one, three = editable_regions(repo, task, active_regions(repo, task), 100)
        self.assertEqual((one["content"], three["content"]), ("b\n", "d\n"))
        changes = source_hunks(repo, dict(task, base="base"))
        self.assertEqual([(h.new_start, h.new_end) for h in changes], [(0, 1), (2, 3)])
        task["revision_hunks"] = [{"path": "x", "new_start": 1, "new_end": 2}]
        with self.assertRaises(RejectedEdit):
            active_regions(repo, task)

    def test_newline_only_source_and_preflight_for_large_files(self):
        _, empty = planned({"x": b"\n"}, {"x": ["\n"]})
        self.assertEqual(empty["edit_regions"]["spans"][0]["end"], 1)
        repo, task = planned({"x": b"keep original\nchange\n"}, {"x": ["change"]})
        with self.assertRaisesRegex(Closed, "commit budget"):
            bind_regions(repo, task, {"working_set": ["x"], "anchors": [
                {"path": "x", "original": "change"}]}, maximum=4)

    def test_correct_schema_and_bounded_windows(self):
        self.assertTrue(scoped_provider({"reasoning": {"kind": "codex"}}))
        self.assertTrue(scoped_provider({"reasoning": {"kind": "command", "protocol": 2}}))
        self.assertFalse(scoped_provider({"reasoning": {"kind": "codex", "worker": {}}}))
        self.assertFalse(scoped_provider({"reasoning": {"kind": "command"}}))
        for phase in SCOPED_SCHEMAS:
            self.assertEqual(provider_request({"phase": phase})["output_schema"], ROLE_SCHEMAS[phase])
            payload = {"phase": phase, "retrieval": {"edit_protocol": "regions/v1"}}
            self.assertEqual(provider_request(payload)["output_schema"], SCOPED_SCHEMAS[phase])
        self.assertEqual(region_sources([dict(path="x", start=n, end=n+1) for n in (0, 3, 200)]),
                         ["x#L1-L14", "x#L190-L211"])


class ScopedDelivery(unittest.TestCase):
    def setUp(self):
        case = self.case = fixtures.ProjectContextTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.config["reasoning"]["protocol"] = 2
        self.base_source = ("def value():\n    return 1\n" + "# private neighbor\n" * 100 + "public = True\n")
        (case.product / "app.py").write_text(self.base_source)
        subprocess.run(["git", "commit", "-qam", "Longer source"], cwd=case.product, check=True)
        case.start()
        self.engine = case.engine
        self.calls = []
        self.engine.reasoning = self
        self.invalid = False

    def execute(self, payload):
        self.calls.append(payload)
        phase = payload["phase"]
        raw = dict(payload, task=dict(payload["task"], context=["app.py"]))
        if phase == "developer":
            row, = payload["retrieval"]["editable_regions"]
            result = proposal(dict(raw, phase="reviewer"))
            result.update(acceptance_evidence=[], replacements=[replace(row, "    return 2\n")])
            if self.invalid:
                result["replacements"].append(replace({"id": "0"*16}, "public = False\n"))
        else:
            result = proposal(raw)
            if phase == "architect":
                result["anchors"] = [dict(path="app.py", original="    return 1")]
        return {"result": result, "usage": {}}

    def test_end_to_end_evidence_and_scope_binding(self):
        status = self.case.stop()
        self.assertEqual(status["status"], "NEEDS_DECISION", status)
        task = self.engine.task
        changed = copy.deepcopy(self.engine.state)
        changed["task"]["edit_regions"]["spans"][0]["end"] += 1
        self.assertNotEqual(work_binding(changed), work_binding(self.engine.state))
        for phase in ("test_design", "developer"):
            request, = [r for r in self.calls if r["phase"] == phase]
            self.assertNotIn("app.py", request["sources"])
            self.assertLess(sum(len(s["content"]) for s in request["sources"].values()), 300)
        self.assertEqual(self.engine.repo.read(task["head"], "app.py").decode(),
                         self.base_source.replace("return 1", "return 2"))
        self.assertEqual(task["independent_baseline"]["junit"]["assertion_failures"], 1)
        self.assertTrue(task["candidate_evidence"]["passed"])
        self.assertEqual(len(source_hunks(self.engine.repo, task)), 1)
        self.assertEqual(self.engine.state["model_calls"], 7)

    def test_off_plan_id_rejects_all_even_when_another_replacement_is_valid(self):
        self.invalid = True
        status = self.case.stop()
        self.assertEqual(status["status"], "BLOCKED_POLICY", status)
        self.assertIn("stale", status["reason"])
        state = Store(self.engine.root).state
        self.assertEqual(state["task"]["base"], state["task"]["head"])
        self.assertIsNone(state["pending"])
        self.assertNotIn("tester", [r["phase"] for r in self.calls])
