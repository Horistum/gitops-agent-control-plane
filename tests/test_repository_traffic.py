"""Offline regression tests for the maintainer-only traffic comparison."""
from datetime import date
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import repository_traffic as traffic


CHANGE = date(2026, 12, 31)
DAY = traffic.DAY


def response(metric, *entries):
    rows = [{"timestamp": f"{CHANGE + offset * DAY}T00:00:00Z", "count": count, "uniques": count}
            for offset, count in entries]
    return {"status": 200, "data": {"count": sum(r["count"] for r in rows), metric: rows}}


class TrafficTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "baseline.json"
        get = patch.object(traffic.GhApi, "get")
        self.get = get.start()
        self.addCleanup(get.stop)

    def test_sparse_weeks_exclude_merge_and_partial_days(self):
        self.get.side_effect = [
            response("views", (-8, 8), (-7, 2), (-1, 4), (0, 7)),
            response("clones"),
            response("views", (0, 3), (1, 4), (7, 5), (8, 10)),
            response("clones", (3, 5)),
        ]
        traffic.measure("before", CHANGE, self.path, CHANGE)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(self.path.read_text())["views"], 6)
        report = traffic.measure("after", CHANGE, self.path, CHANGE + 8 * DAY)
        self.assertIn("2026-12-24 to 2026-12-30 vs 2027-01-01 to 2027-01-07", report)
        self.assertIn("views: 6 -> 9 (+3, +50.0%)", report)
        self.assertIn("clones: 0 -> 5 (+5, n/a)", report)
        self.assertEqual([call.args[0].split("/traffic/")[1] for call in self.get.call_args_list],
                         ["views?per=day", "clones?per=day"] * 2)

    def test_incomplete_or_expired_window_never_queries_github(self):
        for offset in (-1, 7):
            with self.assertRaisesRegex(ValueError, "Capture this window"):
                traffic.measure("before", CHANGE, self.path, CHANGE + offset * DAY)
        self.get.assert_not_called()

    def test_missing_or_unreliable_data_never_produces_a_baseline(self):
        for result in ({"status": 403}, {"status": 200, "data": {"count": 0}},
                       response("views", (-1, 2), (-1, 3)), response("views", (-1, -1)),
                       response("views", (-15, 5)), response("views", (1, 3)),
                       {"status": 200, "data": {"views": [], "count": 1}}):
            self.get.return_value = result
            with self.assertRaises(ValueError):
                traffic.measure("before", CHANGE, self.path, CHANGE)
            self.assertFalse(self.path.exists())
        self.get.side_effect = [response("views"), {"status": 404}]
        with self.assertRaisesRegex(ValueError, "clones"):
            traffic.measure("before", CHANGE, self.path, CHANGE)
        self.assertFalse(self.path.exists())

    def test_refuse_wrong_baseline_and_checkout_writes(self):
        self.path.write_text('{"repository": "other/repo", "change_utc": "2026-12-31"}')
        with self.assertRaisesRegex(ValueError, "does not match"):
            traffic.measure("after", CHANGE, self.path, CHANGE + 9 * DAY)
        with self.assertRaisesRegex(ValueError, "outside"):
            traffic.measure("before", CHANGE, traffic.ROOT / self.path.name, CHANGE)
        self.get.assert_not_called()
        self.get.side_effect = [response("views"), response("clones")]
        with self.assertRaises(FileExistsError):
            traffic.measure("before", CHANGE, self.path, CHANGE)
