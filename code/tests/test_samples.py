"""37-sample regression (architecture §4) on the --llm off pipeline: allocations
as a set and unallocated_budget_usd exact, plus decision_metrics statuses,
meets_limit and values (±0.01). Prints the per-case table when run with -v."""
import os
import sys
import unittest

from agent.creative_baseline import BaselineCreativeProvider
from agent.loader import shared_dataset
from agent.pipeline import run_case
from evaluation.regression import compare, table

SAMPLE_ALLOCATION_PASS = 37      # of 37
SAMPLE_METRICS_PASS = 37


class SampleRegressionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ds = shared_dataset()
        prov = BaselineCreativeProvider.from_dataset(ds)
        cls.checks = compare([run_case(ds, r, prov).row for r in ds.sample_requests])

    def test_all_samples_compared(self):
        self.assertEqual(len(self.checks), 37)

    def test_allocation_pass_count(self):
        if os.environ.get("SHOW_TABLE") or "-v" in sys.argv:
            print("\n" + table(self.checks))
        failing = [c.case_id for c in self.checks if not c.passed]
        self.assertEqual(sum(c.passed for c in self.checks), SAMPLE_ALLOCATION_PASS, failing)

    def test_decision_metrics_pass_count(self):
        issues = {c.case_id: c.metric_issues for c in self.checks if c.metric_issues}
        self.assertEqual(sum(c.metrics_ok for c in self.checks), SAMPLE_METRICS_PASS, issues)


if __name__ == "__main__":
    unittest.main()
