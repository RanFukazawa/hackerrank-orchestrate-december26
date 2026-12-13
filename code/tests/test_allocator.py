"""Allocator (architecture §2.1, R17, R32): qualification reason codes, ranking
by objective with the tie order, greedy whole-dollar fill, the fill tool, the
catalog-only creative baseline and the worked fills from the samples."""
import unittest
from collections import Counter

from agent.allocator import allocate_case, rank
from agent.creative import Requirement
from agent.creative_baseline import BaselineCreativeProvider, media_info
from agent.loader import shared_dataset

from tests.synthetic import NO, UNCLEAR, YES, case, decision, limit, pair, request, verdict

# Sweep over the 500 scored requests (eligible pairs only), --llm off.
SWEEP_VERDICTS = {None: 977, "unclear": 121, "no": 9}
SWEEP_REASONS = {"creative_unclear": 121, "secondary_fails_limit": 67,
                 "primary_not_confirmed": 41, "limit_blocked": 17, "secondary_unknown": 12,
                 "creative_no": 9, "net_not_positive": 2}
SWEEP_CASES_FUNDED = 434
SWEEP_CASES_NOTHING_FUNDED = 66


def _fill(case_id):
    ds = shared_dataset()
    ca = allocate_case(ds, ds.request(case_id), BaselineCreativeProvider.from_dataset(ds))
    return ca, ca.reference_fill()


class WorkedFillTest(unittest.TestCase):
    """The four sample fills named in the architecture (§2.1, R17)."""

    def assertFill(self, case_id, allocations, unallocated):
        ca, f = _fill(case_id)
        self.assertEqual(f.as_set(), set(allocations), case_id)
        self.assertEqual(f.unallocated, unallocated, case_id)
        self.assertEqual(f.total() + f.unallocated, ca.budget)

    def test_case_01(self):
        self.assertFill("case_01", {("ad_12", "scope_110", 55), ("ad_13", "scope_29", 110)}, 15)

    def test_case_02(self):
        self.assertFill("case_02", {("ad_05", "scope_54", 77), ("ad_04", "scope_40", 77)}, 17)

    def test_case_16_two_ads_share_a_scope(self):
        self.assertFill("case_16", {("ad_69", "scope_93", 30), ("ad_70", "scope_121", 89),
                                    ("ad_70", "scope_93", 45)}, 36)
        ca, f = _fill("case_16")
        # order: the $30 ad cap first, then West Midlands, then London's remaining room
        self.assertEqual([(a["ad_id"], a["scope_id"], a["binding"]) for a in f.allocations],
                         [("ad_69", "scope_93", "ad_cap"), ("ad_70", "scope_121", "scope_room"),
                          ("ad_70", "scope_93", "scope_room")])

    def test_case_26_budget_binds_last(self):
        self.assertFill("case_26", {("ad_120", "scope_70", 25), ("ad_120", "scope_113", 87),
                                    ("ad_117", "scope_70", 50)}, 0)
        _, f = _fill("case_26")
        self.assertEqual(f.allocations[-1]["binding"], "budget_left")


class QualifyTest(unittest.TestCase):
    def test_reason_codes(self):
        req = request()
        cases = {
            "ineligible_scope": decision(pair("ad_1", "s1", eligible=False), req),
            "not_campaign_ad": decision(pair("ad_2", "s1"), req, source="peer"),
            "primary_not_confirmed": decision(pair("ad_3", "s1", p_status="pending"), req),
            "secondary_fails_limit": decision(pair("ad_4", "s1", s_value=12, meets=False), req),
            "secondary_unknown": decision(pair("ad_5", "s1", s_status="pending"), req),
            "limit_blocked": decision(pair("ad_6", "s1"), req, lim=limit("ad_6", "s1", 0)),
            "creative_no": decision(pair("ad_7", "s1"), req, verdicts=[verdict("ad_7", NO)]),
            "creative_unclear": decision(pair("ad_8", "s1"), req,
                                         verdicts=[verdict("ad_8", UNCLEAR)]),
        }
        for code, d in cases.items():
            self.assertEqual(d.reasons, [code], code)
            self.assertFalse(d.qualifies)
        ok = decision(pair("ad_9", "s1"), req, verdicts=[verdict("ad_9", YES)])
        self.assertTrue(ok.qualifies)

    def test_capacity_zero_blocks(self):
        d = decision(pair("ad_1", "s1"), request(), lim=limit("ad_1", "s1", 50, capacity=0))
        self.assertEqual(d.reasons, ["limit_blocked"])

    def test_net_not_positive(self):
        req = request("net_value")
        neg = decision(pair("ad_1", "s1", objective="net_value", value=-3.0), req)
        zero = decision(pair("ad_2", "s1", objective="net_value", value=0.0), req)
        pos = decision(pair("ad_3", "s1", objective="net_value", value=0.01), req)
        self.assertEqual(neg.reasons, ["net_not_positive"])
        self.assertEqual(zero.reasons, ["net_not_positive"])
        self.assertTrue(pos.qualifies)


class RankTest(unittest.TestCase):
    def test_objectives(self):
        req = request()
        ds = [decision(pair("ad_1", "s1", spend=100, outcomes=10), req),   # $10
              decision(pair("ad_2", "s1", spend=90, outcomes=10), req)]    # $9
        self.assertEqual([d.ad_id for d in rank(ds, "cost_per_outcome")], ["ad_2", "ad_1"])
        req = request("net_value")
        ds = [decision(pair("ad_1", "s1", spend=100, value=50, objective="net_value"), req),
              decision(pair("ad_2", "s1", spend=40, value=30, objective="net_value"), req)]
        self.assertEqual([d.ad_id for d in rank(ds, "net_value")], ["ad_2", "ad_1"])  # 0.75 > 0.5
        req = request("max_confirmed_outcomes")
        ds = [decision(pair("ad_1", "s1", spend=100, outcomes=20,
                            objective="max_confirmed_outcomes"), req),
              decision(pair("ad_2", "s1", spend=50, outcomes=12,
                            objective="max_confirmed_outcomes"), req)]
        self.assertEqual([d.ad_id for d in rank(ds, "max_confirmed_outcomes")], ["ad_2", "ad_1"])

    def test_tie_order(self):
        req = request()
        # same CPO ($10) for all four
        a = decision(pair("ad_9", "s1", spend=100, outcomes=10), req,
                     verdicts=[verdict("ad_9", YES)])                       # verdict wins
        b = decision(pair("ad_3", "s1", spend=200, outcomes=20), req)       # more outcomes
        c = decision(pair("ad_2", "s1", spend=100, outcomes=10), req)       # lower ad number
        d = decision(pair("ad_5", "s1", spend=100, outcomes=10), req)
        order = rank([d, c, b, a], "cost_per_outcome")
        self.assertEqual([x.ad_id for x in order], ["ad_9", "ad_3", "ad_2", "ad_5"])
        self.assertEqual([x.tie_broken_by for x in order],
                         [None, "verdict", "qualifying_count", "ad_number"])

    def test_exact_ratios_not_rounded_values(self):
        req = request()
        # $1000 / 300 = $3.333...; $33.30 / 10 = $3.33. Both round to $3.33, so a
        # rounded comparison would call it a tie and put ad_1 first on its count.
        a = decision(pair("ad_1", "s1", spend=1000, outcomes=300), req)
        b = decision(pair("ad_2", "s1", spend=33.3, outcomes=10), req)
        self.assertEqual((a.metrics.primary.value, b.metrics.primary.value), (3.33, 3.33))
        order = rank([a, b], "cost_per_outcome")
        self.assertEqual([x.ad_id for x in order], ["ad_2", "ad_1"])
        self.assertEqual([x.tie_broken_by for x in order], [None, None])
        self.assertEqual(order[0].rank_value, -3.33)            # display value unchanged
        from fractions import Fraction
        self.assertEqual(order[0].rank_exact, -Fraction(333, 100))
        self.assertEqual(order[1].rank_exact, -Fraction(10, 3))
        # max outcomes: 100 x 1 / 3 vs 100 x 2 / 6 are an exact tie
        req = request("max_confirmed_outcomes")
        c = decision(pair("ad_3", "s1", spend=3, outcomes=1, objective="max_confirmed_outcomes"),
                     req)
        d = decision(pair("ad_4", "s1", spend=6, outcomes=2, objective="max_confirmed_outcomes"),
                     req)
        order = rank([c, d], "max_confirmed_outcomes")
        self.assertEqual([x.ad_id for x in order], ["ad_4", "ad_3"])
        self.assertEqual(order[1].tie_broken_by, "qualifying_count")

    def test_non_qualifying_not_ranked(self):
        req = request()
        bad = decision(pair("ad_1", "s1", s_value=50, meets=False), req)
        self.assertEqual(rank([bad], "cost_per_outcome"), [])
        self.assertIsNone(bad.rank)


class FillTest(unittest.TestCase):
    def setUp(self):
        req = request(budget=200)
        self.ca = case(req, [
            decision(pair("ad_1", "s1", spend=90, outcomes=10), req, scope_cap=120,
                     lim=limit("ad_1", "s1", 30.7)),                         # $9, ad cap
            decision(pair("ad_2", "s1", spend=100, outcomes=10), req, scope_cap=120),  # $10
            decision(pair("ad_3", "s2", spend=110, outcomes=10), req, scope_cap=None),  # $11
            decision(pair("ad_4", "s2", s_value=20, meets=False), req, scope_cap=None),
        ])

    def test_reference(self):
        f = self.ca.reference_fill()
        self.assertEqual([(a["ad_id"], a["amount"], a["binding"]) for a in f.allocations],
                         [("ad_1", 30, "ad_cap"), ("ad_2", 90, "scope_room"),
                          ("ad_3", 80, "budget_left")])
        self.assertEqual(f.unallocated, 0)

    def test_exclusions_and_holds(self):
        f = self.ca.fill(exclusions=[("ad_1", "s1")], holds={"budget": 50, "s1": 20})
        self.assertEqual(f.as_set(), {("ad_2", "s1", 100), ("ad_3", "s2", 50)})
        self.assertEqual(f.unallocated, 50)

    def test_custom_order_skips_non_qualifying(self):
        f = self.ca.fill(order=[("ad_4", "s2"), ("ad_3", "s2"), ("ad_9", "s9")])
        self.assertEqual(f.as_set(), {("ad_3", "s2", 200)})
        self.assertTrue(f.steps[0]["skipped"].startswith("does not qualify"))
        self.assertEqual(f.steps[2]["skipped"], "unknown pair")

    def test_fixed_block(self):
        f = self.ca.fill(fixed={("ad_3", "s2"): 150})
        self.assertIn(("ad_3", "s2", 0), {(s["ad_id"], s["scope_id"], s.get("amount"))
                                          for s in f.steps})       # only $80 left: no block
        f = self.ca.fill(order=[("ad_3", "s2"), ("ad_1", "s1")], fixed={("ad_3", "s2"): 150})
        self.assertEqual(f.as_set(), {("ad_3", "s2", 150), ("ad_1", "s1", 30)})

    def test_missing_scope_cap_is_unlimited(self):
        f = self.ca.fill(order=[("ad_3", "s2")])
        self.assertEqual(f.as_set(), {("ad_3", "s2", 200)})


class CreativeBaselineTest(unittest.TestCase):
    P = BaselineCreativeProvider(["Learn More", "Book Now", "Install Now", "Request a demo"])

    def v(self, sentences, cta="Learn More", copy="Plan your route today.", media=""):
        ad = {"ad_id": "ad_1", "cta": cta, "ad_copy": copy, "media_path": media}
        r = Requirement("ad_limits", "ad-limit_1", " ".join(sentences), tuple(sentences))
        return self.P.verdict(ad, r)

    def test_cta(self):
        self.assertEqual(self.v(["Keep the Learn More action."]).present, YES)
        self.assertEqual(self.v(["Keep the Learn More action."], cta="Book Now").present, NO)
        self.assertEqual(self.v(["Use Learn More instead of Book Now."]).present, YES)

    def test_media_kind_and_count(self):
        one = "media/x/a-01.jpg"
        gallery = "media/x/a-01.jpg\nmedia/x/a-02.jpg"
        video = "media/x/a.mp4"
        self.assertEqual(media_info({"media_path": gallery}), {"n": 2, "kind": "gallery"})
        self.assertEqual(self.v(["The paid unit accepts exactly one image."], media=one).present, YES)
        self.assertEqual(self.v(["The paid unit accepts exactly one image."],
                                media=gallery).present, NO)
        self.assertEqual(self.v(["Inventory confirmed a caption-only placement."]).present, YES)
        self.assertEqual(self.v(["Inventory confirmed a caption-only placement."],
                                media=video).present, NO)
        self.assertEqual(self.v(["A stand-alone tile cannot use this booking."],
                                media=gallery).present, YES)

    def test_still_as_adverb_is_not_a_media_rule(self):
        v = self.v(["Rate-card renewal is still pending."], media="media/x/a.mp4")
        self.assertEqual(v.present, UNCLEAR)
        self.assertFalse(v.checks)

    def test_quoted_phrases(self):
        copy = "Same phones, new plan."
        self.assertEqual(self.v(["Keep “Same phones” in the copy."], copy=copy).present, YES)
        self.assertEqual(self.v(["Keep “Other words” in the copy."], copy=copy).present, NO)
        # visible quoted text not in the copy: left to the visual check, not a failure
        v = self.v(["The “Samsung presents” introduction must be visible."], copy=copy)
        self.assertEqual(v.present, UNCLEAR)
        self.assertEqual(v.pending[0]["kind"], "visual")

    def test_visual_clause_stays_unclear_after_a_passing_check(self):
        v = self.v(["Keep the Learn More action.", "Artwork must show a breakdown."])
        self.assertEqual(v.present, UNCLEAR)
        self.assertIn("visual check pending", v.reason)
        self.assertEqual([p["clause"] for p in v.pending], ["Artwork must show a breakdown."])

    def test_copy_demand_beyond_cta_stays_unclear(self):
        v = self.v(["The page uses Learn More and needs the caption to ask a question."])
        self.assertEqual(v.present, UNCLEAR)
        self.assertEqual(v.pending[0]["kind"], "text")

    def test_permission_is_not_a_requirement(self):
        self.assertEqual(self.v(["The picture may carry the generic title.",
                                 "Keep the Learn More action."]).present, YES)

    def test_file_names_are_never_evidence(self):
        named = "media/x/football-season-first-app-session-explainer.jpg"
        r = Requirement("question", "q", "Use football-season first-app-session explainer.",
                        ("Use football-season first-app-session explainer.",))
        v = self.P.verdict({"ad_id": "ad_1", "cta": "", "ad_copy": "", "media_path": named}, r)
        self.assertEqual(v.present, UNCLEAR)


class BCasePolicyTest(unittest.TestCase):
    """R32: the catalog-eliminated twin is never funded; the survivor waits for
    a visual check (unclear) and its budget stays unallocated."""

    def test_eliminated_twin_and_unverified_survivor(self):
        for case_id, eliminated, survivor in (("case_188", "ad_33", "ad_34"),
                                              ("case_75", "ad_55", "ad_54"),
                                              ("case_625", "ad_75", "ad_76")):
            ca, f = _fill(case_id)
            v = {d.ad_id: d for d in ca.eligible()}
            self.assertEqual(v[eliminated].verdict, NO, case_id)
            self.assertEqual(v[survivor].verdict, UNCLEAR, case_id)
            self.assertIn("visual check pending", " ".join(x.reason for x in v[survivor].verdicts))
            funded = {a["ad_id"] for a in f.allocations}
            self.assertFalse(funded & {eliminated, survivor}, case_id)


class SweepTest(unittest.TestCase):
    def test_scored_sweep(self):
        ds = shared_dataset()
        prov = BaselineCreativeProvider.from_dataset(ds)
        verdicts, reasons, funded, nothing = Counter(), Counter(), 0, 0
        for req in ds.requests:
            ca = allocate_case(ds, req, prov)
            f = ca.reference_fill()
            self.assertEqual(f.total() + f.unallocated, ca.budget, req.case_id)
            funded += bool(f.allocations)
            nothing += not f.allocations
            for d in ca.eligible():
                verdicts[d.verdict] += 1
                reasons.update(d.reasons)
            for a in f.allocations:
                d = ca.decision(a["ad_id"], a["scope_id"])
                self.assertTrue(d.qualifies)
                self.assertLessEqual(a["amount"], d.ad_cap if d.ad_cap is not None else 1e18)
        self.assertEqual(dict(verdicts), SWEEP_VERDICTS)
        self.assertEqual(dict(reasons), SWEEP_REASONS)
        self.assertEqual((funded, nothing), (SWEEP_CASES_FUNDED, SWEEP_CASES_NOTHING_FUNDED))


if __name__ == "__main__":
    unittest.main()
