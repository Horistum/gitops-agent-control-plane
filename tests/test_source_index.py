"""Offline retrieval against actual Git objects, without any model calls."""
from pathlib import Path
import tempfile
import unittest

from agent_runtime.git import GitRepository
from agent_runtime.io import Closed, canonical, digest
from agent_runtime.source_index import SourceIndex
from runtime_support import build_product


class SourceIndexTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        root = Path(temp.name) / "product"
        build_product(root)
        cls.repo = GitRepository(root, "main")
        cls.marker = root / "executed"
        cls.source = (
            "from .maths import add as plus\n"
            "import json as codec\n"
            f"open({str(cls.marker)!r}, 'w').close()\n"
            "class Worker:\n"
            "    @staticmethod\n"
            "    async def compute(n):\n"
            "        def nested():\n"
            "            import pickle as codec\n"
            "        return codec.dumps(plus(n, 2))\n"
        )
        (root / "pkg").mkdir()
        (root / "pkg/worker.py").write_text(cls.source)
        (root / "pkg/maths.py").write_text("def add(a, b): return a + b\n")
        (root / "caller.py").write_text("def invoke():\n    return compute(1)\n")
        (root / "bad.py").write_text("def unfinished(\n")
        (root / "large.py").write_text("def enormous():\n    pass\n" + "# padding\n" * 14000)
        (root / "binary").write_bytes(b"\xff\xfe")
        (root / "a:19:ž.txt").write_text('needle\n' + '\\"\n' * 100)
        cls.repo.text("add", ".")
        cls.repo.text("commit", "-qm", "Index fixtures")
        cls.head = cls.repo.resolve("main")
        (root / "pkg/worker.py").write_text("dirty_worktree = True")
        cls.index = SourceIndex(cls.repo, cls.head)

    def test_inventory_is_neutral_deterministic_and_recovers_omitted_paths(self):
        full = self.index.inventory()
        self.assertEqual(sorted(full["paths"]), sorted(self.repo.tree(self.head)))
        self.assertFalse(full["truncated"])
        partial = self.index.inventory(130)
        self.assertTrue(partial["truncated"])
        self.assertEqual(partial["total"], len(full["paths"]))
        self.assertEqual(partial, SourceIndex(self.repo, self.head).inventory(130))
        path = next(p for p in full["paths"] if p not in partial["paths"])
        self.assertIn(path, [m["path"] for m in self.index.search([path])[path]["matches"]])

    def test_qualified_names_aliases_and_calls_are_static_and_scoped(self):
        rows = self.index.search(["compute", "Worker.compute"])
        method = rows["compute"]["matches"][0]
        self.assertEqual(method["symbol"], "Worker.compute")
        self.assertEqual(method["excerpt"], "pkg/worker.py#L5-L9")
        self.assertEqual(method["calls"], ["codec.dumps", "plus"])
        self.assertEqual(method["imports"], [".maths.add", "json"])
        self.assertEqual(rows["compute"]["matches"][1]["symbol"], "invoke")
        self.assertEqual(rows["Worker.compute"]["matches"], [method])
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.index.search(["dirty_worktree"])["dirty_worktree"]["matches"])

    def test_literal_fallback_preserves_paths_and_binary_metadata(self):
        terms = ["enormous", "unfinished", "needle", "WoRkEr.Py", "--", ".*"]
        rows = self.index.search(terms)
        for key, path in zip(terms, ["large.py", "bad.py", "a:19:ž.txt", "pkg/worker.py"]):
            self.assertEqual(rows[key]["matches"][0]["path"], path)
        self.assertIn("Worker.compute", rows["WoRkEr.Py"]["matches"][0]["symbols"])
        self.assertEqual(rows[".*"]["total_files"], 0)
        values = self.index.context(["binary", "missing.py"])
        self.assertTrue(values["binary"]["binary"])
        self.assertTrue(values["missing.py"]["missing"])

    def test_context_hash_excerpts_and_full_file_recovery(self):
        query = "pkg/worker.py#L6-L7"
        row = self.index.context([query])[query]
        self.assertEqual(row["sha256"], digest(self.source.encode()))
        self.assertEqual(row["content"], "".join(self.source.splitlines(True)[5:7]))
        self.assertEqual(row["excerpt"], {"start": 6, "end": 7, "total_lines": 9})
        self.assertTrue(self.index.context(["a:19:ž.txt"], 500)["a:19:ž.txt"]["omitted"])
        self.assertTrue(self.index.context(["large.py"])["large.py"]["omitted"])
        self.assertEqual(self.index.context(["large.py"], 200000),
                         self.repo.context(self.head, ["large.py"], 200000))

    def test_resolve_places_explicit_files_first_and_deduplicates(self):
        bundle = self.index.resolve(["app.py"], ["compute", "Worker.compute"])
        self.assertEqual(list(bundle["sources"]), ["app.py", "pkg/worker.py#L5-L9"])
        self.assertIn("codec.dumps", bundle["sources"]["pkg/worker.py#L5-L9"]["content"])
        whole = self.index.resolve(["pkg/worker.py"], ["compute"])
        self.assertEqual(list(whole["sources"]), ["pkg/worker.py"])
        self.assertEqual(whole["sources"]["pkg/worker.py"]["content"], self.source)
        limit = len(canonical({"sources": whole["sources"], "matches": {}}))
        tight = self.index.resolve(["pkg/worker.py"], ["compute"], limit)
        self.assertEqual(tight["sources"], whole["sources"])
        retry = self.index.resolve(["large.py", "app.py"], ["enormous"])
        self.assertTrue(retry["sources"]["large.py"]["omitted"])
        self.assertIn("content", retry["sources"]["app.py"])
        key = retry["matches"]["enormous"]["matches"][0]["excerpt"]
        self.assertIn("def enormous", retry["sources"][key]["content"])

    def test_canonical_json_including_metadata_always_fits(self):
        files = ["a:19:ž.txt", "app.py", "missing.py", "bad.py"]
        terms = ["compute", "needle"]
        for limit in [32, 90, 150, 450, 700, 16000]:
            with self.subTest(limit=limit):
                for value in (self.index.inventory(limit), self.index.search(terms, limit),
                              self.index.context(files, limit), self.index.resolve(files, terms, limit)):
                    self.assertLessEqual(len(canonical(value)), limit)
        self.assertTrue(self.index.search(["compute"], 90)["compute"]["truncated"])

    def test_invalid_queries_fail_closed(self):
        for query in ["../secret", ".git/config", "/app.py", "app.py#L0-L1",
                      "app.py#L1-L401", "app.py#L3-L2", "app.py#L1", "x\x00", None]:
            with self.subTest(query=query), self.assertRaises(Closed):
                self.index.context([query])
        for terms in ["query", [""], [1], ["x\ny"], ["x" * 201], ["\ud800"], ["x"] * 65]:
            with self.subTest(terms=terms), self.assertRaises(Closed):
                self.index.search(terms)
        for budget in [True, -1, 0, 3.14]:
            with self.subTest(budget=budget), self.assertRaises(Closed):
                self.index.inventory(budget)
        with self.assertRaises(Closed):
            SourceIndex(self.repo, "main")
