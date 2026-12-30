"""Offline investigation packing over committed Git sources."""
from pathlib import Path
import tempfile
import unittest

from agent_runtime.git import GitRepository
from agent_runtime.io import Closed, canonical
from agent_runtime.source_index import SourceIndex
from experiments.v8.context import pack_supplement, select_sources
from runtime_support import build_product


class ContextPackingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        root = Path(temp.name) / "product"
        build_product(root)
        repo = GitRepository(root, "main")
        for name in ("left", "right"):
            (root / name).write_text('ž "quoted" \\x\n' * 480 + "specific anchor\n")
        (root / "oversize").write_text("something\n" * 15000)
        (root / "wide").write_text(("w" * 800 + "\n") * 650)
        (root / "binary").write_bytes(b"\xff\xfe")
        repo.text("add", ".")
        repo.text("commit", "-qm", "Context fixtures")
        cls.index = SourceIndex(repo, repo.resolve("main"))
        (root / "left").write_text("dirty replacement")

    def test_new_requests_precede_repeated_files_and_use_spare_capacity(self):
        queries = ["left", "right", "app.py", "right"]
        bundle = select_sources(self.index, queries, [], max_bytes=11000, seen=iter(["left"]))
        self.assertLessEqual(len(canonical(bundle)), 11000)
        rows = bundle["sources"]
        self.assertEqual(list(rows)[:3], ["right", "app.py", "left"])
        self.assertEqual(rows["right"], self.index.context(["right"])["right"])
        self.assertTrue(rows["left"]["omitted"])
        self.assertIn("content", rows["app.py"])
        self.assertIn("content", select_sources(self.index, ["left"], [], seen=["left"])["sources"]["left"])

    def test_fair_supplement_preserves_markers_hashes_and_requested_line_bounds(self):
        queries = ["left", "right#L70-L300", "oversize", "app.py"]
        bundle = pack_supplement(self.index, queries, 4200)
        self.assertEqual(bundle["matches"], {})
        self.assertLessEqual(len(canonical(bundle)), 4200)
        rows = bundle["sources"]
        self.assertEqual(list(rows)[:4], queries)
        self.assertIn("content", rows["app.py"])
        for query, prefix in zip(queries, ["left#L1-", "right#L70-", "oversize#L1-"]):
            self.assertTrue(rows[query]["omitted"])
            self.assertNotIn("content", rows[query])
            key, = [k for k in rows if k.startswith(prefix) and k != query]
            self.assertEqual(rows[key], self.index.context([key])[key])
            self.assertTrue(rows[key]["content"])
            self.assertLessEqual(rows[key]["excerpt"]["end"], 300)

    def test_exact_budget_preserves_complete_files_in_order(self):
        queries = ["right", "README.md", "binary", "absent"]
        expected = dict(sources=self.index.context(queries), matches={})
        self.assertEqual(pack_supplement(self.index, queries, len(canonical(expected))), expected)
        self.assertEqual(list(expected["sources"]), queries)
        self.assertTrue(expected["sources"]["absent"]["missing"])
        self.assertTrue(expected["sources"]["binary"]["binary"])

    def test_search_reads_matching_lines_instead_of_an_unrelated_prefix(self):
        for files in ([], ["left"]):
            bundle = select_sources(self.index, files, ["specific anchor"], max_bytes=1500)
            hit = bundle["matches"]["specific anchor"]["matches"][0]
            self.assertIn("specific anchor", bundle["sources"][hit["excerpt"]]["content"])
            self.assertLessEqual(len(canonical(bundle)), 1500)

    def test_large_reads_fall_back_to_bounded_complete_lines(self):
        for query, start, end in [("wide#L101-L500", 101, 500), ("oversize", 1, 400)]:
            bundle = pack_supplement(self.index, [query], 16000)
            self.assertLessEqual(len(canonical(bundle)), 16000)
            rows = bundle["sources"]
            self.assertTrue(rows[query]["omitted"])
            key, = [k for k in rows if k != query]
            self.assertEqual(rows[key], self.index.context([key], 16000)[key])
            self.assertEqual(rows[key]["excerpt"]["start"], start)
            self.assertLessEqual(rows[key]["excerpt"]["end"], end)

    def test_tiny_budgets_have_no_silent_drops_and_queries_remain_validated(self):
        queries = ["left", "binary", "absent"]
        for limit in [125, 350, 780, 2100]:
            bundle = select_sources(self.index, queries, ["specific anchor"], max_bytes=limit)
            self.assertLessEqual(len(canonical(bundle)), limit)
            self.assertTrue(set(queries) <= bundle["sources"].keys())
        for invalid in [True, -1, 10, 34]:
            with self.assertRaises(Closed):
                pack_supplement(self.index, queries, invalid)
        for query in ["../bad", "left#L1-L401", "left#L70-L32"]:
            with self.assertRaises(Closed):
                pack_supplement(self.index, [query], 16000)
