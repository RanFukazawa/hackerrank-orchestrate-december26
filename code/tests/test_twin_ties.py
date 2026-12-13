"""Invariants of the phase-1 twin-tie report (code/scripts/twin_ties.py)."""
import sys
import unittest
from collections import Counter
from pathlib import Path

from agent.loader import shared_dataset

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import twin_ties  # noqa: E402

# Twin pairs that appear in two cases with requirements pointing at different
# twins: a sound check must pick opposite survivors (or leave one undecided).
MIRRORED = [("case_132", "case_516"), ("case_157", "case_242"), ("case_171", "case_581"),
            ("case_267", "case_276"), ("case_304", "case_610"), ("case_326", "case_599"),
            ("case_407", "case_451"), ("case_64", "case_572"), ("case_75", "case_103"),
            ("case_162", "case_625"), ("case_188", "case_303"), ("case_236", "case_570"),
            ("case_61", "case_257")]


class TwinTieTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = {r["case_id"]: r for r in twin_ties.run(shared_dataset())}

    def test_thirty_ties_one_per_case(self):
        self.assertEqual(len(self.rows), 30)

    def test_limit_row_never_decides(self):
        self.assertTrue(all(r["limit_decides"] is None for r in self.rows.values()))

    def test_verdict_counts(self):
        self.assertEqual(Counter(r["verdict"][0] for r in self.rows.values()),
                         Counter(A=9, B=16, C=5))

    def test_mirrored_pairs_pick_opposite_twins(self):
        for a, b in MIRRORED:
            sa, sb = self.rows[a]["survivor"], self.rows[b]["survivor"]
            if sa and sb:
                self.assertNotEqual(sa, sb, (a, b))

    def test_known_decisions(self):
        self.assertEqual(self.rows["case_570"]["survivor"], "ad_12")   # caption-only, no media
        self.assertEqual(self.rows["case_162"]["survivor"], "ad_75")   # Learn More + route caption
        self.assertEqual(self.rows["case_625"]["survivor"], "ad_76")   # Book Now
        self.assertEqual(self.rows["case_188"]["survivor"], "ad_34")   # exactly one image
        self.assertIsNone(self.rows["case_101"]["survivor"])           # same copy, image differs


if __name__ == "__main__":
    unittest.main()
