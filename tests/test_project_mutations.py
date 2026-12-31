"""Static checks over immutable source, with no product imports or executions."""
from pathlib import Path
import tempfile
import unittest

from agent_runtime.git import GitRepository
from agent_runtime.io import digest
from agent_runtime.project_mutations import MAX_BYTES, select


class Blobs:
    def __init__(self, after, before=None):
        self.data = {"head": after, "base": before or {}}
        self.reads = []

    def read(self, revision, path):
        self.reads.append((revision, path))
        return self.data[revision].get(path)


class MutationSelection(unittest.TestCase):
    def test_selects_exact_git_revision_after_dirty_checkout_and_keeps_bytes(self):
        with tempfile.TemporaryDirectory() as root:
            repo = GitRepository(root, "main")
            repo.command("init", "-q", "-b", "main")
            source = Path(root) / "parser.py"

            def commit(text):
                source.write_bytes(text)
                repo.command("add", "parser.py")
                repo.command("-c", "user.name=Tester", "-c", "user.email=t@example.org",
                             "commit", "-qm", "Fixture")
                return repo.resolve("HEAD")

            before = "def read(ř):\r\n    if ř < 0: raise ValueError('bad')  # č\r\n    return ř".encode()
            after = before.replace(b"< 0", b"<= 0")
            base = commit(before)
            head = commit(after)
            source.write_bytes(b"dirty")
            expected = after.replace(b"raise ValueError('bad')", b"pass")
            self.assertEqual(select(repo, base, head, ["parser.py"]), [
                dict(path="parser.py", line=2, content=expected,
                     original_sha256=digest(after), mutated_sha256=digest(expected))])
            self.assertEqual(source.read_bytes(), b"dirty")
            self.assertEqual(repo.resolve("HEAD"), head)

    def test_prioritizes_nested_shape_and_link_guards_without_changing_iteration(self):
        raw = b"""def check(records, other):
    if other is None:
        raise ValueError("other")
    for record in records:
        if not isinstance(record.get("payload"), dict):
            raise ValueError("payload")
        if (record.get("key") != other["key"] or
                not pattern.fullmatch(record["key"])):
            raise ValueError("key")
"""
        repo = Blobs({"a.py": raw})
        rows = select(repo, "base", "head", ["a.py"])
        self.assertEqual([r["line"] for r in rows], [7, 5, 2])
        for row, name in zip(rows, ["key", "payload", "other"]):
            self.assertEqual(row["content"], raw.replace(f'raise ValueError("{name}")'.encode(), b"pass"))
        self.assertEqual(select(repo, "base", "head", ["a.py"], maximum=1), rows[:1])

    def test_shifted_reformatted_or_duplicate_conditions_are_not_new_evidence(self):
        before = b"def read(n):\n    if n < 0: raise ValueError('old')\n"
        after = b"""# more code
def read(n):
    if (n<0):
        raise ValueError('new')
    if n > 10:
        raise ValueError('repeated condition')
    if n > 10:
        raise ValueError('different error')
"""
        repo = Blobs({"a.py": after}, {"a.py": before})
        self.assertEqual(select(repo, "base", "head", ["a.py"]), [])

    def test_bounded_order_across_files_and_functions(self):
        raw = b"""def first(v):
    if v < 1:
        raise ValueError()
    if v > 99:
        raise ValueError()

class Parse:
    def second(self, v):
        if not v:
            raise ValueError
"""
        blobs = Blobs({"a.py": raw, "b.py": raw})
        rows = select(blobs, "base", "head", ["b.py", "a.py", "a.py"], maximum=30)
        self.assertEqual([(r["path"], r["line"]) for r in rows],
                         [("a.py", 2), ("b.py", 2), ("a.py", 9)])
        self.assertEqual(select(blobs, "base", "head", ["a.py", "b.py"]), rows)
        self.assertEqual(select(blobs, "base", "head", ["a.py"], maximum=0), [])

    def test_no_import_or_product_code_execution_and_no_control_flow_changes(self):
        raw = b"""raise RuntimeError('No product execution')
def check(record):
    if 1 != 2:
        raise ValueError
    if record.pop("key"):
        raise ValueError
    if not record:
        log(record)
        raise ValueError()
    if "key" not in record:
        raise ValueError(write_log(record))
    if (v := record.get("key")):
        raise ValueError()
    while True:
        if not record:
            raise StopIteration
        if not record["ok"]:
            raise ValueError
    if not record:
        raise ValueError
    else:
        return record
    if record.get("stop"):
        raise SystemExit
"""
        self.assertEqual(select(Blobs({"a.py": raw}), "base", "head", ["a.py"]), [])

    def test_bad_text_budget_and_paths_never_promote_the_candidate(self):
        guard = b"def read(x):\n    if not x: raise ValueError\n"
        ignored = ["test_other.py", "../x.py", "/unsafe.py", "tests/f.py", ".private/g.py", "note.txt"]
        after = {**{p: guard for p in ignored}, "bad.py": b"\xff", "syntax.py": b"def{",
                 "old.py": guard, "binary.py": guard + b"\0",
                 "large.py": guard + b"#" * MAX_BYTES, "encoding.py": b"# coding: product\n" + guard}
        repo = Blobs(after, {"old.py": b"def("})
        self.assertEqual(select(repo, "base", "head", [*after, "deleted.py"]), [])
        self.assertFalse(set(ignored).intersection(path for _, path in repo.reads))
