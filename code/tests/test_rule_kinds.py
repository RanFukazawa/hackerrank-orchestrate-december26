"""Checkable rule kinds (v7 fix 1, §2.6.1 / §2.6.3): the question schema v2
(leave_open_if as a structured condition, test_price with spans, block_quote
as a flag), their validators, and the verifier's checks on synthetic cases."""
import unittest

from agent.interpret import layer
from agent.interpret.schemas import READING_SCHEMAS, validate
from agent.llm.prompting import load_prompt
from agent.verifier import (CHECKABLE_KINDS, CONDITION_OPS, FACT_FIELDS, LEAVE_OPEN_EFFECTS,
                            rules_plan, verify)

from tests.synthetic import case, decision, limit, pair, request

Q = ("Commit the last $150 today. Fund the follow-up only if the current cohort has a "
     "confirmed count of zero. A useful comparison requires at least $24 of media per arm "
     "plus a one-time $6 setup fee across two arms. Book whole blocks only.")


def reading(*rules):
    return {"type": "commit_today", "facets": [], "sub_questions": [],
            "extra_rules": list(rules), "ids_mentioned": []}


def leave_open(**over):
    args = {"field": "qualifying_outcomes", "op": "==", "value": "0", "effect": "exclude_pair",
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


class SchemaV2Test(unittest.TestCase):
    def test_version_and_vocabulary(self):
        self.assertEqual(load_prompt("interpret_question")[0], "interpret_question/2")
        self.assertEqual(layer.VERIFIER_RULE_KINDS, CHECKABLE_KINDS)
        self.assertEqual(set(CHECKABLE_KINDS), {"min_outcomes", "hold_for_test", "block_quote",
                                                "leave_open_if", "test_price"})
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

    # -- leave_open_if
    def test_leave_open_exclude_pair(self):
        vp = self.run_rules({"kind": "leave_open_if", "args": {
            "field": "qualifying_outcomes", "op": "<", "value": "10", "effect": "exclude_pair"}})
        self.assertEqual(vp.rules_applied[0]["met"], [["ad_2", "s2"]])
        self.assertEqual(vp.as_set(), {("ad_1", "s1", 60), ("ad_3", "s3", 90)})
        self.assertTrue(any(c["kind"] == "accepted_deviation" for c in vp.corrections))

    def test_leave_open_hold_all(self):
        vp = self.run_rules({"kind": "leave_open_if", "args": {
            "field": "primary.value", "op": ">=", "value": "11", "effect": "hold_all"}})
        self.assertTrue(vp.rules_applied[0]["held_all"])
        self.assertEqual((vp.allocations, vp.unallocated), ([], 150))
        # not met anywhere -> nothing changes
        vp = self.run_rules({"kind": "leave_open_if", "args": {
            "field": "spend_usd", "op": ">", "value": "1000", "effect": "hold_all"}})
        self.assertEqual(vp.as_set(), self.ref)
        self.assertEqual(vp.rules_applied[0]["met"], [])

    def test_leave_open_status_and_ad_filter(self):
        vp = self.run_rules({"kind": "leave_open_if", "args": {
            "field": "primary.status", "op": "==", "value": "confirmed",
            "effect": "exclude_pair", "ad_id": "ad_3"}})
        self.assertEqual(vp.rules_applied[0]["met"], [["ad_3", "s3"]])
        self.assertNotIn("ad_3", {a["ad_id"] for a in vp.allocations})

    def test_leave_open_malformed_refused(self):
        for args in ({"field": "ctr", "op": "==", "value": "1", "effect": "exclude_pair"},
                     {"field": "spend_usd", "op": "~", "value": "1", "effect": "exclude_pair"},
                     {"field": "spend_usd", "op": "<", "value": "x", "effect": "exclude_pair"},
                     {"field": "primary.status", "op": "<", "value": "pending",
                      "effect": "hold_all"},
                     {"field": "spend_usd", "op": "<", "value": "1", "effect": "drop"}):
            vp = self.run_rules({"kind": "leave_open_if", "args": args})
            self.assertEqual(vp.as_set(), self.ref, args)
            self.assertEqual(len(vp.rules_refused), 1, args)

    # -- test_price
    def test_test_price_hold_cross_checked(self):
        vp = self.run_rules({"kind": "test_price",
                             "args": {"per_arm_usd": 24, "arms": 2, "fees_usd": 6}})
        a = vp.rules_applied[0]
        self.assertEqual((a["hold_usd"], a["cross_checked_with"], a["arms_assumed"]),
                         (54, "ad-limit_ad_1_s1", False))
        # 150 - 54 = 96: ad_1 60, ad_2 36
        self.assertEqual(vp.as_set(), {("ad_1", "s1", 60), ("ad_2", "s2", 36)})
        self.assertEqual(vp.unallocated, 54)

    def test_test_price_two_arms_assumed(self):
        vp = self.run_rules({"kind": "test_price", "args": {"per_arm_usd": 24, "fees_usd": 6}})
        self.assertEqual((vp.rules_applied[0]["arms"], vp.rules_applied[0]["arms_assumed"]),
                         (2, True))

    def test_test_price_refused(self):
        # disagrees with the selected limit row's test terms ($24 per arm, $6 setup)
        vp = self.run_rules({"kind": "test_price", "args": {"per_arm_usd": 30, "arms": 2}})
        self.assertIn("disagrees", vp.rules_refused[0]["why"])
        self.assertEqual(vp.as_set(), self.ref)
        # matches the row's terms but 24 x 7 + 6 = 174 exceeds the $150 budget
        vp = self.run_rules({"kind": "test_price", "args": {"per_arm_usd": 24, "arms": 7,
                                                            "fees_usd": 6}})
        self.assertIn("exceeds the budget", vp.rules_refused[0]["why"])
        self.d[0] = decision(pair("ad_1", "s1", spend=96, outcomes=12), self.req,
                             scope_cap=100, lim=limit("ad_1", "s1", 60))
        vp = self.run_rules({"kind": "test_price", "args": {"per_arm_usd": 80, "arms": 2}})
        self.assertIn("exceeds the budget", vp.rules_refused[0]["why"])
        self.assertEqual(vp.as_set(), self.ref)
        # without a priced limit row, the hold applies uncross-checked
        vp = self.run_rules({"kind": "test_price", "args": {"per_arm_usd": 10, "arms": 3}})
        self.assertEqual((vp.rules_applied[0]["hold_usd"],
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


if __name__ == "__main__":
    unittest.main()
