"""Verifier (architecture §2.6.3): hard rules, corrections, reference fill and
deviations, on synthetic plans; plus the --llm off reference plan on real
cases (no corrections)."""
import unittest

from agent.allocator import allocate_case
from agent.creative_baseline import BaselineCreativeProvider
from agent.loader import shared_dataset
from agent.verifier import reference_plan, verify

from tests.synthetic import UNCLEAR, YES, case, decision, limit, pair, request, verdict


def alloc(ad, scope, amount, *refs):
    return {"ad_variant_id": ad, "scope": {"scope_id": scope}, "allocation_usd": amount,
            "rule_refs": list(refs)}


def kinds(vp):
    return [(c["kind"], c["part"], c["rule"]) for c in vp.corrections]


class VerifierTest(unittest.TestCase):
    def setUp(self):
        self.req = request(budget=150)
        r = self.req
        self.decisions = [
            # $8 per outcome, 12 outcomes, ad cap $60
            decision(pair("ad_1", "s1", spend=96, outcomes=12), r, scope_cap=100,
                     lim=limit("ad_1", "s1", 60)),
            # $10 per outcome, 4 outcomes
            decision(pair("ad_2", "s2", spend=40, outcomes=4), r, scope_cap=70),
            # $11 per outcome, 20 outcomes
            decision(pair("ad_3", "s3", spend=220, outcomes=20), r, scope_cap=90),
            # ineligible scope (cheapest)
            decision(pair("ad_4", "s9", spend=20, outcomes=10, eligible=False), r),
            # creative requirement without a "yes" verdict
            decision(pair("ad_5", "s1", spend=50, outcomes=10), r, scope_cap=100,
                     verdicts=[verdict("ad_5", UNCLEAR)]),
        ]
        self.rules = [{"id": "rule_min", "kind": "min_outcomes", "args": {"min_outcomes": 10}},
                      {"id": "rule_hold", "kind": "hold_for_test", "args": {"amount_usd": 50}},
                      {"id": "rule_other", "kind": "other", "args": {}}]
        self.ctx = case(self.req, self.decisions, self.rules)
        # reference: ad_1 $60 (ad cap), ad_2 $70 (scope cap), ad_3 $20 (budget)
        self.ref = {("ad_1", "s1", 60), ("ad_2", "s2", 70), ("ad_3", "s3", 20)}

    def test_reference_plan_passes_unchanged(self):
        self.assertEqual(self.ctx.reference_fill().as_set(), self.ref)
        vp = verify(reference_plan(self.ctx), self.ctx)
        self.assertEqual(vp.as_set(), self.ref)
        self.assertEqual(vp.corrections, [])
        self.assertEqual(vp.unallocated, 0)
        self.assertTrue(vp.matches_reference)

    def test_ineligible_pair_rejected(self):
        plan = {"allocations": [alloc("ad_4", "s9", 50), alloc("ad_1", "s1", 60),
                                alloc("ad_2", "s2", 70), alloc("ad_3", "s3", 20)]}
        vp = verify(plan, self.ctx)
        self.assertIn(("rejected", "allocation ad_4/s9", "ineligible_scope"), kinds(vp))
        self.assertEqual(vp.as_set(), self.ref)

    def test_over_cap_amount_clamped(self):
        plan = {"allocations": [alloc("ad_1", "s1", 95.6), alloc("ad_2", "s2", 70),
                                alloc("ad_3", "s3", 20)]}
        vp = verify(plan, self.ctx)
        self.assertEqual(kinds(vp), [("corrected", "allocation ad_1/s1", "floor_whole_dollars"),
                                     ("corrected", "allocation ad_1/s1", "clamp_ad_cap")])
        self.assertEqual(vp.as_set(), self.ref)

    def test_budget_overrun_clamped_and_unallocated_recomputed(self):
        plan = {"allocations": [alloc("ad_1", "s1", 60), alloc("ad_2", "s2", 70),
                                alloc("ad_3", "s3", 90)],
                "unallocated_budget_usd": 999}
        vp = verify(plan, self.ctx)
        self.assertIn(("corrected", "allocation ad_3/s3", "clamp_budget_left"), kinds(vp))
        self.assertEqual(vp.unallocated, 0)

    def test_net_not_positive_rejected(self):
        req = request("net_value", budget=100)
        ctx = case(req, [
            decision(pair("ad_1", "s1", spend=50, value=-5.0, objective="net_value"), req,
                     scope_cap=100),
            decision(pair("ad_2", "s2", spend=50, value=20.0, objective="net_value"), req,
                     scope_cap=40)])
        vp = verify({"allocations": [alloc("ad_1", "s1", 60), alloc("ad_2", "s2", 40)]}, ctx)
        self.assertIn(("rejected", "allocation ad_1/s1", "net_not_positive"), kinds(vp))
        self.assertEqual(vp.as_set(), {("ad_2", "s2", 40)})
        self.assertEqual(vp.unallocated, 60)

    def test_missing_creative_verdict_rejected(self):
        plan = {"allocations": [alloc("ad_5", "s1", 50)] +
                [alloc(a, s, x) for a, s, x in sorted(self.ref)]}
        vp = verify(plan, self.ctx)
        self.assertIn(("rejected", "allocation ad_5/s1", "creative_unclear"), kinds(vp))
        self.assertNotIn("ad_5", {a["ad_id"] for a in vp.allocations})
        # with a "yes" verdict the same pair qualifies
        ok = decision(pair("ad_5", "s1", spend=50, outcomes=10), self.req, scope_cap=100,
                      verdicts=[verdict("ad_5", YES)])
        self.assertTrue(ok.qualifies)

    def test_unknown_and_duplicate_rejected(self):
        plan = {"allocations": [alloc("ad_1", "s1", 60), alloc("ad_1", "s1", 10),
                                alloc("ad_77", "s1", 10), alloc("ad_2", "s2", 70),
                                alloc("ad_3", "s3", 20)]}
        k = kinds(verify(plan, self.ctx))
        self.assertIn(("rejected", "allocation ad_1/s1", "duplicate_pair"), k)
        self.assertIn(("rejected", "allocation ad_77/s1", "unknown_id"), k)

    def test_unjustified_deviation_overridden(self):
        # skips ad_2 and moves its money to ad_3 with no rule
        plan = {"allocations": [alloc("ad_1", "s1", 60), alloc("ad_3", "s3", 90)]}
        vp = verify(plan, self.ctx)
        self.assertEqual(vp.as_set(), self.ref)
        over = [c for c in vp.corrections if c["kind"] == "overridden"]
        self.assertEqual({c["part"] for c in over}, {"allocation ad_2/s2", "allocation ad_3/s3"})
        self.assertTrue(all("without a checkable rule_ref" in c["rule"] for c in over))

    def test_uncheckable_rule_does_not_justify(self):
        plan = {"allocations": [alloc("ad_1", "s1", 60, "rule_other"), alloc("ad_3", "s3", 90)]}
        vp = verify(plan, self.ctx)
        self.assertEqual(vp.as_set(), self.ref)
        self.assertEqual(vp.rules_refused[0]["why"], "rule kind the verifier cannot check")

    def test_justified_min_outcomes_deviation_accepted(self):
        # ad_2 has 4 outcomes (< 10): excluding it is checkable; the money flows to ad_3
        plan = {"allocations": [alloc("ad_1", "s1", 60), alloc("ad_3", "s3", 90)],
                "rule_refs": ["rule_min"]}
        vp = verify(plan, self.ctx)
        self.assertEqual(vp.as_set(), {("ad_1", "s1", 60), ("ad_3", "s3", 90)})
        acc = [c for c in vp.corrections if c["kind"] == "accepted_deviation"]
        self.assertEqual({c["part"] for c in acc},
                         {"allocation ad_2/s2", "allocation ad_3/s3"})
        self.assertEqual(vp.rules_applied[0]["excluded"], [["ad_2", "s2"]])
        self.assertEqual(vp.unallocated, 0)
        self.assertFalse(vp.matches_reference)

    def test_rule_cited_but_plan_still_wrong_uses_justified_fill(self):
        # cites the rule, but under-allocates ad_3
        plan = {"allocations": [alloc("ad_1", "s1", 60), alloc("ad_3", "s3", 40)],
                "rule_refs": ["rule_min"]}
        vp = verify(plan, self.ctx)
        self.assertEqual(vp.as_set(), {("ad_1", "s1", 60), ("ad_3", "s3", 90)})
        self.assertIn(("overridden", "allocation ad_3/s3", "justified fill (rule_min)"), kinds(vp))

    def test_hold_for_test(self):
        plan = {"allocations": [alloc("ad_1", "s1", 60), alloc("ad_2", "s2", 40)],
                "rule_refs": ["rule_hold"]}
        vp = verify(plan, self.ctx)
        self.assertEqual(vp.as_set(), {("ad_1", "s1", 60), ("ad_2", "s2", 40)})
        self.assertEqual(vp.unallocated, 50)

    def test_unvalidated_rule_refused(self):
        vp = verify({"allocations": [], "rule_refs": ["made_up"]}, self.ctx)
        self.assertEqual(vp.rules_refused[0]["rule"], "made_up")
        self.assertEqual(vp.as_set(), self.ref)


class ReferencePlanOnDataTest(unittest.TestCase):
    def test_no_corrections_on_any_request(self):
        ds = shared_dataset()
        prov = BaselineCreativeProvider.from_dataset(ds)
        for req in ds.sample_requests + ds.requests:
            ctx = allocate_case(ds, req, prov)
            vp = verify(reference_plan(ctx), ctx)
            self.assertEqual(vp.corrections, [], req.case_id)
            self.assertTrue(vp.matches_reference, req.case_id)


if __name__ == "__main__":
    unittest.main()
