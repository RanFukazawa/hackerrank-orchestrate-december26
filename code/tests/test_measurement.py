"""Measurement gate (architecture §2.1, R22): phrase map, synthetic paths,
real placeholder fallbacks, no misfire on samples, 537-request sweep."""
import unittest
from collections import Counter

from agent.loader import shared_dataset
from agent.measurement import (BLANK_RULE, EFFECTS, PHRASE_RULES, RULES_BY_KEY,
                               classify_definition, expected_window_days, gate_case,
                               gate_outcome_row, gate_outcomes, gate_secondary,
                               gate_secondary_row, normalize)
from agent.retrieval import Result, latest_by_key

# Rows per phrase rule over the whole outcome_reports table.
RULE_ROWS = {
    "blank": 4049, "signed_or_reconciled": 171, "proxy_count": 133, "review_open": 60,
    "plain_definition": 59, "final_day_incomplete": 38, "planning_attribution": 34,
    "dashboard_placeholder": 20, "reconciliation_pending": 2,
    "operational_dashboard_export": 2, "provisional_rows": 2, "partial_day_export": 1,
}

# Decisions per (rule, status) when every request (37 samples + 500 scored)
# is gated at its own as_of. A row seen by several cases counts once per case.
SWEEP = {
    ("blank", "confirmed"): 3967,
    ("plain_definition", "confirmed"): 815,
    ("proxy_count", "confirmed"): 891,
    ("signed_or_reconciled", "confirmed"): 114,
    ("operational_dashboard_export", "confirmed"): 2,   # both via fallback
    ("final_day_incomplete", "partial_window"): 38,
    ("partial_day_export", "partial_window"): 1,
    ("review_open", "pending"): 30,
    ("reconciliation_pending", "pending"): 2,
    ("dashboard_placeholder", "unavailable"): 20,
    ("planning_attribution", "unavailable"): 34,
    ("provisional_rows", "unavailable"): 2,
}
SWEEP_STATUS = {"confirmed": 5789, "partial_window": 39, "pending": 32, "unavailable": 56}
SWEEP_SECONDARY = {"confirmed": 2461, "pending": 76}
# secondary rows with a numerator and denominator 0 (-> unavailable): none in the data
SWEEP_ZERO_DENOMINATOR = 0
# (retrieval group, ad label) per gated report_id, fallback rows included
SWEEP_SOURCES = {("client", "campaign"): 6402, ("peer", "peer"): 2053}


def row(report_id, reported_on, count, definition=None, delivery="delivery_X", event="ev"):
    return {"report_id": report_id, "delivery_id": delivery, "event": event, "stage": "outcome",
            "count": count, "reported_on": reported_on, "settles_on": None,
            "measurement_definition": definition}


def outcome_result(rows, as_of):
    kept, superseded, after = latest_by_key(rows, lambda r: (r["delivery_id"], r["event"]), as_of)
    return Result("outcome_reports", kept, [r["report_id"] for r in kept],
                  {"after_as_of": after}, superseded)


SIGNED = "Signed seven-day reconciliation. One eligible kit request per household."
PLACEHOLDER = "Dashboard placeholder. The signed qualifying outcome report controls the decision."
EXPORT = ("Operational dashboard export. Rolling 14-day request submissions at refresh time. "
          "Includes repeated household submissions and pending model checks.")


class PhraseMapTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ds = shared_dataset()
        cls.rows = ds.query("outcome_reports", "SELECT measurement_definition d, count(*) n "
                                               "FROM outcome_reports GROUP BY 1")

    def test_distinct_definitions(self):
        texts = [r["d"] for r in self.rows if r["d"] is not None]
        self.assertEqual(len(texts), 166)
        self.assertEqual(sum(r["n"] for r in self.rows), 4571)
        self.assertEqual(sum(r["n"] for r in self.rows if r["d"] is None), 4049)
        self.assertNotIn("", texts)
        self.assertEqual(len({normalize(t) for t in texts}), 50)

    def test_rule_row_counts(self):
        c = Counter()
        for r in self.rows:
            c[classify_definition(r["d"]).key] += r["n"]
        self.assertEqual(dict(c), RULE_ROWS)
        self.assertEqual(set(c), set(RULES_BY_KEY), "every rule is used and no rule is dead")

    def test_rule_effects_are_known(self):
        for r in PHRASE_RULES + (BLANK_RULE,):
            self.assertIn(r.effect, EFFECTS, r.key)

    def test_order_sensitive_phrases(self):
        # "pending model checks" inside a dashboard export is unavailable, not pending
        self.assertEqual(classify_definition(EXPORT).key, "operational_dashboard_export")
        # "this dashboard" with an incomplete final day is a partial window
        self.assertEqual(classify_definition(
            "Session denominator for this dashboard. The final day is incomplete.").effect,
            "partial_window")
        # the cancellation review is complete: plain, not pending
        self.assertEqual(classify_definition(
            "Counts paid orders with a fulfilled pickup record. The cancellation review covers "
            "the full paid pickup cohort.").key, "plain_definition")
        self.assertEqual(classify_definition(
            "First verified campaign publication per eligible marketer. Migration "
            "reconciliation pending.").key, "reconciliation_pending")
        self.assertEqual(classify_definition("  ").key, "blank")
        self.assertEqual(classify_definition(None).key, "blank")

    def test_normalize(self):
        self.assertEqual(
            normalize("Paid outbound clicks. Reporting window 2026-12-03 through 2026-12-09."),
            "Paid outbound clicks. Reporting window <DATE> through <DATE>.")
        self.assertEqual(normalize("Planning deck labels this result as ad_98 across"),
                         "Planning deck labels this result as ad_N across")
        self.assertEqual(normalize("Signed review replacing the cumulative snapshot. Exclusions "
                                   "include wrong SKU, returned pair, or unavailable size."),
                         "Signed review replacing the cumulative snapshot. Exclusions include <LIST>.")


class SyntheticGateTest(unittest.TestCase):
    """Paths the samples never reach (R22)."""

    def gate_one(self, rows, as_of="2026-01-10"):
        decisions = gate_outcomes(outcome_result(rows, as_of), as_of)
        self.assertEqual(len(decisions), 1)
        return decisions[0]

    def test_blank_and_plain_unchanged(self):
        for definition in (None, "A merchant received its first verified payment."):
            d = self.gate_one([row("r1", "2026-01-05", 7, definition)])
            self.assertEqual((d.status, d.changed, d.count), ("confirmed", False, 7))
            d = self.gate_one([row("r1", "2026-01-05", None, definition)])
            self.assertEqual((d.status, d.changed, d.count), ("pending", False, None))

    def test_pending_review_open(self):
        d = self.gate_one([row("r1", "2026-01-05", None, "Qualification review still open for this cohort.")])
        self.assertEqual((d.effect, d.status, d.changed), ("pending", "pending", False))
        # a count under an open review is still pending: the gate changes the status
        d = self.gate_one([row("r1", "2026-01-05", 9, "Qualification review still open for this cohort.")])
        self.assertEqual((d.status, d.changed, d.count), ("pending", True, None))

    def test_partial_window(self):
        text = "Engaged sessions. The final day is a partial export. Reporting window 2026-01-01 through 2026-01-07."
        d = self.gate_one([row("r1", "2026-01-08", 322, text)])
        # the partial value is still reported (output contract): count is the used row's
        self.assertEqual((d.effect, d.status, d.changed, d.count),
                         ("partial_window", "partial_window", True, 322))
        self.assertIn("final day", d.reason)
        d = self.gate_one([row("r1", "2026-01-08", None, text)])
        self.assertEqual(d.status, "pending")

    def test_count_by_status(self):
        """count = used row's count for confirmed and partial_window only."""
        cases = [
            (row("r1", "2026-01-05", 7), "confirmed", 7),
            (row("r1", "2026-01-05", 9, "Engaged sessions. The final day is incomplete."),
             "partial_window", 9),
            (row("r1", "2026-01-05", 9, "Qualification review still open for this cohort."),
             "pending", None),
            (row("r1", "2026-01-05", None), "pending", None),
            (row("r1", "2026-01-05", 4, PLACEHOLDER), "unavailable", None),
        ]
        for r, status, count in cases:
            d = self.gate_one([r])
            self.assertEqual((d.status, d.count), (status, count), r["measurement_definition"])

    def test_unavailable_without_fallback(self):
        d = self.gate_one([row("r1", "2026-01-05", 0, PLACEHOLDER)])
        self.assertEqual((d.effect, d.status, d.used, d.fallback), ("unavailable", "unavailable", None, False))
        self.assertIn("no earlier usable row", d.reason)

    def test_placeholder_falls_back_to_newest_usable_row(self):
        rows = [row("r1", "2026-01-02", 23, SIGNED), row("r2", "2026-01-04", 13, SIGNED),
                row("r3", "2026-01-06", 27, EXPORT)]
        d = self.gate_one(rows)
        self.assertEqual(d.latest["report_id"], "r3")
        self.assertEqual((d.used["report_id"], d.status, d.count, d.fallback), ("r2", "confirmed", 13, True))
        self.assertIn("r3", d.reason)
        self.assertIn("r2", d.reason)
        self.assertEqual(d.trace()["used"], "r2")

    def test_fallback_ignores_rows_after_as_of(self):
        # signed -> placeholder -> signed (after as_of): fall back to the first signed row
        rows = [row("r1", "2026-01-02", 23, SIGNED), row("r2", "2026-01-06", 27, EXPORT),
                row("r3", "2026-01-12", 13, SIGNED)]
        d = self.gate_one(rows, as_of="2026-01-10")
        self.assertEqual((d.latest["report_id"], d.used["report_id"], d.count), ("r2", "r1", 23))
        # and if the later signed row is in range, it simply wins: no gate change
        d = self.gate_one(rows, as_of="2026-01-12")
        self.assertEqual((d.latest["report_id"], d.changed), ("r3", False))
        # direct call: a superseded row dated after as_of is never used
        d = gate_outcome_row(rows[1], [rows[2]], "2026-01-10")
        self.assertEqual(d.status, "unavailable")

    def test_fallback_skips_unusable_or_null_rows(self):
        rows = [row("r1", "2026-01-01", 11, SIGNED),
                row("r2", "2026-01-02", None, None),                         # pending
                row("r3", "2026-01-03", 40, PLACEHOLDER),                    # another placeholder
                row("r4", "2026-01-04", 50, "Qualification review still open for this cohort."),
                row("r5", "2026-01-05", 27, EXPORT)]
        d = self.gate_one(rows)
        self.assertEqual((d.used["report_id"], d.count), ("r1", 11))

    def test_keys_are_independent(self):
        rows = [row("a1", "2026-01-02", 5, SIGNED, event="e1"),
                row("b1", "2026-01-06", 27, EXPORT, event="e2")]
        ds = {d.event: d for d in gate_outcomes(outcome_result(rows, "2026-01-10"), "2026-01-10")}
        self.assertEqual(ds["e1"].status, "confirmed")
        self.assertEqual(ds["e2"].status, "unavailable")   # no usable row for e2

    def test_wrong_table_rejected(self):
        with self.assertRaises(ValueError):
            gate_outcomes(Result("secondary_reports", [], []), "2026-01-01")
        with self.assertRaises(ValueError):
            gate_secondary(Result("outcome_reports", [], []))


class SecondaryWindowTest(unittest.TestCase):
    def sec(self, metric="return_rate", window=7, num=3, den=30):
        return {"report_id": "s1", "delivery_id": "d1", "metric": metric, "numerator": num,
                "denominator": den, "window_days": window, "reported_on": "2026-01-05",
                "settles_on": None}

    def test_expected_window_from_metric_name(self):
        self.assertEqual(expected_window_days("seven_day_uninstall_rate"), 7)
        self.assertEqual(expected_window_days("x_14_day_rate"), 14)
        self.assertIsNone(expected_window_days("dealer_no_show_rate"))
        self.assertIsNone(expected_window_days("failed_guide_delivery_rate"))

    def test_shorter_window_is_partial(self):
        d = gate_secondary_row(self.sec("seven_day_uninstall_rate", window=5))
        self.assertEqual((d.status, d.changed), ("partial_window", True))
        self.assertIn("5 < expected 7", d.reason)
        d = gate_secondary_row(self.sec(window=3), expected=7)
        self.assertEqual(d.status, "partial_window")

    def test_full_or_unknown_window_unchanged(self):
        self.assertEqual(gate_secondary_row(self.sec("seven_day_uninstall_rate", 7)).status, "confirmed")
        self.assertEqual(gate_secondary_row(self.sec(window=8), expected=7).status, "confirmed")
        self.assertEqual(gate_secondary_row(self.sec(window=1)).status, "confirmed")  # no expected window

    def test_zero_denominator_is_unavailable(self):
        d = gate_secondary_row(self.sec("seven_day_uninstall_rate", 7, num=0, den=0))
        self.assertEqual((d.status, d.reason, d.changed), ("unavailable", "zero denominator", True))
        # takes precedence over a short window
        d = gate_secondary_row(self.sec("seven_day_uninstall_rate", 3, num=0, den=0))
        self.assertEqual(d.status, "unavailable")
        # a NULL numerator with a zero denominator is still just pending
        d = gate_secondary_row(self.sec(num=None, den=0))
        self.assertEqual(d.status, "pending")

    def test_null_numerator_stays_pending(self):
        d = gate_secondary_row(self.sec("seven_day_uninstall_rate", 3, num=None, den=None))
        self.assertEqual((d.status, d.changed), ("pending", False))

    def test_per_metric_override(self):
        r = Result("secondary_reports", [self.sec("a", 3), {**self.sec("b", 3), "report_id": "s2"}],
                   ["s1", "s2"])
        out = {d.metric: d.status for d in gate_secondary(r, {"a": 7})}
        self.assertEqual(out, {"a": "partial_window", "b": "confirmed"})


class RealCaseGateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ds = shared_dataset()

    def fallbacks(self, case_id):
        cg = gate_case(self.ds, self.ds.request(case_id))
        return [(d.latest["report_id"], d.used["report_id"], d.count) for d in cg.outcomes if d.fallback]

    def test_case_323_falls_back_to_signed_row_of_jan_28(self):
        # signed 23 (01-26) -> signed 13 (01-28) -> dashboard export 27 (01-29); as_of 01-29
        self.assertEqual(self.fallbacks("case_323"),
                         [("outcome-report_5211", "outcome-report_2200", 13)])

    def test_case_164_ignores_signed_row_after_as_of(self):
        # signed 23 (01-26) -> dashboard export 27 (01-29) -> signed 13 (01-30); as_of 01-29
        self.assertEqual(self.fallbacks("case_164"),
                         [("outcome-report_5212", "outcome-report_1879", 23)])

    def test_sources_label_ad_and_include_fallback_rows(self):
        cg = gate_case(self.ds, self.ds.request("case_323"))
        for rid in ("outcome-report_5211", "outcome-report_2200"):   # latest + fallback used
            self.assertEqual((cg.sources[rid], cg.groups[rid]), ("campaign", "client"))
        cg = gate_case(self.ds, self.ds.request("case_01"))
        self.assertEqual(set(cg.sources.values()) - {"campaign", "peer", "other_campaign"}, set())
        peer = [k for k, g in cg.groups.items() if g == "peer"]
        self.assertTrue(all(cg.sources[k] == "peer" for k in peer))

    def test_ad_label(self):
        from agent.measurement import ad_label
        self.assertEqual(ad_label({"ad_source": "peer", "ad_campaign_id": "c1"}, "c1"), "peer")
        self.assertEqual(ad_label({"ad_source": "campaign", "ad_campaign_id": "c2"}, "c1"),
                         "other_campaign")
        self.assertEqual(ad_label({"ad_source": "campaign", "ad_campaign_id": "c1"}, "c1"),
                         "campaign")

    def test_gate_never_changes_status_on_samples(self):
        changed, fell_back, seen = [], [], Counter()
        for req in self.ds.sample_requests:
            cg = gate_case(self.ds, req)
            for d in cg.outcomes:
                seen[d.rule] += 1
                if d.changed:
                    changed.append((req.case_id, d.latest["report_id"], d.rule))
                if d.fallback:
                    fell_back.append(req.case_id)
            changed += [(req.case_id, s.row["report_id"]) for s in cg.secondary if s.changed]
        self.assertEqual(changed, [])
        self.assertEqual(fell_back, [])
        self.assertGreater(seen["blank"], 0)

    def test_sweep_all_537_requests(self):
        ds = self.ds
        reqs = ds.sample_requests + ds.requests
        self.assertEqual(len(reqs), 537)
        by_rule, by_status, sec, src = Counter(), Counter(), Counter(), Counter()
        zero_den = 0
        errors = []
        for req in reqs:
            try:
                cg = gate_case(ds, req)
            except Exception as e:  # pragma: no cover - reported below
                errors.append((req.case_id, repr(e)))
                continue
            for d in cg.outcomes:
                by_rule[(d.rule, d.status)] += 1
                by_status[d.status] += 1
                self.assertLessEqual(d.latest["reported_on"], req.as_of)
                if d.used is not None:
                    self.assertLessEqual(d.used["reported_on"], req.as_of)
            sec.update(s.status for s in cg.secondary)
            zero_den += sum(1 for s in cg.secondary if s.reason == "zero denominator")
            src.update((cg.groups[k], v) for k, v in cg.sources.items())
            self.assertEqual(set(cg.sources), set(cg.groups))
        print(f"\n  gate sweep: outcomes {dict(by_status)}; secondary {dict(sec)}; "
              f"zero denominators {zero_den}; sources {dict(src)}")
        self.assertEqual(errors, [])
        self.assertEqual(dict(by_rule), SWEEP)
        self.assertEqual(dict(by_status), SWEEP_STATUS)
        self.assertEqual(dict(sec), SWEEP_SECONDARY)
        self.assertEqual(zero_den, SWEEP_ZERO_DENOMINATOR)
        self.assertEqual(dict(src), SWEEP_SOURCES)


if __name__ == "__main__":
    unittest.main()
