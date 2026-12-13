import unittest
from collections import Counter

from agent.limits import (LimitSelection, check_capacity_vs_cap, parse_reason,
                          select_case_limits, select_limit, whole_dollars)
from agent.loader import shared_dataset


def row(limit_id, reported, effective, cap=50.0, capacity=None, reason="Placement approval.",
        scope="scope_x", ad="ad_x"):
    return {"limit_id": limit_id, "scope_id": scope, "ad_id": ad, "max_spend_usd": cap,
            "remaining_capacity": capacity, "effective_on": effective,
            "reported_on": reported, "reason": reason}


class SelectLimitTest(unittest.TestCase):
    def test_rule(self):
        rows = [
            row("L1", "2026-01-01", "2026-01-01", cap=40),
            row("L2", "2026-01-04", "2026-01-04", cap=60),     # latest applicable
            row("L3", "2026-01-06", "2026-01-06", cap=90),     # reported after as_of
            row("L4", "2026-01-05", "2026-01-12", cap=80),     # effective after deadline
            row("L5", "2026-01-02", "2026-01-02", ad="ad_other"),
        ]
        sel = select_limit(rows, "scope_x", "ad_x", as_of="2026-01-05", decision_deadline="2026-01-08")
        self.assertEqual(sel.limit_id, "L2")
        self.assertEqual(sel.cap_usd, 60)
        why = {e["limit_id"]: e["why"] for e in sel.excluded}
        self.assertEqual(why, {"L1": "superseded", "L3": "reported_after_as_of",
                               "L4": "effective_after_deadline"})

    def test_boundaries_inclusive(self):
        rows = [row("L1", "2026-01-05", "2026-01-08")]
        sel = select_limit(rows, "scope_x", "ad_x", "2026-01-05", "2026-01-08")
        self.assertEqual(sel.limit_id, "L1")

    def test_no_row_means_no_ad_cap(self):
        sel = select_limit([], "scope_x", "ad_x", "2026-01-05", "2026-01-08")
        self.assertIsNone(sel.cap_usd)
        self.assertTrue(sel.fundable)

    def test_same_date_is_ambiguous(self):
        rows = [row("L1", "2026-01-02", "2026-01-02"), row("L2", "2026-01-02", "2026-01-02")]
        with self.assertRaises(ValueError):
            select_limit(rows, "scope_x", "ad_x", "2026-01-05", "2026-01-08")

    def test_zero_cap_and_zero_capacity_block(self):
        zero_cap = select_limit([row("L1", "2026-01-01", "2026-01-01", cap=0)], "scope_x", "ad_x",
                                "2026-01-05", "2026-01-08")
        self.assertFalse(zero_cap.fundable)
        self.assertIn("max_spend_usd 0", zero_cap.block_reason)
        zero_units = select_limit([row("L1", "2026-01-01", "2026-01-01", cap=30, capacity=0)],
                                  "scope_x", "ad_x", "2026-01-05", "2026-01-08")
        self.assertFalse(zero_units.fundable)
        self.assertIn("remaining_capacity 0", zero_units.block_reason)
        no_appts = select_limit([row("L1", "2026-01-01", "2026-01-01", cap=30,
                                     reason="The dealer on this route has no remaining eligible appointments.")],
                                "scope_x", "ad_x", "2026-01-05", "2026-01-08")
        self.assertFalse(no_appts.fundable)

    def test_capacity_guard(self):
        sel = LimitSelection("s", "a", row("L1", "2026-01-01", "2026-01-01", cap=55, capacity=12))
        self.assertIsNone(check_capacity_vs_cap(sel, 9.0))      # 12 x 9 = 108 >= 55 (ad-limit_01)
        with self.assertLogs("agent.limits", level="WARNING"):
            self.assertIsNotNone(check_capacity_vs_cap(sel, 4.0))  # 48 < 55

    def test_whole_dollars(self):
        self.assertEqual(whole_dollars(54.999999999), 55)
        self.assertEqual(whole_dollars(54.6), 54)


class RealLimitsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ds = shared_dataset()
        cls.all = {}
        for req in cls.ds.requests + cls.ds.sample_requests:
            sels, _ = select_case_limits(cls.ds, req)
            cls.all[req.case_id] = sels

    def test_sample_caps(self):
        self.assertEqual(self.all["case_01"][("scope_110", "ad_12")].limit_id, "ad-limit_01")
        self.assertEqual(self.all["case_01"][("scope_110", "ad_12")].cap_usd, 55)
        self.assertEqual(self.all["case_01"][("scope_110", "ad_12")].remaining_capacity, 12)
        self.assertEqual(self.all["case_16"][("scope_93", "ad_69")].cap_usd, 30)
        self.assertEqual(self.all["case_26"][("scope_70", "ad_120")].cap_usd, 25)

    def test_selection_totals_match_v5(self):
        """v5 counts: 424 (scope, ad) pairs; 184 superseded, 116 reported after
        as_of, 68 effective after the deadline; every pair keeps a row."""
        sels = [s for case in self.all.values() for s in case.values()]
        self.assertEqual(len(sels), 424)
        self.assertTrue(all(s.selected for s in sels))
        why = Counter(e["why"] for s in sels for e in s.excluded)
        self.assertEqual(why, Counter(superseded=184, reported_after_as_of=116,
                                      effective_after_deadline=68))

    def test_selected_rows_are_never_provisional_or_next_window(self):
        bad = {"provisional", "next_window", "next_release", "not_current"}
        for case_id, sels in self.all.items():
            for s in sels.values():
                self.assertFalse(bad & set(s.parsed["status"]), (case_id, s.limit_id))

    def test_blocked_pairs(self):
        blocked = [s for case in self.all.values() for s in case.values() if not s.fundable]
        self.assertEqual(len(blocked), 21)
        for s in blocked:
            self.assertTrue(s.cap_usd == 0 or s.remaining_capacity == 0, s.limit_id)

    def test_every_row_has_dollar_cap(self):
        n = self.ds.query("ad_limits", "SELECT count(*) AS n FROM ad_limits WHERE max_spend_usd IS NULL")
        self.assertEqual(n[0]["n"], 0)


class ParseReasonTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ds = shared_dataset()
        cls.reason = {r["limit_id"]: r["reason"] for r in ds.query("ad_limits", "SELECT limit_id, reason FROM ad_limits")}

    def test_test_terms_ad_limit_10(self):
        p = parse_reason(self.reason["ad-limit_10"])
        self.assertEqual(p["test_terms"], {
            "per_arm_usd": 22, "setup_usd": 6, "required_per_arm": 15, "available_per_arm": 34,
            "daily_per_arm": 18, "review_days": 2, "start_date_text": "January 28",
            "result_date_rule": "start + full delivery days + full review days (start = day 0)"})
        self.assertIn("signed_clearance", p["status"])

    def test_test_terms_no_setup(self):
        t = parse_reason(self.reason["ad-limit_22"])["test_terms"]
        self.assertEqual((t["per_arm_usd"], t["setup_usd"], t["required_per_arm"], t["daily_per_arm"]),
                         (23, 0, 19, 21))
        self.assertEqual(t["clearance_begins"], "2026-12-10")

    def test_slot_options(self):
        t = parse_reason(self.reason["ad-limit_698"])["test_terms"]
        self.assertTrue(t["mutually_exclusive"])
        self.assertEqual(t["slots"]["standard"], {"total_usd": 28, "required_per_arm": 24,
                                                  "available_per_arm": 30, "daily_per_arm": 12})
        self.assertEqual(t["slots"]["accelerated"], {"total_usd": 22, "required_per_arm": 16,
                                                     "available_per_arm": 17, "daily_per_arm": 16})
        self.assertEqual((t["review_days"], t["start_date_text"]), (2, "February 22"))

    def test_creative_requirement_handoff(self):
        p = parse_reason(self.reason["ad-limit_771"])
        req = p["creative_requirement"]
        self.assertEqual(req["max_video_seconds"], 4)
        self.assertIn("order-ahead message", req["text"])
        self.assertNotIn("Signed trafficking handoff", req["text"])   # status, not requirement
        self.assertNotIn("approved package", req["text"])             # boilerplate
        self.assertIn("signed_handoff", p["status"])
        self.assertIsNone(p["test_terms"])

    def test_requirement_without_creative_keyword_is_kept(self):
        p = parse_reason("Preliminary slot spec superseded by the signed handoff. The black SKU "
                         "placement is reserved for the all-black shoe shown in the image. "
                         "The white SKU cannot be used in this booking.")
        self.assertIn("white SKU cannot be used", p["creative_requirement"]["text"])
        self.assertIn("superseded_note", p["status"])

    def test_cta_and_language_hints(self):
        req = parse_reason(self.reason["ad-limit_632"])["creative_requirement"]
        self.assertEqual(req["cta_terms"], ["Install Now"])
        self.assertEqual(req["media_kind"], "text_only")
        tel = parse_reason("The current Hyderabad inventory requires the offer explanation in "
                           "Telugu body copy.")["creative_requirement"]
        self.assertEqual(tel["languages"], ["Telugu"])

    def test_block_and_finance_terms(self):
        self.assertEqual(parse_reason(self.reason["ad-limit_715"])["block_quote_usd"], 71)
        p = parse_reason("Signed account finance terms for this full $160 booking. Contribution is "
                         "$9.40 per qualifying order, after merchandise and fulfillment costs.")
        self.assertEqual((p["block_quote_usd"], p["contribution_usd"]), (160, 9.4))
        nxt = parse_reason(self.reason["ad-limit_762"])
        self.assertIn("not_current", nxt["status"])
        self.assertEqual(nxt["contribution_usd"], 7.45)

    def test_cap_in_text(self):
        self.assertEqual(parse_reason(self.reason["ad-limit_01"])["cap_in_text_usd"], 55)

    def test_every_reason_parses(self):
        for lid, text in self.reason.items():
            p = parse_reason(text)
            self.assertIsInstance(p["status"], list, lid)


class CapTextTest(unittest.TestCase):
    """A cap stated in the reason text must equal max_spend_usd on every
    selected row (all 537 requests); limits.py relies on the column alone."""

    def test_text_cap_equals_column_on_every_selected_row(self):
        ds = shared_dataset()
        checked, mismatches = [], []
        for req in ds.requests + ds.sample_requests:
            sels, _ = select_case_limits(ds, req)
            for sel in sels.values():
                text_cap = sel.parsed.get("cap_in_text_usd")
                if not sel.selected or text_cap is None:
                    continue
                checked.append(sel.limit_id)
                if text_cap != sel.cap_usd:
                    mismatches.append((req.case_id, sel.limit_id, text_cap,
                                       sel.selected["max_spend_usd"], sel.selected["reason"]))
        for m in mismatches:
            print("\n  CAP MISMATCH %s %s text=%s max_spend_usd=%s\n    %s" % m)
        print(f"\n  text caps checked on selected rows: {len(set(checked))} distinct "
              f"({len(checked)} selections), mismatches: {len(mismatches)}")
        self.assertEqual(mismatches, [])
        self.assertEqual(len(set(checked)), 4)

    def test_parsed_is_cached(self):
        from unittest import mock
        sel = select_limit([row("L1", "2026-01-01", "2026-01-01")], "scope_x", "ad_x",
                           "2026-01-05", "2026-01-05")
        with mock.patch("agent.limits.parse_reason", wraps=parse_reason) as spy:
            sel.summary(); sel.fundable; sel.creative_requirement; sel.test_terms
            self.assertEqual(spy.call_count, 1)


if __name__ == "__main__":
    unittest.main()
