"""Regression for a constructor masking the rejection of a late file."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.project_mutations import select
from test_project_mutations import Blobs


SOURCE = b'''class Snapshot:
    def __init__(self, record, path):
        self.record = record
        self.path = path
        if record.get("mode") == "paused" and path.exists():
            raise ValueError("early")

    def read(self):
        if self.record["mode"] == "paused":
            raise ValueError("late")
        return self.path.read_text()
'''


def sample(source, before=b"", **options):
    repo = Blobs({"module.py": source}, {"module.py": before})
    config = dict(autonomous=True, isolate_fields=True, tracked=[])
    config.update(options)
    return select(repo, "base", "head", ["module.py"], **config)


class Visibility(unittest.TestCase):
    def test_existing_rejection_masks_a_late_file_in_both_static_snapshots(self):
        guard, = sample(SOURCE)
        self.assertEqual((guard["visibility_line"], guard["line"]), (5, 9))
        plain, = sample(SOURCE, isolate_fields=False)
        self.assertEqual(dict(plain, visibility_line=5), guard)
        for enabled, code in ((True, SOURCE), (False, guard["content"])):
            # Execute only a fixed test fixture. No scheduling, sleeps or mocks.
            namespace = {}
            exec(code, namespace)
            snapshot = namespace["Snapshot"]
            for mode in ("paused", "active"):
                with self.subTest(enabled=enabled, mode=mode), tempfile.TemporaryDirectory() as folder:
                    record = {"mode": mode}
                    file = Path(folder) / "artifact"
                    before = snapshot(record, file)
                    file.write_text("published")
                    if mode == "paused":
                        with self.assertRaisesRegex(ValueError, "early"):
                            snapshot(record, file)
                    if enabled and mode == "paused":
                        with self.assertRaisesRegex(ValueError, "late"):
                            before.read()
                    else:
                        self.assertEqual(before.read(), "published")

    def test_nested_checks_aliases_and_multiple_fields(self):
        for condition, line in (
            (b'if record["mode"] == "paused":\n            if path.exists():', 6),
            (b'if path.is_file():\n            if "paused" == record["mode"]:', 5),
            (b'seen = path.exists()\n        if record["mode"] == "paused" and seen:', 5),
            (b'mode = record.get("mode")\n        if mode == "paused" and path.exists():', 6),
        ):
            with self.subTest(condition=condition):
                raw = SOURCE.replace(b'if record.get("mode") == "paused" and path.exists():',
                                     condition).replace(b'raise ValueError("early")', b'    raise ValueError("early")')
                raw = raw.replace(b'if self.record[', b'if self.record and self.record[')
                guards = sample(raw)
                row, = [g for g in guards if "visibility_line" in g]
                self.assertEqual(row["visibility_line"], line)
                self.assertIn(b'raise ValueError("early")', row["content"])
                self.assertNotIn(b'raise ValueError("late")', row["content"])

    def test_constructor_transfers_membership_to_a_separate_read(self):
        code = b'''class Inbox:
    def __init__(this, records, root):
        this.unavailable = set()
        for key, item in records.items():
            if item.get("kind") == "deferred":
                this.unavailable.add(key)
                if (root / key).exists():
                    raise RuntimeError()

    def read(self, key):
        if key in self.unavailable:
            raise RuntimeError()
'''
        guard, = sample(code)
        self.assertEqual((guard["visibility_line"], guard["line"]), (7, 11))
        for changed in (code.replace(b"this.unavailable.add(key)", b"pass"),
                        code.replace(b"in self.unavailable", b"in self.queue")):
            self.assertNotIn("visibility_line", sample(changed)[0])

    def test_no_hint_for_unrelated_fields_siblings_absence_or_stale_aliases(self):
        for raw in (
                SOURCE.replace(b'record.get("mode")', b'record.get("other")'),
                SOURCE.replace(b'== "paused"', b'== "active"', 1),
                SOURCE.replace(b'and path.exists()', b'and not path.exists()'),
                SOURCE.replace(b'and path.exists()', b'or path.exists()'),
                SOURCE.replace(b'and path.exists()', b'and path.read()'),
                SOURCE.replace(b'    def read', b'class Other:\n    def read'),
                SOURCE.replace(b'def __init__', b'def unrelated'),
                SOURCE.replace(b'if record.get', b'seen = path.exists()\n        seen = False\n        if record.get')
                      .replace(b'and path.exists()', b'and seen'),
        ):
            with self.subTest(raw=raw):
                rows = sample(raw)
                self.assertTrue(rows)
                self.assertFalse(any("visibility_line" in g for g in rows))
        self.assertEqual(sample(SOURCE, SOURCE), [])

    def test_same_function_and_unmodified_early_guard(self):
        code = b'''def inspect(row, path, read):
    if path.exists() and row.get("flag") is True:
        raise ValueError()
    data = read()
    if data and row["flag"] is True:
        raise ValueError()
'''
        before = code.split(b"    data")[0]
        row, = sample(code, before)
        self.assertEqual((row["visibility_line"], row["line"]), (2, 5))
        shifted, = sample(b"# shift\n" + code, before)
        self.assertEqual((shifted["visibility_line"], shifted["line"]), (3, 6))
        self.assertEqual(row["target"], shifted["target"])

    def test_isolated_final_alternative_gets_only_its_own_visibility_hint(self):
        condition = b'self.record["mode"] == "paused"'
        other = b'self.record.get("id") != 42'
        late = SOURCE.replace(condition, other + b' or ' + condition)
        whole, tail = sample(late)
        self.assertEqual((whole["visibility_line"], tail["visibility_line"]), (5, 5))
        self.assertEqual(tail["last_or_line"], 9)
        self.assertEqual(sample(late, maximum=1), [tail])
        self.assertEqual(sample(late, maximum=1, tracked=[whole["target"]]), [whole])
        early = SOURCE.replace(condition, condition + b' or ' + other)
        whole, tail = sample(early)
        self.assertEqual(whole["visibility_line"], 5)
        self.assertNotIn("visibility_line", tail)

    def test_overwritten_presence_does_not_displace_a_real_guard(self):
        prefix = "".join(f"def guard{i}(x):\n    if not isinstance(x['n'], int): raise ValueError\n"
                         for i in range(8))
        def sites(assignment):
            text = (f"def inspect(row, path, flag):\n    seen: bool = path.exists()\n    {assignment}\n"
                    "    if row['mode'] == 'paused' and seen:\n        raise ValueError('early')\n"
                    "    if row['mode'] == 'paused':\n        raise ValueError('late')\n")
            return [row["line"] for row in sample((prefix + text).encode())]
        control = sites("seen = flag")
        self.assertNotEqual(control, sites("seen: bool"))
        for assignment in ("seen: bool = flag", "seen = alias = flag", "seen, x = flag, 0",
                           "a, [*seen] = 0, [flag]", "seen |= flag", "del seen"):
            with self.subTest(assignment=assignment):
                self.assertEqual(sites(assignment), control)

    def test_ordinary_and_pinned_checks_keep_priority_and_bounds(self):
        old = b"".join(f"def check{i}(x):\n    if not isinstance(x['n'], int): raise ValueError\n".encode()
                       for i in range(12))
        raw = old + SOURCE
        legacy = sample(raw, isolate_fields=False)
        self.assertEqual(len(legacy), 8)
        self.assertTrue(all("visibility_line" not in row for row in legacy))
        self.assertEqual(sample(raw, tracked=None), sample(raw, tracked=None, isolate_fields=False))
        self.assertEqual(sample(raw, autonomous=False), sample(raw, autonomous=False, isolate_fields=False))
        current = sample(raw)
        self.assertEqual(current[:-1], legacy[:-1])
        self.assertEqual(current[-1]["visibility_line"], 29)
        self.assertEqual(current, sample(raw))
        pinned = [row["target"] for row in legacy]
        self.assertEqual(sample(raw, tracked=pinned), legacy)
        self.assertEqual(sample(raw, maximum=1, tracked=pinned[-1:]), [legacy[-1]])
        with patch("agent_runtime.project_visibility.visibility_lines", side_effect=RecursionError):
            self.assertEqual(sample(raw), legacy)
