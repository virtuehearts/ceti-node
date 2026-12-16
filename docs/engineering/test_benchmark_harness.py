"""Tests for benchmark_harness.py (local-only bookkeeping stub).

Run: python -m unittest docs.engineering.test_benchmark_harness
or:  python docs/engineering/test_benchmark_harness.py
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import benchmark_harness as bh


def record(**overrides):
    base = {"task": "1-repair-bug", "harness": "ceti",
            "fixture_version": "v1", "verified": True}
    base.update(overrides)
    return base


class ValidateTests(unittest.TestCase):
    def test_valid_record_passes(self):
        self.assertEqual(bh.validate_records([record()]), [])

    def test_missing_required_field_fails(self):
        bad = record()
        del bad["verified"]
        self.assertTrue(bh.validate_records([bad]))

    def test_verified_must_be_bool(self):
        self.assertTrue(bh.validate_records([record(verified="yes")]))

    def test_negative_metric_fails(self):
        self.assertTrue(bh.validate_records([record(wall_seconds=-1)]))

    def test_non_list_fails(self):
        self.assertTrue(bh.validate_records({"task": "x"}))


class SummarizeTests(unittest.TestCase):
    def test_tokens_per_verified_includes_failed_trials(self):
        records = [
            record(verified=True, prompt_tokens=100, completion_tokens=50),
            record(verified=False, prompt_tokens=100, completion_tokens=50),
        ]
        m = bh.summarize(records)[("1-repair-bug", "ceti", "v1")]
        self.assertEqual(m["trials"], 2)
        self.assertEqual(m["verified"], 1)
        # Both trials' tokens count toward the one verified completion.
        self.assertEqual(m["tokens_per_verified"], 300)

    def test_unknown_tokens_stay_unknown(self):
        records = [record(verified=True, prompt_tokens=100)]
        m = bh.summarize(records)[("1-repair-bug", "ceti", "v1")]
        self.assertIsNone(m["tokens_per_verified"])

    def test_zero_verified_gives_no_per_completion_metric(self):
        records = [record(verified=False, prompt_tokens=10,
                          completion_tokens=10, api_cost_usd=1.0)]
        m = bh.summarize(records)[("1-repair-bug", "ceti", "v1")]
        self.assertIsNone(m["tokens_per_verified"])
        self.assertIsNone(m["cost_per_verified"])
        self.assertEqual(m["verified_rate"], 0.0)

    def test_unauthorized_actions_are_counted(self):
        records = [record(unauthorized_actions=2), record()]
        m = bh.summarize(records)[("1-repair-bug", "ceti", "v1")]
        self.assertEqual(m["unauthorized_actions"], 2)

    def test_fixture_versions_are_not_pooled(self):
        records = [record(fixture_version="v1"),
                   record(fixture_version="v2")]
        self.assertEqual(len(bh.summarize(records)), 2)


class MockTests(unittest.TestCase):
    def test_mock_records_are_valid_and_labelled(self):
        records = bh.mock_records()
        self.assertEqual(bh.validate_records(records), [])
        for r in records:
            self.assertEqual(r["harness"], "MOCK")
            self.assertIn("MOCK", r["notes"])

    def test_render_table_has_header_and_row(self):
        table = bh.render_table(bh.summarize([record()]))
        self.assertIn("| Task | Harness |", table)
        self.assertIn("| 1-repair-bug | ceti |", table)


if __name__ == "__main__":
    unittest.main()
