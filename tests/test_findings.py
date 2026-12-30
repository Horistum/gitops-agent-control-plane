"""Offline regression and permutation checks for candidate grouping."""
import copy
from itertools import permutations
import json
import random
import unittest

from agent_runtime.findings import explain_pair, group_findings


# Synthetic warehouse data recreates the two audits' partial-observation case.
# The shared symptoms and reproduction matter more than the titles or IDs.
FIRST = dict(
    source="shipping/inventory.py", anchor="if observed[field] else missing",
    title="Totals do not reveal incomplete samples",
    failure="A positive observation count displays the entire stock sum without "
            "qualification. Missing units remain hidden in the report.",
    reproduction="Record two packages for the same shipment. Record only box_count=100 "
                 "for the first and only item_count=20 for the second. The report shows "
                 "Boxes 100 and Items 20 but conceals the observation count for each column.",
    behavior="Inventory reports should identify partial stock observations for each column.",
    compatibility="Preserve explicit zero observations and totals of reported units.",
)
SECOND = dict(
    source="shipping/inventory.py", anchor="    if observed[field] else missing",
    title="Partial coverage invisible in report",
    failure="The report hides incomplete observation coverage. Missing units do not "
            "prevent displaying a stock sum.",
    reproduction="Record two packages for the same shipment, one with box_count=10 and "
                 "another with item_count=5. The report displays Boxes 10 and Items 5 "
                 "without the observation count for either column.",
    behavior="Operators need inventory reports that distinguish incomplete stock records.",
    compatibility="Retain reported totals and distinguish absent observations from zero.",
)


class FindingTests(unittest.TestCase):
    def test_partial_observation_paraphrases_preserve_both_independent_sources(self):
        claims = {"B1": dict(SECOND), "A2": dict(FIRST)}
        before = copy.deepcopy(claims)
        self.assertEqual(group_findings(claims), {"A2": ["A2", "B1"]})
        self.assertEqual(claims, before)
        report = explain_pair(FIRST, SECOND)
        self.assertEqual(report, explain_pair(SECOND, FIRST))
        self.assertEqual(report["reason"], "shared_measurement_candidate")
        self.assertTrue(report["equivalent"])
        self.assertGreaterEqual(report["scores"]["reproduction"], 50)
        for value in FIRST.values():
            self.assertNotIn(value, json.dumps(report))

    def test_stable_representative_and_lossless_membership_under_permutations(self):
        records = {"Z": FIRST, "A": SECOND, "M": dict(FIRST, anchor="other"),
                   "B": dict(FIRST, title="Another title")}
        for order in permutations(records):
            grouped = group_findings({k: records[k] for k in order})
            self.assertEqual(list(grouped.items()), [("A", ["A", "B", "Z"]), ("M", ["M"])])
            self.assertCountEqual([k for group in grouped.values() for k in group], records.keys())

    def test_location_is_exact_except_anchor_margins(self):
        for other in (dict(FIRST, source=FIRST["source"].upper()),
                      dict(FIRST, anchor=FIRST["anchor"].replace(" ", "  ")),
                      dict(FIRST, anchor=FIRST["anchor"].upper())):
            self.assertEqual(explain_pair(FIRST, other)["reason"], "different_location")

    def test_exact_duplicate_can_be_short_but_never_overrides_another_goal(self):
        item = dict(FIRST, failure="crash", reproduction="launch", behavior="open", compatibility="same")
        self.assertTrue(explain_pair(item, dict(item, title="Renamed"))["equivalent"])
        changed = dict(item, behavior="close")
        self.assertEqual(explain_pair(item, changed)["reason"], "different_expectation")

    def test_specific_constraints_veto_similar_records(self):
        for field in ("behavior", "compatibility"):
            for first, second in (
                ("Must accept boxes", "Must reject boxes"),
                ("Use count >= 5", "Use count > 5"),
                ("Allow -2", "Allow 2"),
                ("Keep 'A'", "Keep 'a'"),
                ("Keep `field_id`", "Keep `id_field`"),
                ("Always include stock", "Never include stock"),
                ("Do not hide units", "Do not hide stock"),
                ("Show when present", "Don't show when present"),
                ("Inventory controls stock", "Stock controls inventory"),
            ):
                with self.subTest(field=field, expectation=second):
                    left = dict(FIRST, **{field: FIRST[field] + " " + first})
                    right = dict(FIRST, reproduction=SECOND["reproduction"],
                                 **{field: FIRST[field] + " " + second})
                    self.assertFalse(explain_pair(left, right)["equivalent"])

    def test_each_gate_rejects_independent_evidence(self):
        for field, unrelated in (
            ("reproduction", "Restore an archived warehouse export and reload shipments."),
            ("failure", "Notification subscriptions consume duplicate records."),
            ("behavior", "Refuse malformed labels before archiving snapshots."),
        ):
            with self.subTest(field=field):
                other = dict(SECOND, **{field: unrelated})
                self.assertFalse(explain_pair(FIRST, other)["equivalent"])

    def test_negated_observations_cannot_share_a_measurement(self):
        for field in ("failure", "reproduction"):
            with self.subTest(field=field):
                left = dict(FIRST, **{field: FIRST[field] + " Stock is visible."})
                right = dict(FIRST, **{field: FIRST[field] + " Stock is not visible."})
                self.assertFalse(explain_pair(left, right)["equivalent"])

    def test_distinct_endpoints_never_collapse_through_a_shared_match(self):
        left = "orange yellow green blue"
        right = "circle square triangle ellipse"
        a, b, c = [dict(FIRST, reproduction=s) for s in (left + " " + right, left, right)]
        self.assertTrue(explain_pair(a, b)["equivalent"])
        self.assertTrue(explain_pair(a, c)["equivalent"])
        self.assertFalse(explain_pair(b, c)["equivalent"])
        self.assertEqual(group_findings({"a": a, "b": b, "c": c}), {"a": ["a", "b"], "c": ["c"]})

    def test_generated_cases_remain_pairwise_compatible_and_order_independent(self):
        rng = random.Random(177)
        for _ in range(50):
            claims = {}
            for key in "abcdefgh":
                sample = rng.sample(SECOND["reproduction"].split(), rng.randrange(8, 24))
                claims[key] = dict(FIRST, reproduction=" ".join(sample),
                                   behavior=FIRST["behavior"] + rng.choice(["", " Never hide stock."]))
            groups = group_findings(claims)
            self.assertEqual(groups, group_findings(dict(reversed(list(claims.items())))))
            self.assertCountEqual([k for members in groups.values() for k in members], claims.keys())
            for members in groups.values():
                for x, y in permutations(members, 2):
                    self.assertTrue(explain_pair(claims[x], claims[y])["equivalent"])

    def test_incomplete_or_malformed_claims_cannot_silently_disappear(self):
        self.assertEqual(group_findings({}), {})
        for malformed in (None, [], {1: FIRST}, {" ": FIRST}, {"a": None}, {"a": {}}):
            with self.assertRaises(ValueError):
                group_findings(malformed)
        for field in FIRST:
            for bad in (None, "", " ", 3, {}):
                with self.subTest(field=field, bad=bad), self.assertRaises(ValueError):
                    group_findings({"a": FIRST, "b": dict(SECOND, **{field: bad})})
