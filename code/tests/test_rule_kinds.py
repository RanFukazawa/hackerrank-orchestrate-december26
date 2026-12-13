"""Checkable rule kinds (§2.6.1 / §2.6.3): the question schema v3
(leave_open_if as a structured condition with require / exclude_pair /
hold_all and a subject and target, test_price with spans and no hold,
block_quote as a flag), their validators, and the verifier's checks on
synthetic cases, one per sentence shape in code/docs/conditional_rules.md."""
import unittest

from agent.interpret import layer
from agent.interpret.schemas import READING_SCHEMAS, validate
from agent.llm.prompting import load_prompt
from agent.verifier import (CHECKABLE_KINDS, CONDITION_OPS, FACT_FIELDS, LEAVE_OPEN_EFFECTS,
                            rules_plan, verify)

from tests.synthetic import case, decision, limit, pair, request

Q = ("Commit the last $150 today. Fund the follow-up only if the current cohort has a "
     "confirmed count of zero. A useful comparison requires at least $24 of media per arm "
     "plus a one-time $6 setup fee across two arms. Book whole blocks only. Fund ad_7 only "
     "if ad_4 has no pending count. Keep the money unspent unless some option has positive "
     "net value. Fund no more than two options. Suggest a new hook for ad_7 only if its "
     "confirmed count is below 5.")


def reading(*rules):
    return {"type": "commit_today", "facets": [], "sub_questions": [],
            "extra_rules": list(rules), "ids_mentioned": []}


def leave_open(**over):
    # "Fund ... only if ... count of zero": require, qualifying_outcomes == 0 (never negated)
    args = {"field": "qualifying_outcomes", "op": "==", "value": "0", "effect": "require",
            "span": "the current cohort has a confirmed count of zero"}
    args.update(over)
    return {"kind": "leave_open_if", "span": "Fund the follow-up only if the current cohort "
            "has a confirmed count of zero", "args": args}


def test_price(**over):
    args = {"per_arm_usd": 24, "arms": 2, "fees_usd": 6,
            "per_arm_usd_span": "at least $24 of media per arm",
            "arms_span": "across two arms", "fees_usd_span": "a one-time $6 setup fee"}
    args.update(over)
    return {"kind": "test_price", "span": "A useful comparison requires at least $24 of media "
            "per arm", "args": args}


class SchemaV4Test(unittest.TestCase):
    def test_version_and_vocabulary(self):
        self.assertEqual(load_prompt("interpret_question")[0], "interpret_question/4")
        self.assertEqual(layer.VERIFIER_RULE_KINDS, CHECKABLE_KINDS)
        self.assertEqual(set(CHECKABLE_KINDS), {"min_outcomes", "hold_for_test", "block_quote",
                                                "leave_open_if", "test_price", "max_options",
                                                "recommend_if"})
        self.assertIn("max_options", text := load_prompt("interpret_question")[1])
        self.assertIn("recommend_if", text)
        self.assertIn("target_ad_id", args := READING_SCHEMAS["question"]["properties"][
            "extra_rules"]["items"]["properties"]["args"]["properties"])
        self.assertIn("n", args)
        args = READING_SCHEMAS["question"]["properties"]["extra_rules"]["items"]["properties"][
            "args"]["properties"]
        self.assertEqual(args["field"]["enum"], list(FACT_FIELDS))
        self.assertEqual(args["op"]["enum"], list(CONDITION_OPS))
        self.assertEqual(args["effect"]["enum"], list(LEAVE_OPEN_EFFECTS))
        self.assertNotIn("block_usd", args)        # the block price comes from the limit row
        text = load_prompt("interpret_question")[1]
        for f in FACT_FIELDS + LEAVE_OPEN_EFFECTS:
            self.assertIn(f, text)

    def test_leave_open_if_validation(self):
        self.assertEqual(validate("question", reading(leave_open()), Q), [])
        bad = {"value not in span": leave_open(value="3"),
               "not one of": leave_open(field="ctr"),
               "op": leave_open(op="~"),
               "effect": leave_open(effect="ignore"),
               "not verbatim": leave_open(span="a count of nothing"),
               "missing": leave_open(value=None)}
        for want, rule in bad.items():
            errs = validate("question", reading(rule), Q)
            self.assertTrue(errs, want)
        st = leave_open(field="primary.status", value="pending", span="the current cohort")
        self.assertTrue(any("does not appear" in e for e in validate("question", reading(st), Q)))
        st2 = leave_open(field="primary.status", op="<", value="confirmed",
                         span="a confirmed count of zero")
        self.assertTrue(any("takes == or !=" in e for e in validate("question", reading(st2), Q)))
        ok = leave_open(field="primary.status", value="confirmed", span="a confirmed count")
        self.assertEqual(validate("question", reading(ok), Q), [])

    def test_subject_target_and_sign_validation(self):
        span = "Fund ad_7 only if ad_4 has no pending count"
        r = {"kind": "leave_open_if", "span": span, "args": {
            "field": "primary.status", "op": "!=", "value": "pending", "effect": "require",
            "span": "ad_4 has no pending count", "subject_ad_id": "ad_4", "target": "ad_7"}}
        self.assertEqual(validate("question", reading(r), Q), [])
        for bad in ({"subject_ad_id": "ad_9"}, {"target": "ad_9"},
                    {"effect": "hold_all", "target": "ad_7"}):
            rr = {**r, "args": {**r["args"], **bad}}
            self.assertTrue(validate("question", reading(rr), Q), bad)
        all_ok = {**r, "args": {**r["args"], "target": "all"}}
        self.assertEqual(validate("question", reading(all_ok), Q), [])
        # "positive net value" reads as > 0
        pos = {"kind": "leave_open_if", "span": "unless some option has positive net value",
               "args": {"field": "primary.value", "op": ">", "value": "0", "effect": "require",
                        "span": "some option has positive net value"}}
        self.assertEqual(validate("question", reading(pos), Q), [])
        self.assertTrue(validate("question", reading(
            {**pos, "args": {**pos["args"], "value": "5"}}), Q))

    def test_max_options_and_recommend_if_validation(self):
        mo = {"kind": "max_options", "span": "Fund no more than two options", "args": {"n": 2}}
        self.assertEqual(validate("question", reading(mo), Q), [])
        for bad in ({"n": 3}, {"n": None}, {"n": 0}):
            self.assertTrue(validate("question", reading({**mo, "args": bad}), Q), bad)
        ri = {"kind": "recommend_if", "span": "Suggest a new hook for ad_7 only if its "
              "confirmed count is below 5", "args": {
                  "field": "qualifying_outcomes", "op": "<", "value": "5",
                  "span": "its confirmed count is below 5", "target_ad_id": "ad_7"}}
        self.assertEqual(validate("question", reading(ri), Q), [])
        for bad in ({"target_ad_id": None}, {"target_ad_id": "ad_9"}, {"value": "4"},
                    {"subject_ad_id": "ad_4"}, {"field": "ctr"}):
            rr = {**ri, "args": {**ri["args"], **bad}}
            self.assertTrue(validate("question", reading(rr), Q), bad)

    def test_test_price_validation(self):
        self.assertEqual(validate("question", reading(test_price()), Q), [])
        # numbers must parse from their own spans
        self.assertTrue(validate("question", reading(test_price(fees_usd=7)), Q))
        self.assertTrue(validate("question", reading(test_price(arms=3)), Q))
        self.assertTrue(validate("question", reading(test_price(per_arm_usd=None)), Q))
        # no arms / fees stated: null is fine
        r = test_price(arms=None, arms_span=None, fees_usd=None, fees_usd_span=None)
        self.assertEqual(validate("question", reading(r), Q), [])

    def test_block_quote_is_a_flag(self):
        r = {"kind": "block_quote", "span": "Book whole blocks only", "args": {}}
        self.assertEqual(validate("question", reading(r), Q), [])

    def test_extra_rules_for_passes_new_kinds(self):
        tab = layer.InterpretationTable("m")
        t = layer.Text("question", Q)
        rules = [leave_open(), test_price(),
                 {"kind": "block_quote", "span": "Book whole blocks only", "args": {}},
                 {"kind": "other", "span": "Commit the last $150 today", "args": {}}]
        tab.entries["question"] = {t.hash: {"item_id": t.item_id, "used": "llm",
                                            "llm": reading(*rules), "regex": {}}}
        self.assertEqual([r["kind"] for r in tab.extra_rules_for(Q)],
                         ["leave_open_if", "test_price", "block_quote"])


class VerifierKindsTest(unittest.TestCase):
    """Three campaign pairs at $8, $10 and $11 per outcome (ad_2 has 0 outcomes
    on a second, unproven pair)."""

    def setUp(self):
        self.req = request(budget=150)
        r = self.req
        self.d = [
            decision(pair("ad_1", "s1", spend=96, outcomes=12), r, scope_cap=100,
                     lim=limit("ad_1", "s1", 60, reason="Signed clearance. Test slot terms: "
                                                        "$24 per arm, and setup is $6 once.")),
            decision(pair("ad_2", "s2", spend=40, outcomes=4), r, scope_cap=70,
                     lim=limit("ad_2", "s2", 100, reason="Signed indivisible booking for the "
                                                         "next flight: $50 total.")),
            decision(pair("ad_3", "s3", spend=220, outcomes=20), r, scope_cap=90),
        ]
        # reference: ad_1 $60 (ad cap), ad_2 $70 (scope cap), ad_3 $20 (budget)
        self.ref = {("ad_1", "s1", 60), ("ad_2", "s2", 70), ("ad_3", "s3", 20)}

    def run_rules(self, *rules):
        ctx = case(self.req, self.d, [{"id": f"r{i}", **x} for i, x in enumerate(rules)])
        self.assertEqual(ctx.reference_fill().as_set(), self.ref)
        return verify(rules_plan(ctx), ctx)

    # -- leave_open_if, one test per shape (code/docs/conditional_rules.md)
    def lo(self, **args):
        return {"kind": "leave_open_if", "args": args}

    def test_require_each_pair(self):
        # "fund only if X": only the pairs that meet X may be funded
        vp = self.run_rules(self.lo(field="qualifying_outcomes", op=">=", value="10",
                                    effect="require"))
        a = vp.rules_applied[0]
        self.assertEqual(a["excluded"], [["ad_2", "s2"]])
        self.assertEqual(sorted(a["met"]), [["ad_1", "s1"], ["ad_3", "s3"]])
        self.assertEqual(vp.as_set(), {("ad_1", "s1", 60), ("ad_3", "s3", 90)})
        self.assertTrue(any(c["kind"] == "accepted_deviation" for c in vp.corrections))

    def test_require_count_zero_is_not_negated(self):
        # the fixture's "only if ... count of zero": nobody here has zero -> nothing funded
        vp = self.run_rules(self.lo(field="qualifying_outcomes", op="==", value="0",
                                    effect="require"))
        self.assertEqual((vp.allocations, vp.unallocated), ([], 150))
        self.assertEqual(vp.rules_applied[0]["met"], [])

    def test_leave_open_if_none_positive(self):
        # "leave the budget unallocated if neither offers positive net value"
        # = require primary.value > 0 on each pair (net-value objective)
        req = request(objective="net_value", budget=100)
        d = [decision(pair("ad_1", "s1", objective="net_value", value=-5.0), req, scope_cap=80),
             decision(pair("ad_2", "s2", objective="net_value", value=30.0), req, scope_cap=80)]
        rule = {"id": "r0", **self.lo(field="primary.value", op=">", value="0", effect="require")}
        vp = verify(rules_plan(case(req, d, [rule])), case(req, d, [rule]))
        self.assertEqual(vp.as_set(), {("ad_2", "s2", 80)})
        d[1] = decision(pair("ad_2", "s2", objective="net_value", value=0.0), req, scope_cap=80)
        vp = verify(rules_plan(case(req, d, [rule])), case(req, d, [rule]))
        self.assertEqual((vp.allocations, vp.unallocated), ([], 100))

    def test_exclude_pair_unless(self):
        vp = self.run_rules(self.lo(field="qualifying_outcomes", op="<", value="10",
                                    effect="exclude_pair"))
        self.assertEqual(vp.rules_applied[0]["met"], [["ad_2", "s2"]])
        self.assertEqual(vp.as_set(), {("ad_1", "s1", 60), ("ad_3", "s3", 90)})

    def test_hold_all(self):
        # holds on every eligible pair ($8, $10, $11 per outcome all >= 8) -> budget held
        vp = self.run_rules(self.lo(field="primary.value", op=">=", value="8",
                                    effect="hold_all"))
        a = vp.rules_applied[0]
        self.assertTrue(a["held_all"])
        self.assertEqual(a["checked_on"], "every eligible pair")
        self.assertEqual((vp.allocations, vp.unallocated), ([], 150))
        # holds on one pair only (ad_3 at $11): not "every", so nothing is held
        vp = self.run_rules(self.lo(field="primary.value", op=">=", value="11",
                                    effect="hold_all"))
        self.assertFalse(vp.rules_applied[0]["held_all"])
        self.assertEqual(vp.rules_applied[0]["met"], [["ad_3", "s3"]])
        self.assertEqual(vp.as_set(), self.ref)
        vp = self.run_rules(self.lo(field="spend_usd", op=">", value="1000", effect="hold_all"))
        self.assertEqual(vp.as_set(), self.ref)
        self.assertEqual(vp.rules_applied[0]["met"], [])

    def test_hold_all_neither_positive(self):
        # "leave the budget unallocated if neither offers positive net value",
        # as the model encodes it: hold_all, primary.value <= 0, target all
        req = request(objective="net_value", budget=100)
        rule = {"id": "r0", **self.lo(field="primary.value", op="<=", value="0",
                                      effect="hold_all", target="all")}

        def run(d):
            ctx = case(req, d, [rule])
            return verify(rules_plan(ctx), ctx)
        neg = decision(pair("ad_1", "s1", objective="net_value", value=-5.0), req, scope_cap=80)
        pos = decision(pair("ad_2", "s2", objective="net_value", value=30.0), req, scope_cap=80)
        # one positive, one negative: the negative one meets "<= 0", but not every
        # eligible pair does -> no hold; the positive option is funded
        vp = run([neg, pos])
        a = vp.rules_applied[0]
        self.assertEqual((a["held_all"], a["met"]), (False, [["ad_1", "s1"]]))
        self.assertEqual(vp.as_set(), {("ad_2", "s2", 80)})
        # neither positive (both non-qualifying): every eligible pair meets it -> held
        zero = decision(pair("ad_2", "s2", objective="net_value", value=0.0), req, scope_cap=80)
        vp = run([neg, zero])
        a = vp.rules_applied[0]
        self.assertEqual((a["held_all"], sorted(a["met"])),
                         (True, [["ad_1", "s1"], ["ad_2", "s2"]]))
        self.assertEqual((vp.allocations, vp.unallocated), ([], 100))
        # an ineligible scope and a peer ad are not options: ignored
        inel = decision(pair("ad_3", "s9", objective="net_value", value=99.0, eligible=False),
                        req)
        peer = decision(pair("ad_8", "s1", objective="net_value", value=99.0), req,
                        campaign="other_campaign")
        vp = run([neg, zero, inel, peer])
        self.assertTrue(vp.rules_applied[0]["held_all"])
        # an unknown fact (pending) on an eligible pair: not known to hold -> no hold
        pend = decision(pair("ad_4", "s4", objective="net_value", p_status="pending"), req)
        vp = run([neg, zero, pend])
        a = vp.rules_applied[0]
        self.assertEqual((a["held_all"], a["unknown"]), (False, [["ad_4", "s4"]]))

    def test_subject_and_target_differ(self):
        # "fund ad_3 only if ad_2's count is zero": checked on ad_2, applied to ad_3
        vp = self.run_rules(self.lo(field="qualifying_outcomes", op="==", value="0",
                                    effect="require", subject_ad_id="ad_2", target="ad_3"))
        a = vp.rules_applied[0]
        self.assertEqual((a["condition_holds"], a["excluded"]), (False, [["ad_3", "s3"]]))
        self.assertEqual(vp.as_set(), {("ad_1", "s1", 60), ("ad_2", "s2", 70)})
        # condition holds (ad_2 has 4) -> ad_3 keeps its money
        vp = self.run_rules(self.lo(field="qualifying_outcomes", op="==", value="4",
                                    effect="require", subject_ad_id="ad_2", target="ad_3"))
        self.assertEqual(vp.as_set(), self.ref)
        # "unless ad_1 has >= 12": exclude every pair
        vp = self.run_rules(self.lo(field="qualifying_outcomes", op=">=", value="12",
                                    effect="exclude_pair", subject_ad_id="ad_1", target="all"))
        self.assertEqual((vp.allocations, vp.unallocated), ([], 150))

    def test_subject_default_target_is_itself(self):
        vp = self.run_rules(self.lo(field="primary.status", op="==", value="confirmed",
                                    effect="exclude_pair", subject_ad_id="ad_3"))
        self.assertEqual(vp.rules_applied[0]["excluded"], [["ad_3", "s3"]])
        self.assertNotIn("ad_3", {a["ad_id"] for a in vp.allocations})

    def test_subject_that_does_not_qualify(self):
        # the subject's facts are read even when it cannot be funded itself
        self.d.append(decision(pair("ad_4", "s4", p_status="pending"), self.req))
        self.d.append(decision(pair("ad_5", "s5", spend=30, outcomes=3, s_value=12,
                                    meets=False), self.req))
        self.assertFalse(self.d[3].qualifies or self.d[4].qualifies)
        # pending count: unknown -> require fails closed for the target
        vp = self.run_rules(self.lo(field="qualifying_outcomes", op="==", value="0",
                                    effect="require", subject_ad_id="ad_4", target="ad_1"))
        a = vp.rules_applied[0]
        self.assertEqual((a["condition_holds"], a["unknown"]), (None, [["ad_4", "s4"]]))
        self.assertNotIn("ad_1", {x["ad_id"] for x in vp.allocations})
        # ... and exclude_pair leaves the target in
        vp = self.run_rules(self.lo(field="qualifying_outcomes", op="==", value="0",
                                    effect="exclude_pair", subject_ad_id="ad_4", target="ad_1"))
        self.assertEqual(vp.as_set(), self.ref)
        # status of the pending subject is known
        vp = self.run_rules(self.lo(field="primary.status", op="==", value="pending",
                                    effect="hold_all", subject_ad_id="ad_4"))
        self.assertEqual((vp.allocations, vp.unallocated), ([], 150))
        # a known count on a non-qualifying subject
        vp = self.run_rules(self.lo(field="qualifying_outcomes", op="<", value="5",
                                    effect="exclude_pair", subject_ad_id="ad_5", target="ad_2"))
        self.assertEqual(vp.rules_applied[0]["condition_holds"], True)
        self.assertNotIn("ad_2", {x["ad_id"] for x in vp.allocations})

    def test_subject_pairs_disagree_needs_scope(self):
        self.d.append(decision(pair("ad_3", "s4", spend=30, outcomes=2), self.req, scope_cap=10))
        ctx_rule = self.lo(field="qualifying_outcomes", op=">", value="5", effect="require",
                           subject_ad_id="ad_3", target="ad_1")
        ctx = case(self.req, self.d, [{"id": "r0", **ctx_rule}])
        vp = verify(rules_plan(ctx), ctx)
        self.assertIn("differs across the subject's pairs", vp.rules_refused[0]["why"])
        ctx = case(self.req, self.d, [{"id": "r0", **self.lo(**ctx_rule["args"], scope_id="s3")}])
        vp = verify(rules_plan(ctx), ctx)
        self.assertEqual(vp.rules_applied[0]["condition_holds"], True)

    def test_leave_open_malformed_refused(self):
        for args in ({"field": "ctr", "op": "==", "value": "1", "effect": "exclude_pair"},
                     {"field": "spend_usd", "op": "~", "value": "1", "effect": "exclude_pair"},
                     {"field": "spend_usd", "op": "<", "value": "x", "effect": "exclude_pair"},
                     {"field": "primary.status", "op": "<", "value": "pending",
                      "effect": "hold_all"},
                     {"field": "spend_usd", "op": "<", "value": "1", "effect": "drop"},
                     {"field": "spend_usd", "op": "<", "value": "1", "effect": "require",
                      "subject_ad_id": "ad_9"},
                     {"field": "spend_usd", "op": "<", "value": "1", "effect": "require",
                      "target": "ad_9"},
                     {"field": "spend_usd", "op": "<", "value": "1", "effect": "hold_all",
                      "subject_ad_id": "ad_1", "target": "ad_2"}):
            vp = self.run_rules({"kind": "leave_open_if", "args": args})
            self.assertEqual(vp.as_set(), self.ref, args)
            self.assertEqual(len(vp.rules_refused), 1, args)

    # -- max_options
    def test_max_options_keeps_first_n_in_rank_order(self):
        vp = self.run_rules({"kind": "max_options", "args": {"n": 2}})
        a = vp.rules_applied[0]
        self.assertEqual((a["kept"], a["excluded"]), ([["ad_1", "s1"], ["ad_2", "s2"]],
                                                      [["ad_3", "s3"]]))
        self.assertEqual(vp.as_set(), {("ad_1", "s1", 60), ("ad_2", "s2", 70)})
        self.assertEqual(vp.unallocated, 20)
        vp = self.run_rules({"kind": "max_options", "args": {"n": 1}})
        self.assertEqual(vp.as_set(), {("ad_1", "s1", 60)})
        vp = self.run_rules({"kind": "max_options", "args": {"n": 5}})      # no-op
        self.assertEqual(vp.as_set(), self.ref)

    def test_max_options_after_other_exclusions(self):
        # min_outcomes drops ad_2 first; the cap then keeps ad_1 and ad_3
        vp = self.run_rules({"kind": "min_outcomes", "args": {"min_outcomes": 10}},
                            {"kind": "max_options", "args": {"n": 2}})
        self.assertEqual(vp.rules_applied[1]["kept"], [["ad_1", "s1"], ["ad_3", "s3"]])
        self.assertEqual(vp.as_set(), {("ad_1", "s1", 60), ("ad_3", "s3", 90)})
        # two caps: the smaller wins
        vp = self.run_rules({"kind": "max_options", "args": {"n": 2}},
                            {"kind": "max_options", "args": {"n": 1}})
        self.assertEqual({a["n_used"] for a in vp.rules_applied}, {1})
        self.assertEqual(vp.as_set(), {("ad_1", "s1", 60)})

    def test_max_options_with_block_quote(self):
        # whole blocks plus "one booking only": the first pair in rank order is kept
        vp = self.run_rules({"kind": "block_quote", "args": {}},
                            {"kind": "max_options", "args": {"n": 2}})
        self.assertEqual(vp.as_set(), {("ad_1", "s1", 60), ("ad_2", "s2", 50)})

    def blocks_case(self, objective="max_confirmed_outcomes", budget=160, b_spend=150,
                    b_outcomes=11, b_value=None, a_value=None, b_block=150, extra=()):
        """Two signed blocks: ad_1 ranks first (10 per $100) with a $71 block,
        ad_2 ranks second (11 / 150 = 7.3 per $100) with a $150 block."""
        req = request(objective=objective, budget=budget)
        kw_a = {"value": a_value} if a_value is not None else {}
        kw_b = {"value": b_value} if b_value is not None else {}
        d = [decision(pair("ad_1", "s1", spend=100, outcomes=10, objective=objective, **kw_a),
                      req, lim=limit("ad_1", "s1", 200, reason="Signed indivisible booking "
                                                               "for the next flight: $71 total.")),
             decision(pair("ad_2", "s1", spend=b_spend, outcomes=b_outcomes,
                           objective=objective, **kw_b),
                      req, lim=limit("ad_2", "s1", 200, reason="Signed indivisible booking for "
                                     f"the next flight: ${b_block} total."))]
        rules = [{"id": "r0", "kind": "block_quote", "args": {}},
                 {"id": "r1", "kind": "max_options", "args": {"n": 1}}, *extra]
        ctx = case(req, d, rules)
        return ctx, verify(rules_plan(ctx), ctx)

    def test_max_options_among_blocks_maximizes_projected_outcomes(self):
        ctx, vp = self.blocks_case()
        self.assertEqual([d.ad_id for d in ctx.order], ["ad_1", "ad_2"])
        mo = next(a for a in vp.rules_applied if a["kind"] == "max_options")
        self.assertEqual(mo["selection"], "projected_objective")
        bc = mo["block_choice"]
        # $71 / $100 x 10 = 7.1 -> 7; $150 / $150 x 11 = 11
        self.assertEqual({tuple(b["pair"]): b["projected"] for b in bc["blocks"]},
                         {("ad_1", "s1"): 7, ("ad_2", "s1"): 11})
        self.assertEqual((bc["chosen"], bc["chosen_total"]), ([["ad_2", "s1"]], 11))
        self.assertEqual(vp.as_set(), {("ad_2", "s1", 150)})
        self.assertEqual(vp.unallocated, 10)

    def test_max_options_among_blocks_tie_goes_to_rank_order(self):
        # ad_2: $150 / $214.29 x 10 = 7.0 -> 7, the same as ad_1 -> rank order (ad_1)
        ctx, vp = self.blocks_case(b_spend=214.29, b_outcomes=10)
        mo = next(a for a in vp.rules_applied if a["kind"] == "max_options")
        self.assertEqual(mo["block_choice"]["chosen_total"], 7)
        self.assertEqual(vp.as_set(), {("ad_1", "s1", 71)})

    def test_max_options_among_blocks_must_fit(self):
        # $120 budget: the $150 block cannot be booked, so the $71 one is kept
        ctx, vp = self.blocks_case(budget=120)
        mo = next(a for a in vp.rules_applied if a["kind"] == "max_options")
        cands = {tuple(map(tuple, c["pairs"])): c["fits"] for c in mo["block_choice"]["candidates"]}
        self.assertEqual(cands, {(("ad_1", "s1"),): True, (("ad_2", "s1"),): False})
        self.assertEqual(vp.as_set(), {("ad_1", "s1", 71)})
        # n = 2 with both fitting ($230 budget): the cap does not bind, both booked
        ctx, vp = self.blocks_case(budget=230, extra=[{"id": "r2", "kind": "max_options",
                                                        "args": {"n": 2}}])
        self.assertEqual(vp.as_set(), {("ad_2", "s1", 150)})      # n = 1 still wins

    def test_max_options_among_blocks_net_value_and_cost_per_outcome(self):
        # net_value: projected net = block / spend x net. ad_1 $71 / $100 x $40 = 28.4;
        # ad_2 $150 / $150 x $45 = 45 -> ad_2 (ranked second: 0.3 vs 0.4 per dollar)
        ctx, vp = self.blocks_case(objective="net_value", a_value=40.0, b_value=45.0)
        self.assertEqual([d.ad_id for d in ctx.order], ["ad_1", "ad_2"])
        bc = next(a for a in vp.rules_applied if a["kind"] == "max_options")["block_choice"]
        self.assertEqual({tuple(b["pair"]): b["projected"] for b in bc["blocks"]},
                         {("ad_1", "s1"): 28.4, ("ad_2", "s1"): 45})
        self.assertEqual(vp.as_set(), {("ad_2", "s1", 150)})
        # cost_per_outcome: projected outcomes, as for max_confirmed_outcomes
        ctx, vp = self.blocks_case(objective="cost_per_outcome")
        self.assertEqual(vp.as_set(), {("ad_2", "s1", 150)})

    def test_max_options_mixed_blocks_keeps_rank_order(self):
        # only one of the two pairs is a fixed block: rank order as before
        vp = self.run_rules({"kind": "block_quote", "args": {}},
                            {"kind": "max_options", "args": {"n": 1}})
        mo = next(a for a in vp.rules_applied if a["kind"] == "max_options")
        self.assertEqual((mo["selection"], mo["kept"]), ("rank_order", [["ad_1", "s1"]]))
        self.assertNotIn("block_choice", mo)

    def test_max_options_malformed_refused(self):
        for n in (0, -1, 1.5, "two", None, True):
            vp = self.run_rules({"kind": "max_options", "args": {"n": n}})
            self.assertEqual((vp.as_set(), len(vp.rules_refused)), (self.ref, 1), n)

    # -- recommend_if: recorded, never changes the fill
    def test_recommend_if_records_and_keeps_fill(self):
        vp = self.run_rules({"kind": "recommend_if", "args": {
            "field": "qualifying_outcomes", "op": "==", "value": "0", "target_ad_id": "ad_2"}})
        self.assertEqual(vp.as_set(), self.ref)
        self.assertEqual(vp.recommend_inputs, [{
            "rule": "r0", "holds": False, "subject": "ad_2", "target": "ad_2",
            "field": "qualifying_outcomes", "op": "==", "value": 0.0}])
        self.assertEqual(vp.trace()["recommend_inputs"], vp.recommend_inputs)
        self.assertFalse([c for c in vp.corrections if c["kind"] != "accepted_deviation"])
        vp = self.run_rules({"kind": "recommend_if", "args": {
            "field": "qualifying_outcomes", "op": "<", "value": "5", "target_ad_id": "ad_2"}})
        self.assertTrue(vp.recommend_inputs[0]["holds"])

    def test_recommend_if_subject_differs_and_unknown(self):
        self.d.append(decision(pair("ad_4", "s4", p_status="pending"), self.req))
        vp = self.run_rules({"kind": "recommend_if", "args": {
            "field": "qualifying_outcomes", "op": "==", "value": "0", "subject_ad_id": "ad_4",
            "target_ad_id": "ad_1"}})
        r = vp.recommend_inputs[0]
        self.assertEqual((r["holds"], r["subject"], r["target"]), (None, "ad_4", "ad_1"))
        self.assertEqual(vp.rules_applied[0]["unknown"], [["ad_4", "s4"]])
        # a non-qualifying target is fine: the recommendation is about the ad, not funding
        vp = self.run_rules({"kind": "recommend_if", "args": {
            "field": "primary.status", "op": "==", "value": "pending", "target_ad_id": "ad_4"}})
        self.assertTrue(vp.recommend_inputs[0]["holds"])
        self.assertEqual(vp.as_set(), self.ref)

    def test_recommend_if_reads_the_eligible_scope(self):
        # "the current cohort": the subject has an eligible pair with a settled 0
        # (CPO undefined: status unavailable, reason "zero outcomes") and an
        # ineligible pair with 10. No scope_id -> the eligible pair is read
        zero = pair("ad_4", "s4", spend=30, outcomes=1)
        zero.qualifying_outcomes, zero.primary.value = 0, None
        zero.primary.status, zero.primary.reason = "unavailable", "zero outcomes"
        self.d.append(decision(zero, self.req))
        self.d.append(decision(pair("ad_4", "s9", spend=80, outcomes=10, eligible=False),
                               self.req))
        args = {"field": "qualifying_outcomes", "op": "==", "value": "0", "target_ad_id": "ad_4"}
        vp = self.run_rules({"kind": "recommend_if", "args": args})
        self.assertEqual(vp.rules_refused, [])
        a = vp.rules_applied[0]
        self.assertEqual((a["holds"], a["met"], a["read_on"]),
                         (True, [["ad_4", "s4"]], "its pair in an eligible scope"))
        self.assertEqual(vp.recommend_inputs[0]["holds"], True)
        self.assertEqual(vp.as_set(), self.ref)
        # the settled 0 is known even if the count were left null
        zero.qualifying_outcomes = None
        self.assertTrue(self.run_rules({"kind": "recommend_if", "args": args}
                                       ).recommend_inputs[0]["holds"])
        # a pending count in the eligible scope stays unknown
        self.d[3] = decision(pair("ad_4", "s4", p_status="pending"), self.req)
        a = self.run_rules({"kind": "recommend_if", "args": args}).rules_applied[0]
        self.assertEqual((a["holds"], a["unknown"]), (None, [["ad_4", "s4"]]))
        self.assertEqual(a["facts"][0]["primary_status"], "pending")
        # two eligible pairs: still not exactly one -> refused
        self.d.append(decision(pair("ad_4", "s5", spend=30, outcomes=3, s_value=12,
                                    meets=False), self.req))
        vp = self.run_rules({"kind": "recommend_if", "args": args})
        self.assertIn("not exactly one", vp.rules_refused[0]["why"])
        # an explicit scope_id still wins
        vp = self.run_rules({"kind": "recommend_if", "args": {**args, "scope_id": "s9"}})
        self.assertEqual(vp.rules_applied[0]["holds"], False)

    def test_recommend_if_malformed_refused(self):
        for args in ({"field": "qualifying_outcomes", "op": "==", "value": "0"},
                     {"field": "qualifying_outcomes", "op": "==", "value": "0",
                      "target_ad_id": "ad_9"},
                     {"field": "ctr", "op": "==", "value": "0", "target_ad_id": "ad_1"}):
            vp = self.run_rules({"kind": "recommend_if", "args": args})
            self.assertEqual((vp.recommend_inputs, len(vp.rules_refused)), ([], 1), args)

    # -- test_price: validated and costed, never a hold (§2.1, R29)
    def test_test_price_is_not_a_hold(self):
        vp = self.run_rules({"kind": "test_price",
                             "args": {"per_arm_usd": 24, "arms": 2, "fees_usd": 6}})
        a = vp.rules_applied[0]
        self.assertEqual((a["test_cost_usd"], a["cross_checked_with"], a["arms_assumed"]),
                         (54, "ad-limit_ad_1_s1", False))
        self.assertEqual(vp.as_set(), self.ref)           # the fill is unchanged
        self.assertEqual(vp.unallocated, 0)
        # available_for_test = budget - rollout = 150 - 150 = 0 -> shortfall 54
        self.assertEqual(vp.test_inputs, [{
            "rule": "r0", "estimated_cost_usd": 54, "available_for_test_usd": 0,
            "test_shortfall_usd": 54, "fits_budget": False,
            "cross_checked_with": "ad-limit_ad_1_s1"}])
        self.assertEqual(vp.trace()["test_inputs"], vp.test_inputs)

    def test_test_price_fits_after_rollout(self):
        # R29: case_636-like numbers: budget 150, rollout 90 -> 60 available, cost 50 fits
        self.d[2] = decision(pair("ad_3", "s3", spend=220, outcomes=20), self.req, scope_cap=0)
        self.d[1] = decision(pair("ad_2", "s2", spend=40, outcomes=4), self.req, scope_cap=30)
        self.ref = {("ad_1", "s1", 60), ("ad_2", "s2", 30)}
        vp = self.run_rules({"kind": "test_price", "args": {"per_arm_usd": 25, "arms": 2}})
        self.assertEqual(vp.rules_refused[0]["why"][:10], "test price")   # row says $24 + $6
        self.d[0] = decision(pair("ad_1", "s1", spend=96, outcomes=12), self.req,
                             scope_cap=100, lim=limit("ad_1", "s1", 60))
        vp = self.run_rules({"kind": "test_price", "args": {"per_arm_usd": 25, "arms": 2}})
        self.assertEqual(vp.test_inputs[0]["available_for_test_usd"], 60)
        self.assertEqual((vp.test_inputs[0]["test_shortfall_usd"],
                          vp.test_inputs[0]["fits_budget"]), (-10, True))
        self.assertEqual(vp.unallocated, 60)

    def test_test_price_two_arms_assumed(self):
        vp = self.run_rules({"kind": "test_price", "args": {"per_arm_usd": 24, "fees_usd": 6}})
        self.assertEqual((vp.rules_applied[0]["arms"], vp.rules_applied[0]["arms_assumed"]),
                         (2, True))

    def test_test_price_refused_or_uncross_checked(self):
        vp = self.run_rules({"kind": "test_price", "args": {"per_arm_usd": 30, "arms": 2}})
        self.assertIn("disagrees", vp.rules_refused[0]["why"])
        self.assertEqual((vp.as_set(), vp.test_inputs), (self.ref, []))
        # a cost above the budget is a shortfall, not a refusal
        vp = self.run_rules({"kind": "test_price", "args": {"per_arm_usd": 24, "arms": 7,
                                                            "fees_usd": 6}})
        self.assertEqual(vp.test_inputs[0]["estimated_cost_usd"], 174)
        self.assertEqual(vp.as_set(), self.ref)
        # without a priced limit row the cost is used uncross-checked
        self.d[0] = decision(pair("ad_1", "s1", spend=96, outcomes=12), self.req,
                             scope_cap=100, lim=limit("ad_1", "s1", 60))
        vp = self.run_rules({"kind": "test_price", "args": {"per_arm_usd": 10, "arms": 3}})
        self.assertEqual((vp.rules_applied[0]["test_cost_usd"],
                          vp.rules_applied[0]["cross_checked_with"]), (30, None))

    # -- block_quote
    def test_block_quote_from_limit_row(self):
        vp = self.run_rules({"kind": "block_quote", "args": {}})
        self.assertEqual(vp.rules_applied[0]["blocks"],
                         [{"pair": ["ad_2", "s2"], "block_usd": 50,
                           "limit_id": "ad-limit_ad_2_s2"}])
        # ad_2 books exactly its $50 block; the budget left moves on to ad_3
        self.assertEqual(vp.as_set(), {("ad_1", "s1", 60), ("ad_2", "s2", 50),
                                       ("ad_3", "s3", 40)})

    def test_block_quote_without_a_limit_block_is_refused(self):
        vp = self.run_rules({"kind": "block_quote", "args": {"ad_id": "ad_3"}})
        self.assertEqual(len(vp.rules_refused), 1)
        self.assertEqual(vp.as_set(), self.ref)
        # a block that does not fit the room is booked as nothing
        self.d[1] = decision(pair("ad_2", "s2", spend=40, outcomes=4), self.req, scope_cap=70,
                             lim=limit("ad_2", "s2", 100, reason="Signed indivisible booking "
                                                                 "for the next flight: $80 total."))
        vp = self.run_rules({"kind": "block_quote", "args": {}})
        self.assertNotIn("ad_2", {a["ad_id"] for a in vp.allocations})


class BlockQuoteSpanTest(unittest.TestCase):
    """block_quote without a limit-row price: the span's one dollar amount."""

    def run_case(self, question, span, limits=(None, None), args=None):
        req = request(objective="net_value", budget=125, question=question)
        d = [decision(pair("ad_09", "s1", spend=100, objective="net_value", value=60.0), req,
                      lim=limits[0]),
             decision(pair("ad_11", "s1", spend=100, objective="net_value", value=40.0), req,
                      lim=limits[1]),
             decision(pair("ad_12", "s2", spend=100, objective="net_value", value=30.0), req)]
        ctx = case(req, d, [{"id": "r0", "kind": "block_quote", "span": span,
                             "args": args or {}}])
        return verify(rules_plan(ctx), ctx)

    Q = ("We can run one more $90 block for Target. The signed terms are $22 per unit for "
         "ad_09 and $25 for ad_11.")

    def test_span_amount_for_the_named_ads(self):
        vp = self.run_case(self.Q, "We can run one more $90 block for Target.")
        blocks = vp.rules_applied[0]["blocks"]
        self.assertEqual([(b["pair"], b["block_usd"], b["source"]) for b in blocks],
                         [(["ad_09", "s1"], 90, "rule span"), (["ad_11", "s1"], 90, "rule span")])
        # ad_09 books its $90 block; ad_11's $90 does not fit the $35 left; ad_12
        # (not named, no block) takes the rest
        self.assertEqual(vp.as_set(), {("ad_09", "s1", 90), ("ad_12", "s2", 35)})

    def test_span_amount_for_every_pair_when_no_ad_is_named(self):
        vp = self.run_case("We can run one more $90 block.", "one more $90 block")
        self.assertEqual(len(vp.rules_applied[0]["blocks"]), 3)
        self.assertEqual(vp.rules_applied[0]["blocks"][0]["for"],
                         "every qualifying pair (no ad named)")

    def test_limit_row_price_wins(self):
        lim = limit("ad_09", "s1", 200, reason="Signed indivisible booking for the next "
                                               "flight: $50 total.")
        vp = self.run_case(self.Q, "one more $90 block", limits=(lim, None))
        by = {tuple(b["pair"]): b for b in vp.rules_applied[0]["blocks"]}
        self.assertEqual((by[("ad_09", "s1")]["block_usd"], by[("ad_09", "s1")]["limit_id"]),
                         (50, "ad-limit_ad_09_s1"))
        self.assertEqual(by[("ad_11", "s1")]["block_usd"], 90)

    def test_refused_without_exactly_one_amount(self):
        for span in ("The booking options are fixed and cannot be prorated.",
                     "a $60 block or a $90 block"):
            vp = self.run_case(self.Q, span)
            self.assertEqual(len(vp.rules_refused), 1, span)
            self.assertIn("dollar amount", vp.rules_refused[0]["why"])
            self.assertEqual(vp.rules_applied, [])


class AppliedRulesReportTest(unittest.TestCase):
    def test_report_lists_rule_span_args_and_change(self):
        from types import SimpleNamespace
        from evaluation.applied_rules import report_md
        req = request(budget=100)
        d = [decision(pair("ad_1", "s1", spend=80, outcomes=10), req, scope_cap=60),
             decision(pair("ad_2", "s2", spend=40, outcomes=4), req, scope_cap=60)]
        rules = [{"id": "q_abc#1", "kind": "leave_open_if", "span": "only if ten or more",
                  "args": {"field": "qualifying_outcomes", "op": ">=", "value": "10",
                           "effect": "require"}},
                 {"id": "q_abc#2", "kind": "leave_open_if", "span": "x",
                  "args": {"field": "ctr", "op": "==", "value": "1", "effect": "require"}}]
        ctx = case(req, d, rules)
        vp = verify(rules_plan(ctx), ctx)
        out = SimpleNamespace(verified=vp, allocation=ctx, row={"case_id": "syn_1"})
        md = report_md([out], {"syn_1": {("ad_1", "s1"): 60, ("ad_2", "s2"): 40}})
        self.assertIn("Applied: 1. Refused by the verifier: 1.", md)
        self.assertIn("| syn_1 | `q_abc` | leave_open_if | only if ten or more |", md)
        self.assertIn("ad_2/s2 40→0", md)          # rule effect and vs --llm off
        self.assertIn("## Refused", md)
        self.assertIn("No question rule was applied", report_md([]))

    def test_report_explains_recommend_if_and_min_outcomes(self):
        from types import SimpleNamespace
        from evaluation.applied_rules import report_md
        req = request(budget=100)
        d = [decision(pair("ad_1", "s1", spend=80, outcomes=10), req, scope_cap=60),
             decision(pair("ad_2", "s2", p_status="pending"), req)]
        rules = [{"id": "q_x#1", "kind": "min_outcomes", "span": "at least 9",
                  "args": {"min_outcomes": 9}},
                 {"id": "q_x#2", "kind": "recommend_if", "span": "only if zero",
                  "args": {"field": "qualifying_outcomes", "op": "==", "value": "0",
                           "target_ad_id": "ad_2"}}]
        ctx = case(req, d, rules)
        out = SimpleNamespace(verified=verify(rules_plan(ctx), ctx), allocation=ctx,
                              row={"case_id": "syn_1"})
        md = report_md([out])
        self.assertIn("## recommend_if facts", md)
        self.assertIn("unknown: ad_2/s2 pending", md)
        self.assertIn("## min_outcomes: eligible pairs below N", md)
        self.assertIn("| syn_1 | 9 | ad_1/s1 10 | ad_2/s2 q=None [primary_not_confirmed] | 0 |",
                      md)


if __name__ == "__main__":
    unittest.main()
