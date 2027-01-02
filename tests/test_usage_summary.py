"""Public, human-readable usage output from an in-memory report."""
import json
import re
import unittest

from agent_runtime.project_status import usage_table


def report(*usages, unknown=0, undispatched=0):
    fields = ("input_tokens", "output_tokens", "cached_input_tokens")
    return {
        "reserved_calls": len(usages) + unknown + undispatched,
        "recorded_calls": len(usages),
        "unknown_outcomes": unknown,
        "not_dispatched": undispatched,
        "calls_without_usage": sum(not usage for usage in usages),
        "protocol_errors": 0,
        "reported_tokens": {k: sum(u.get(k, 0) for u in usages) for k in fields},
        "token_observations": {k: sum(k in u for u in usages) for k in fields},
        "calls": [{"phase": "developer", "usage": u, "status": "recorded"} for u in usages],
    }


class UsageSummaryTests(unittest.TestCase):
    def assert_summary(self, value, expected):
        rendered = usage_table(value)
        self.assertEqual(re.findall(r"^Reported tokens +(.+)$", rendered, re.M), [expected])

    def test_sums_all_reported_input_and_output(self):
        self.assert_summary(report({"input_tokens": 11, "output_tokens": 7},
                                   {"input_tokens": 13, "output_tokens": 5}), "36")

    def test_missing_and_explicit_zero_are_distinct(self):
        self.assert_summary(report(), "-")
        self.assert_summary(report({}), "-")
        self.assert_summary(report({"input_tokens": 0, "output_tokens": 0}), "0")
        self.assert_summary(report({"input_tokens": 0}), "0 (partial)")
        self.assert_summary(report({"output_tokens": 0}), "0 (partial)")

    def test_partial_coverage_is_checked_per_counter(self):
        both = {"input_tokens": 11, "output_tokens": 7}
        self.assert_summary(report(both, {}), "18 (partial)")
        self.assert_summary(report({"input_tokens": 11}, {"output_tokens": 7}), "18 (partial)")
        self.assert_summary(report(both, {"input_tokens": 3}), "21 (partial)")
        self.assert_summary(report(both, {"output_tokens": 3}), "21 (partial)")

    def test_unknown_outcome_marks_observed_totals_partial(self):
        self.assert_summary(report(unknown=1), "-")
        self.assert_summary(report({"input_tokens": 11, "output_tokens": 7}, unknown=2), "18 (partial)")
        self.assert_summary(report({"input_tokens": 0, "output_tokens": 0}, unknown=1), "0 (partial)")

    def test_undispatched_reservations_do_not_reduce_coverage(self):
        self.assert_summary(report(undispatched=1), "-")
        self.assert_summary(report({"input_tokens": 11, "output_tokens": 7}, undispatched=2), "18")

    def test_admission_estimates_and_cached_input_are_excluded(self):
        value = report({"input_tokens": 11, "output_tokens": 7, "cached_input_tokens": 9}, {})
        value["token_budget"] = {"charged": 100, "limit": 500, "estimated_tokens": 82, "remaining": 400}
        self.assert_summary(value, "18 (partial)")
        missing = report({})
        missing["token_budget"] = {"charged": 82, "limit": 500, "estimated_tokens": 82, "remaining": 418}
        self.assert_summary(missing, "-")

    def test_protocol_error_can_still_have_reported_usage(self):
        for usage, expected in (({"input_tokens": 11, "output_tokens": 7}, "18"), ({}, "-")):
            with self.subTest(usage=usage):
                value = report(usage)
                value["protocol_errors"] = 1
                value["calls"][0]["status"] = "protocol_error"
                self.assert_summary(value, expected)

    def test_preserves_accounting_roles_totals_and_json_input(self):
        value = report({"input_tokens": 11, "output_tokens": 7, "cached_input_tokens": 3}, {},
                       unknown=1, undispatched=2)
        value["token_budget"] = {"charged": 100, "limit": 500, "estimated_tokens": 82, "remaining": 400}
        before = json.dumps(value)
        summary, roles = usage_table(value).split("\n\n")
        self.assertEqual(json.dumps(value), before)
        self.assertEqual([re.sub(" +", " ", line) for line in summary.splitlines()], [
            "Reserved calls 5", "Recorded calls 2", "Unknown outcomes 1", "Not dispatched 2",
            "Calls without usage 1", "Protocol errors 0", "Reported tokens 18 (partial)",
            "Token admission 100 / 500", "Estimated portion 82", "Remaining 400",
        ])
        self.assertEqual(roles.splitlines(), [
            "Role | Recorded calls | Input | Output | Cached input",
            "developer | 2 | 11 (1/2) | 7 (1/2) | 3 (1/2)",
            "Total | 2 | 11 (1/2) | 7 (1/2) | 3 (1/2)",
            "Cached input is included in input. Fractions show partial coverage. A dash means unreported.",
        ])
