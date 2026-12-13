"""A/B audit-text keyword map (architecture R33). Text flags only; the
audit_gate handler that uses them comes later."""
import re
import unittest
from collections import Counter

from agent.audit import (AUDIT_COLUMNS, AUDIT_FLAGS, AUDIT_RULES, comparison_flags,
                         is_clean, row_flags, text_flags)
from agent.loader import shared_dataset

ROW_FLAGS = {"clean_assignment": 198, "contaminated": 10, "cross_listed": 3, "repeat_panel": 9,
             "eligibility_after_randomization": 9, "cta_difference_reported": 16,
             "audit_open": 3, "key_mapping_mismatch": 3, "session_keyed_measure": 3,
             "post_hoc_adjustment": 3}
COMPARISON_FLAGS = {"clean_assignment": 94, "contaminated": 4, "cross_listed": 1,
                    "repeat_panel": 3, "eligibility_after_randomization": 3,
                    "cta_difference_reported": 8, "audit_open": 1,
                    "key_mapping_mismatch": 1, "session_keyed_measure": 1,
                    "post_hoc_adjustment": 1}
NOT_CLEAN = {
    "ab-test_52": {"contaminated", "cross_listed", "repeat_panel"},
    "ab-test_219": {"contaminated", "eligibility_after_randomization"},
    "ab-test_541": {"contaminated", "eligibility_after_randomization", "repeat_panel"},
    "ab-test_596": {"contaminated", "eligibility_after_randomization", "repeat_panel",
                    "key_mapping_mismatch"},
    # phase 3: these two were clean in phase 2 because their sentences set no flag
    "ab-test_58": {"clean_assignment", "audit_open", "session_keyed_measure"},
    "ab-test_161": {"clean_assignment", "post_hoc_adjustment"},
    **{f"ab-test_{n}": {"clean_assignment", "cta_difference_reported"}
       for n in (127, 246, 249, 376, 379, 394, 536, 612)},
}


class AuditTextTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = shared_dataset().query("ab_tests", "SELECT * FROM ab_tests")

    def test_table_shape(self):
        self.assertEqual(len(self.rows), 210)
        self.assertEqual(len({r["comparison_id"] for r in self.rows}), 98)
        distinct = {c: len({r[c] for r in self.rows}) for c in AUDIT_COLUMNS}
        self.assertEqual(distinct, {"assignment_method": 195, "changed_element": 126,
                                    "held_fixed": 118})

    def test_pinned_row_counts(self):
        c = Counter()
        for r in self.rows:
            c.update(row_flags(r))
        self.assertEqual(dict(c), ROW_FLAGS)
        self.assertEqual(sum(1 for r in self.rows if not row_flags(r)), 0)

    def test_pinned_comparison_counts(self):
        cf = comparison_flags(self.rows)
        c = Counter()
        for f in cf.values():
            c.update(f)
        self.assertEqual(dict(c), COMPARISON_FLAGS)
        self.assertEqual(sum(is_clean(f) for f in cf.values()), 84)
        self.assertEqual({k: set(v) for k, v in cf.items() if not is_clean(v)}, NOT_CLEAN)

    def test_every_pattern_matches_something(self):
        for flag, p in AUDIT_RULES:
            self.assertIn(flag, AUDIT_FLAGS)
            rx = re.compile(p, re.I)
            hit = any(rx.search(" ".join((r[c] or "").split())) for r in self.rows for c in AUDIT_COLUMNS)
            self.assertTrue(hit, f"dead pattern for {flag}: {p}")

    def test_phrases(self):
        self.assertEqual(text_flags("Owner-signed pilot audit. Eligibility was established before "
                                    "randomization."), {"clean_assignment"})
        self.assertEqual(text_flags("The retained part of the treatment was also paced to the "
                                    "high-intent pickup audience after assignment."),
                         {"eligibility_after_randomization"})
        # a declared CTA test is the treatment, not a reported difference
        self.assertEqual(text_flags("The CTA changed from “Shop now” to “Order now”."), frozenset())
        self.assertEqual(text_flags("The traffic handoff also reports a CTA difference."),
                         {"cta_difference_reported"})
        self.assertFalse(is_clean(frozenset()))

    def test_phase3_sentences(self):
        self.assertEqual(text_flags("The publisher check for both treatment batches is still open "
                                    "at the booking cutoff, including migrated draft IDs."),
                         {"audit_open"})
        self.assertEqual(text_flags("The refill block used the legacy CRM household mapping."),
                         {"key_mapping_mismatch"})
        self.assertEqual(text_flags("The draft-to-publish dashboard keys completion rows to "
                                    "browser sessions."), {"session_keyed_measure"})
        self.assertEqual(text_flags("The returns team added seven returns for the second "
                                    "treatment block."), {"post_hoc_adjustment"})


if __name__ == "__main__":
    unittest.main()
