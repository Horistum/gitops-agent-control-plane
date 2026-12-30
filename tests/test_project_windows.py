"""Role-scoped read reuse, Git-anchored excerpts and offline byte accounting."""
import json
import unittest
from unittest.mock import patch

from agent_runtime.controller import Controller
from agent_runtime.git import GitRepository
from agent_runtime.io import digest
from agent_runtime.project_context import lookup_stalled, read_sources
import test_project_context as fixtures
import test_project_context_report as reports
import test_project_handoff as handoff


class ProjectWindowTests(unittest.TestCase):
    def fixture(self, cls):
        case = cls()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def snapshot(self):
        case = self.fixture(fixtures.ProjectContextTests)
        repo = GitRepository(case.product, "main")
        lines = [f"# řádek {n}\r\n" for n in range(1, 551)]
        lines[-1] = "last line"
        (case.product / "lines.py").write_bytes("".join(lines).encode())
        repo.command("add", "lines.py")
        repo.command("commit", "-qm", "Overlapping excerpts")
        return repo, repo.resolve("main"), lines

    def test_nested_and_partial_ranges_reclaim_slots_preserving_exact_git_lines(self):
        repo, head, lines = self.snapshot()
        paths = ["lines.py#L250-L560", "lines.py#L12-L20", "lines.py#L1-L400"]
        sources, omitted = read_sources(repo, head, paths, ["app.py", "lines.py#L401-L550"], 100000)
        self.assertEqual(omitted, [])
        self.assertEqual(set(sources), {"lines.py#L1-L400", "lines.py#L401-L550", "app.py"})
        self.assertEqual(sources, repo.context(head, sources, 100000))
        self.assertEqual(sources["lines.py#L1-L400"]["content"] + sources["lines.py#L401-L550"]["content"],
                         "".join(lines))

    def test_pressure_keeps_the_higher_priority_range_and_fits_just_the_missing_lines(self):
        repo, head, lines = self.snapshot()
        size = len("".join(lines[:60]).encode())
        paths = ["lines.py#L1-L40", "lines.py#L31-L60"]
        sources, _ = read_sources(repo, head, paths, [], size)
        self.assertEqual(list(sources), ["lines.py#L1-L40", "lines.py#L41-L60"])
        self.assertEqual(sources, repo.context(head, sources, size))
        task = {"requested_files": paths, "context_activity": [{"kind": "need_context"}]}
        previous = {"sources": {"lines.py": {"observed_sha256": sources[paths[0]]["sha256"]}}}
        self.assertTrue(lookup_stalled(task, previous, sources))
        sources, _ = read_sources(repo, head, paths, [], size - 1)
        self.assertEqual(sources[paths[0]]["content"], "".join(lines[:40]))
        self.assertTrue(sources[paths[1]]["omitted"])
        self.assertFalse(lookup_stalled(task, previous, sources))

    def test_developer_keeps_named_dependency_and_adjacent_lines_after_restart(self):
        case = self.fixture(handoff.SharedSourceTests)
        case.start()
        original = case.execute

        def lookup(payload):
            response = original(payload)
            response["result"]["requested_files"] = ["store.py#L120-L180", "cli.py#L1-L40"]
            return response

        with patch.object(case, "execute", side_effect=lookup):
            self.assertEqual(case.engine.tick()["phase"], "developer")
        previous = case.requests[-1]
        (case.case.product / "usage.py").write_text("dirty worktree\n")
        class Crash(BaseException):
            pass

        def crash(_):
            raise Crash()

        resumed = Controller(case.engine.root, reasoning=case)
        resumed.store.after_receipt = crash
        with patch.object(case, "execute", side_effect=lookup), self.assertRaises(Crash):
            resumed.tick()
        calls = len(case.requests)
        resumed = Controller(case.engine.root, reasoning=case)
        self.assertEqual(resumed.tick()["phase"], "developer")
        self.assertEqual(len(case.requests), calls)
        current = case.requests[-1]
        self.assertEqual(current["retrieval"]["editable_regions"], previous["retrieval"]["editable_regions"])
        supplied = current["sources"]
        self.assertEqual(supplied["usage.py"], previous["sources"]["usage.py"])
        self.assertIn("store.py#L120-L180", supplied)
        self.assertIn("store.py#L21-L119", supplied)
        self.assertNotIn("store.py#L21-L120", supplied)
        self.assertEqual(supplied, resumed.repo.context(resumed.task["head"], supplied, 100000))
        self.assertNotIn("ARCHITECT PRIVATE", json.dumps(current))
        self.assertNotIn("private.py", supplied)
        resumed.tick()
        self.assertNotIn("usage.py", case.requests[-1]["sources"])
        self.assertNotIn("store.py#L21-L119", case.requests[-1]["sources"])

    def test_report_counts_overlaps_and_utf8_in_receipt_order_without_source_text(self):
        case = self.fixture(reports.ContextReportTests)
        lines = ["PRIVATE\n", "ř\r\n", "next\n", "end"]
        text = "".join(lines)
        sha = digest(text.encode())

        def block(start, end):
            return {f"view.py#L{start}-L{end}": {
                "excerpt": dict(start=start, end=end, total_lines=4), "sha256": sha,
                "content": "".join(lines[start - 1:end])}}

        case.call({"view.py": {"content": text, "sha256": sha}}, turn=2)
        case.call({**block(1, 2), **block(2, 3)}, turn=0)
        case.call(block(2, 3), turn=1)
        case.call({"view.py": {"content": text + "!", "sha256": digest((text + "!").encode())}}, turn=3)
        case.call(block(1, 2), role="architect", turn=4)
        case.store.state["task"]["attempt"] += 1
        case.call(block(1, 2))
        raw = case.invoke("--json")
        self.assertNotIn(sha, raw)
        self.assertNotIn("_spans", raw)
        rows = json.loads(raw)["calls"]
        pairs = [(r["unique_source_bytes"], r["repeated_source_bytes"]) for r in rows]
        self.assertEqual(pairs, [(17, 4), (0, 9), (3, 17), (21, 0), (12, 0), (12, 0)])
        for row in rows:
            self.assertEqual(row["source_bytes"], row["unique_source_bytes"] + row["repeated_source_bytes"])
        summary = case.invoke("--summary", "--role", "tester")
        self.assertIn(" | Unique bytes | Repeated bytes", summary)
        self.assertIn(" | 41 | 30", summary)
        self.assertNotIn("view.py", summary)
