"""Metric engine (architecture §2, R6, R7, R16, R21): pooling with the mixed
rule, primary by objective, secondary rate and limit check, statuses from the
gate, claims, and a regression against all 270 sample decision_metrics."""
import csv
import json
import unittest
from collections import Counter

from agent.extract import extract_per_ad_values
from agent.loader import DATASET_DIR, shared_dataset
from agent.measurement import gate_outcome_row, gate_secondary_row
from agent.metrics import (_pair, compute_case_metrics, limit_check, pool_status,
                           primary_value, value_terms)

# 537-request sweep (37 samples + 500 scored), every (scope, campaign ad) pair
SWEEP_PAIRS = 2100
SWEEP_MULTI_DELIVERY = 10
SWEEP_MIXED = 0                  # no real pool mixes pending and settled parts
SWEEP_FUNDABLE_METRIC = 1695
SWEEP_PRIMARY = {
    ("cost_per_outcome", "confirmed"): 1722, ("net_value", "confirmed"): 174,
    ("max_confirmed_outcomes", "confirmed"): 111, ("cost_per_outcome", "unavailable"): 48,
    ("net_value", "unavailable"): 14, ("cost_per_outcome", "pending"): 28,
    ("net_value", "pending"): 2, ("max_confirmed_outcomes", "pending"): 1,
}
SWEEP_PRIMARY_REASONS = {
    "no outcome report": 42,              # all ineligible scopes, no row for the event
    "zero outcomes": 10,
    # 10 "signed reservation" net_value cases: the 20 eligible pairs take their
    # terms from the ad_limits row; the 10 ineligible-scope pairs have no row
    "no ad_limits contribution for this (scope, ad)": 10,
    "qualification review still open": 30,
    "reconciliation still pending": 1,
}
SWEEP_SECONDARY = {"confirmed": 1972, "pending": 76, "unavailable": 52}
SWEEP_CLAIM_RULES = {"planning_attribution": 34, "proxy_count": 88}

# "signed reservation" net_value cases: value terms only on the ad_limits row
SIGNED_RESERVATION_CASES = ("case_59", "case_145", "case_245", "case_282", "case_291",
                            "case_343", "case_346", "case_470", "case_518", "case_626")
SIGNED_RESERVATION_RESOLVED = 10          # cases with every eligible pair valued
SIGNED_RESERVATION_PAIRS = 20             # eligible pairs valued from ad_limits

SAMPLE_OBJECTS = 270
SAMPLE_EXACT_MATCHES = 270


def sample_metrics():
    with (DATASET_DIR / "sample_output.csv").open(newline="", encoding="utf-8") as fh:
        return {r["case_id"]: json.loads(r["decision_metrics_json"]) for r in csv.DictReader(fh)}


def close(a, b, tol=0.01):
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) <= tol


def compare(expected: dict, m) -> list[str]:
    """Differences between one sample object and our PairMetrics."""
    out = []
    if "spend_usd" in expected and not close(expected["spend_usd"], m.spend_usd):
        out.append(f"spend_usd {expected['spend_usd']} != {m.spend_usd}")
    if "qualifying_outcomes" in expected and expected["qualifying_outcomes"] != m.qualifying_outcomes:
        out.append(f"qualifying_outcomes {expected['qualifying_outcomes']} != {m.qualifying_outcomes}")
    P, S = expected["primary"], expected["secondary"]
    for label, exp, ours in (("primary.value", P["value"], m.primary.value),
                             ("secondary.value", S["value"], m.secondary.value)):
        if not close(exp, ours):
            out.append(f"{label} {exp} != {ours}")
    for label, exp, ours in (("primary.status", P["status"], m.primary.status),
                             ("secondary.status", S["status"], m.secondary.status),
                             ("meets_limit", S["meets_limit"], m.secondary.meets_limit),
                             ("primary.name", P["name"], m.primary.name),
                             ("primary.unit", P["unit"], m.primary.unit),
                             ("secondary.name", S["name"], m.secondary.name),
                             ("operator", S["operator"], m.secondary.operator)):
        if exp != ours:
            out.append(f"{label} {exp!r} != {ours!r}")
    if not close(S["limit"], m.secondary.limit):
        out.append(f"limit {S['limit']} != {m.secondary.limit}")
    return out


def by_pair(case_id):
    ds = shared_dataset()
    return {(m.ad_id, m.scope_id): m for m in compute_case_metrics(ds, ds.request(case_id))}


class WorkedExamplesTest(unittest.TestCase):
    def test_case_01_cost_and_uninstall_rates(self):
        m = by_pair("case_01")
        want = {  # (ad, scope): (CPO, rate, rate status, meets_limit)
            ("ad_13", "scope_110"): (6.0, 12.0, "confirmed", False),
            ("ad_12", "scope_110"): (9.0, 4.0, "confirmed", True),
            ("ad_13", "scope_29"): (6.0, 3.33, "confirmed", True),
            ("ad_12", "scope_29"): (10.0, None, "pending", None),
        }
        self.assertEqual(set(m), set(want))
        for k, (cpo, rate, st, meets) in want.items():
            p = m[k]
            self.assertEqual((p.primary.name, p.primary.unit, p.primary.status),
                             ("cost_per_outcome", "USD", "confirmed"), k)
            self.assertEqual(p.primary.value, cpo, k)
            self.assertEqual((p.secondary.value, p.secondary.status, p.secondary.meets_limit),
                             (rate, st, meets), k)
            self.assertEqual(p.fundable_metric, meets is True, k)
        self.assertEqual(m[("ad_13", "scope_110")].secondary.unit, "percent")
        self.assertIn("not settled", m[("ad_12", "scope_29")].secondary.reason)

    def test_case_12_net_values(self):
        m = by_pair("case_12")
        # (26 - 0) x outcomes - spend
        self.assertEqual(m[("ad_51", "scope_46")].primary.value, 436)   # 26 x 19 - 58
        self.assertEqual(m[("ad_53", "scope_46")].primary.value, 343)   # 26 x 16 - 73
        self.assertEqual(m[("ad_50", "scope_46")].primary.value, 150)   # 26 x 8 - 58
        for p in m.values():
            if p.eligible:
                self.assertEqual((p.primary.unit, p.primary.status), ("USD", "confirmed"))
                self.assertEqual(p.primary.reason, "value terms: request columns")

    def test_case_03_count(self):
        p = by_pair("case_03")[("ad_08", "scope_115")]
        self.assertEqual((p.primary.name, p.primary.value, p.primary.unit, p.primary.status),
                         ("max_confirmed_outcomes", 17, "count", "confirmed"))
        self.assertEqual(p.qualifying_outcomes, 17)

    def test_case_58_pooled_pair_is_pending(self):
        p = by_pair("case_58")[("ad_184", "scope_241")]
        self.assertEqual(p.delivery_ids, ["delivery_698", "delivery_699"])
        self.assertEqual((p.primary.status, p.primary.value, p.qualifying_outcomes),
                         ("pending", None, None))
        self.assertFalse(p.fundable_metric)
        self.assertEqual(p.spend_usd, 615.9)      # spend is known even when outcomes are not
        self.assertEqual([x["primary_status"] for x in p.parts], ["pending", "pending"])
        # every delivery's report IDs are kept
        self.assertEqual(len(p.report_ids), 4)

    def test_case_36_per_ad_terms_from_question(self):
        self.assertEqual(extract_per_ad_values(shared_dataset().request("case_36").question),
                         {"ad_09": 22, "ad_11": 25})
        m = by_pair("case_36")
        self.assertEqual(m[("ad_09", "scope_1379")].primary.value, 4819.36)  # 22 x 280 - 1340.64
        self.assertEqual(m[("ad_11", "scope_1379")].primary.value, 4259.36)  # 25 x 224 - 1340.64
        self.assertEqual(m[("ad_09", "scope_1379")].primary.reason,
                         "value terms: question per-ad terms")

    def test_extract_per_ad_values_formats(self):
        self.assertEqual(extract_per_ad_values(
            "terms are $18 per qualifying unit for ad_123 and $25 for ad_124."),
            {"ad_123": 18, "ad_124": 25})
        self.assertEqual(extract_per_ad_values("$7.50 per qualifying unit for ad_1"), {"ad_1": 7.5})
        self.assertEqual(extract_per_ad_values("Use the signed contribution terms for each ad."), {})

    def test_planning_deck_row_is_a_claim_never_primary(self):
        p = by_pair("case_37")[("ad_97", "scope_655")]
        claims = {c["report_id"]: c for c in p.claims}
        c = claims["outcome-report_2773"]
        self.assertEqual((c["rule"], c["count"], c["status"]), ("planning_attribution", 154, "unavailable"))
        self.assertNotIn("outcome-report_2773", p.report_ids)
        self.assertEqual(p.qualifying_outcomes, 88)
        for c in p.claims:
            self.assertEqual(set(c), {"report_id", "delivery_id", "event", "stage", "count",
                                      "rule", "status"})


class SyntheticPoolTest(unittest.TestCase):
    """Paths the real data never reaches."""

    req = shared_dataset().request("case_01")   # cost_per_outcome, <= 10

    def out(self, did, count, definition=None):
        r = {"report_id": f"o-{did}", "delivery_id": did, "event": "e", "stage": "outcome",
             "count": count, "reported_on": "2026-06-01", "settles_on": None,
             "measurement_definition": definition}
        return gate_outcome_row(r, [], "2026-06-05")

    def sec(self, did, num, den):
        return gate_secondary_row({"report_id": f"s-{did}", "delivery_id": did, "metric": "m",
                                   "numerator": num, "denominator": den, "window_days": 7,
                                   "reported_on": "2026-06-01", "settles_on": None})

    def pair(self, prim, sec, spends=(50.0, 30.0), req=None, value=None, incentive=0):
        rows = [{"delivery_id": f"d{i}", "spend_usd": s} for i, s in enumerate(spends)]
        return _pair(req or self.req, "scope_x", "ad_x", True, rows, prim, sec, {},
                     value, incentive, "test")

    def test_mixed_pool_is_pending(self):
        p = self.pair({"d0": self.out("d0", 10), "d1": self.out("d1", None)},
                      {"d0": self.sec("d0", 1, 20), "d1": self.sec("d1", 1, 20)})
        self.assertTrue(p.mixed)
        self.assertEqual((p.primary.status, p.primary.value, p.qualifying_outcomes),
                         ("pending", None, None))
        self.assertIn("R21", p.primary.reason)
        # the settled part stays in the trace only
        self.assertEqual(p.parts[0]["outcomes"], 10)
        self.assertFalse(p.fundable_metric)
        # secondary pools normally: 2 / 40 = 5%
        self.assertEqual((p.secondary.value, p.secondary.meets_limit), (5.0, True))

    def test_settled_pool_sums(self):
        p = self.pair({"d0": self.out("d0", 6), "d1": self.out("d1", 4)},
                      {"d0": self.sec("d0", 1, 20), "d1": self.sec("d1", 3, 20)})
        self.assertEqual((p.spend_usd, p.qualifying_outcomes, p.primary.value), (80.0, 10, 8.0))
        self.assertEqual((p.secondary.numerator, p.secondary.denominator, p.secondary.value),
                         (4, 40, 10.0))
        self.assertIs(p.secondary.meets_limit, True)             # equal passes
        self.assertTrue(p.fundable_metric)
        self.assertEqual(p.report_ids, ["o-d0", "s-d0", "o-d1", "s-d1"])

    def test_zero_outcomes_and_missing_reports(self):
        p = self.pair({"d0": self.out("d0", 0)}, {"d0": self.sec("d0", 0, 0)}, spends=(10.0,))
        self.assertEqual((p.primary.status, p.primary.value, p.primary.reason),
                         ("unavailable", None, "zero outcomes"))
        self.assertEqual((p.secondary.status, p.secondary.reason, p.secondary.meets_limit),
                         ("unavailable", "zero denominator", None))
        p = self.pair({}, {}, spends=(10.0,))
        self.assertEqual((p.primary.reason, p.secondary.reason),
                         ("no outcome report", "no secondary report"))

    def test_partial_window_keeps_value_but_no_limit_verdict(self):
        p = self.pair({"d0": self.out("d0", 5, "Orders. The final day is incomplete.")},
                      {"d0": self.sec("d0", 1, 50)}, spends=(40.0,))
        self.assertEqual((p.primary.status, p.primary.value, p.qualifying_outcomes),
                         ("partial_window", 8.0, 5))
        self.assertFalse(p.fundable_metric)
        sd = gate_secondary_row({"report_id": "s", "delivery_id": "d0",
                                 "metric": "seven_day_x_rate", "numerator": 1, "denominator": 50,
                                 "window_days": 3, "reported_on": "2026-06-01", "settles_on": None})
        p = self.pair({"d0": self.out("d0", 5)}, {"d0": sd}, spends=(40.0,))
        self.assertEqual((p.secondary.status, p.secondary.value, p.secondary.meets_limit),
                         ("partial_window", 2.0, None))

    def test_unavailable_beats_partial_and_pending_beats_all(self):
        self.assertEqual(pool_status(["confirmed", "partial_window"]), "partial_window")
        self.assertEqual(pool_status(["partial_window", "unavailable"]), "unavailable")
        self.assertEqual(pool_status(["unavailable", "pending", "confirmed"]), "pending")
        self.assertEqual(pool_status([]), "unavailable")

    def test_primary_formulas(self):
        self.assertEqual(primary_value("cost_per_outcome", 20, 3, "a", None, 0), (6.67, ""))
        self.assertEqual(primary_value("net_value", 58, 19, "a", 26, 0), (436, ""))
        self.assertEqual(primary_value("net_value", 100, 10, "a", 30, 2.5), (175, ""))   # incentive
        self.assertEqual(primary_value("net_value", 100, 10, "a", {"a": 22}, 0), (120, ""))
        self.assertEqual(primary_value("net_value", 100, 10, "b", {"a": 22}, 0),
                         (None, "no value terms for this ad"))
        self.assertEqual(primary_value("max_confirmed_outcomes", 100, 17, "a", None, 0), (17, ""))
        with self.assertRaises(ValueError):
            primary_value("roas", 1, 1, "a", None, 0)

    def test_limit_operators(self):
        self.assertTrue(limit_check(10.0, "<=", 10))
        self.assertFalse(limit_check(10.01, "<=", 10))
        self.assertTrue(limit_check(80.0, ">=", 80))
        self.assertFalse(limit_check(79.9, ">=", 80))
        with self.assertRaises(ValueError):
            limit_check(1, "<", 2)


class SampleRegressionTest(unittest.TestCase):
    def test_all_sample_decision_metrics(self):
        ds = shared_dataset()
        expected = sample_metrics()
        self.assertEqual(sum(len(v) for v in expected.values()), SAMPLE_OBJECTS)
        lines = [f"\n  {'case':9} {'objective':24} {'match':>7} {'ours':>5} {'inelig':>6}"]
        exact, mismatches = 0, []
        for case_id, objs in expected.items():
            req = ds.request(case_id)
            ours = {(m.ad_id, m.scope_id): m for m in compute_case_metrics(ds, req)}
            n = 0
            for o in objs:
                key = (o["ad_variant_id"], o["scope"]["scope_id"])
                m = ours.get(key)
                diffs = ["pair not computed"] if m is None else compare(o, m)
                if diffs:
                    mismatches.append((case_id, key, diffs))
                else:
                    n += 1
            exact += n
            # samples list exactly the eligible pairs; ineligible ones stay in the trace
            self.assertEqual({k for k, m in ours.items() if m.eligible},
                             {(o["ad_variant_id"], o["scope"]["scope_id"]) for o in objs}, case_id)
            inelig = sum(1 for m in ours.values() if not m.eligible)
            lines.append(f"  {case_id:9} {req.objective:24} {n:>3}/{len(objs):<3} "
                         f"{len(ours):>5} {inelig:>6}")
        lines.append(f"  exact matches: {exact}/{SAMPLE_OBJECTS}")
        for case_id, key, diffs in mismatches:
            lines.append(f"  MISMATCH {case_id} {key}: {'; '.join(diffs)}")
        print("\n".join(lines))
        self.assertEqual(exact, SAMPLE_EXACT_MATCHES)
        self.assertEqual(mismatches, [])


class SweepTest(unittest.TestCase):
    def test_sweep_all_537_requests(self):
        ds = shared_dataset()
        prim, sec, reasons, claims = Counter(), Counter(), Counter(), Counter()
        pairs = multi = mixed = fundable = 0
        errors = []
        for req in ds.sample_requests + ds.requests:
            try:
                ms = compute_case_metrics(ds, req)
            except Exception as e:  # pragma: no cover - reported below
                errors.append((req.case_id, repr(e)))
                continue
            for m in ms:
                pairs += 1
                multi += len(m.delivery_ids) > 1
                mixed += m.mixed
                fundable += m.fundable_metric
                prim[(m.primary.name, m.primary.status)] += 1
                sec[m.secondary.status] += 1
                if m.primary.status != "confirmed":
                    reasons[m.primary.reason] += 1
                    self.assertTrue(m.primary.reason, (req.case_id, m.ad_id, m.scope_id))
                    self.assertIsNone(m.primary.value if m.primary.status != "partial_window" else None)
                if m.secondary.status != "confirmed":
                    self.assertTrue(m.secondary.reason)
                    self.assertIsNone(m.secondary.meets_limit)
                if m.fundable_metric:   # metric-level only: eligibility is checked by the rules
                    self.assertEqual((m.primary.status, m.secondary.meets_limit), ("confirmed", True))
                claims.update(c["rule"] for c in m.claims
                              if c["rule"] in ("planning_attribution", "proxy_count"))
        print(f"\n  metrics sweep: {pairs} pairs, {multi} multi-delivery, {mixed} mixed, "
              f"{fundable} fundable_metric; primary {dict(prim)}; secondary {dict(sec)}")
        self.assertEqual(errors, [])
        self.assertEqual(pairs, SWEEP_PAIRS)
        self.assertEqual(multi, SWEEP_MULTI_DELIVERY)
        self.assertEqual(mixed, SWEEP_MIXED)
        self.assertEqual(fundable, SWEEP_FUNDABLE_METRIC)
        self.assertEqual(dict(prim), SWEEP_PRIMARY)
        self.assertEqual(dict(reasons), SWEEP_PRIMARY_REASONS)
        self.assertEqual(dict(sec), SWEEP_SECONDARY)
        self.assertEqual(dict(claims), SWEEP_CLAIM_RULES)


class SignedReservationTest(unittest.TestCase):
    """net_value terms from the selected ad_limits row (contribution_usd),
    stated before the per-order incentive; the request incentive applies."""

    @classmethod
    def setUpClass(cls):
        cls.ds = shared_dataset()
        cls.reqs = {r.case_id: r for r in cls.ds.requests}

    def metrics(self, case_id):
        return {(p.scope_id, p.ad_id): p for p in compute_case_metrics(self.ds, self.reqs[case_id])}

    def test_case_59_by_hand(self):
        m = self.metrics("case_59")
        a, b = m[("scope_340", "ad_101")], m[("scope_340", "ad_102")]
        # (9.20 - 0.55) * 160 - 1024.20 and (6.30 - 0.55) * 220 - 1024.20
        self.assertEqual((a.spend_usd, a.qualifying_outcomes, a.primary.value), (1024.2, 160, 359.8))
        self.assertEqual((b.qualifying_outcomes, b.primary.value), (220, 240.8))
        self.assertEqual(a.primary.status, "confirmed")
        self.assertEqual(a.primary.reason, "value terms: ad_limits contribution")
        c = m[("scope_341", "ad_102")]          # ineligible scope, no limit row
        self.assertEqual((c.primary.status, c.primary.value), ("unavailable", None))
        self.assertEqual(c.primary.reason, "no ad_limits contribution for this (scope, ad)")

    def test_case_470_both_negative(self):
        m = self.metrics("case_470")
        # (5.85 - 0.60) * 144 - 988.47 and (7.10 - 0.60) * 108 - 988.47
        self.assertEqual(m[("scope_564", "ad_101")].primary.value, -232.47)
        self.assertEqual(m[("scope_564", "ad_102")].primary.value, -286.47)

    def test_all_ten_resolve(self):
        resolved, pairs, rows = 0, 0, []
        for cid in SIGNED_RESERVATION_CASES:
            elig = [p for p in self.metrics(cid).values() if p.eligible]
            ok = [p for p in elig if p.primary.status == "confirmed"
                  and p.primary.reason == "value terms: ad_limits contribution"]
            pairs += len(ok)
            resolved += len(ok) == len(elig) > 0
            rows.append(f"  {cid:9} " + "  ".join(f"{p.ad_id}={p.primary.value}" for p in elig))
        print("\n  signed reservation net_value:\n" + "\n".join(rows))
        self.assertEqual(resolved, SIGNED_RESERVATION_RESOLVED)
        self.assertEqual(pairs, SIGNED_RESERVATION_PAIRS)

    def test_request_columns_and_question_terms_win(self):
        # case_12 (CSV value) and case_36 (question per-ad terms) keep their source
        req = next(r for r in self.ds.sample_requests + self.ds.requests if r.case_id == "case_36")
        self.assertEqual(value_terms(req, {("s", "ad_x"): 1.0})[2], "question per-ad terms")
        req = next(r for r in self.ds.sample_requests + self.ds.requests if r.case_id == "case_12")
        self.assertEqual(value_terms(req, {("s", "ad_x"): 1.0})[2], "request columns")


if __name__ == "__main__":
    unittest.main()
