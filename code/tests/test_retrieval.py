import unittest

from agent.loader import shared_dataset
from collections import Counter

from agent.retrieval import (get_ab_tests, get_ad_limit_rows, get_ads, get_case_scopes,
                             get_deliveries, get_deliveries_by_id, get_outcomes,
                             get_peer_benchmarks, get_reference_evidence, get_secondary,
                             get_video_segments, latest_by_key)
from agent.extract import extract_reference_delivery_ids
from agent.rules import classify

PREFIX = {
    "case_scopes": "scope_", "delivery_report": "delivery_", "outcome_reports": "outcome-report_",
    "secondary_reports": "secondary-report_", "ad_limits": "ad-limit_", "ab_tests": "ab-test_",
    "video_segment_metrics": "video-segment_", "ads": "ad_",
}


class LatestByKeyTest(unittest.TestCase):
    rows = [
        {"k": "a", "reported_on": "2026-01-01", "v": 1},
        {"k": "a", "reported_on": "2026-01-05", "v": 2},
        {"k": "a", "reported_on": "2026-01-09", "v": 3},   # after as_of
        {"k": "b", "reported_on": "2026-01-03", "v": 4},
    ]

    def test_latest_on_or_before_as_of_wins(self):
        win, sup, after = latest_by_key(self.rows, lambda r: r["k"], "2026-01-05")
        self.assertEqual(sorted(r["v"] for r in win), [2, 4])
        self.assertEqual([r["v"] for r in sup], [1])
        self.assertEqual(after, 1)

    def test_as_of_is_inclusive(self):
        win, _, _ = latest_by_key(self.rows, lambda r: r["k"], "2026-01-09")
        self.assertIn(3, [r["v"] for r in win])

    def test_same_date_restatement_is_ambiguous(self):
        rows = self.rows[:2] + [{"k": "a", "reported_on": "2026-01-05", "v": 9}]
        with self.assertRaises(ValueError):
            latest_by_key(rows, lambda r: r["k"], "2026-01-05")


class RetrievalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ds = shared_dataset()

    def test_case_01_chain(self):
        req = self.ds.request("case_01")
        scopes = get_case_scopes(self.ds, "case_01")
        self.assertEqual(scopes.source_ids, ["scope_110", "scope_29"])
        dl = get_deliveries(self.ds, scopes.source_ids, req.as_of, campaign_id=req.campaign_id)
        self.assertEqual(dl.source_ids, ["delivery_01", "delivery_02", "delivery_03", "delivery_04"])
        self.assertTrue(all(r["ad_source"] == "campaign" for r in dl.rows))
        ab = get_ab_tests(self.ds, dl.source_ids, req.as_of)
        self.assertEqual(ab.source_ids, ["ab-test_01"])
        self.assertEqual({r["arm_id"] for r in ab.rows}, {"arm_01", "arm_02"})
        vs = get_video_segments(self.ds, dl.source_ids, req.as_of)
        self.assertTrue(vs.source_ids)
        self.assertEqual(vs.rows, sorted(vs.rows, key=lambda r: (r["delivery_id"], r["segment_start_ms"])))

    def test_case_58_pair_is_pending_at_cutoff(self):
        """R21: scope_241 / ad_184 deliveries are both pending at as_of 2026-08-28;
        their settled restatements (2026-09-01) must not leak in."""
        req = self.ds.request("case_58")
        ids = ["delivery_698", "delivery_699"]
        oc = get_outcomes(self.ds, ids, req.as_of, event=req.success_event, stage="outcome")
        self.assertEqual(len(oc.rows), 2)
        self.assertTrue(all(r["count"] is None for r in oc.rows))
        self.assertEqual(oc.filtered_out["after_as_of"], 2)
        later = get_outcomes(self.ds, ids, "2026-09-01", event=req.success_event, stage="outcome")
        self.assertEqual(sorted(r["count"] for r in later.rows), [17, 48])
        self.assertEqual(later.filtered_out["superseded"], 2)
        self.assertEqual(len(later.superseded), 2)

    def test_eligible_only_counts_ineligible(self):
        all_scopes = get_case_scopes(self.ds, "case_02")
        elig = get_case_scopes(self.ds, "case_02", eligible_only=True)
        self.assertEqual(elig.filtered_out["ineligible"], len(all_scopes) - len(elig))
        self.assertIn("scope_35", all_scopes.source_ids)       # Chicago, ineligible (case_02)
        self.assertNotIn("scope_35", elig.source_ids)

    def test_peer_benchmarks_only_peer_ads(self):
        req = self.ds.request("case_01")
        pb = get_peer_benchmarks(self.ds, req.campaign_id, req.as_of)
        self.assertTrue(pb["ads"].rows)
        self.assertTrue(all(a["ad_source"] == "peer" for a in pb["ads"].rows))
        self.assertTrue(all(s["case_id"] is None for s in pb["scopes"].rows))

    def test_ads_filters(self):
        self.assertEqual(get_ads(self.ds, []).rows, [])
        peer = get_ads(self.ds, source="peer")
        camp = get_ads(self.ds, source="campaign")
        self.assertEqual(len(peer) + len(camp), len(get_ads(self.ds)))

    def test_every_case_respects_cutoff_and_id_prefixes(self):
        """Sweep all 537 requests: nothing dated after as_of, one row per
        restatement key, raw primary keys with the right prefixes."""
        for req in self.ds.requests + self.ds.sample_requests:
            scopes = get_case_scopes(self.ds, req.case_id)
            self.assertTrue(scopes.rows, req.case_id)
            dl = get_deliveries(self.ds, scopes.source_ids, req.as_of, campaign_id=req.campaign_id)
            ids = dl.source_ids
            results = [scopes, dl,
                       get_outcomes(self.ds, ids, req.as_of),
                       get_secondary(self.ds, ids, req.as_of),
                       get_ad_limit_rows(self.ds, scopes.source_ids, req.as_of),
                       get_ab_tests(self.ds, ids, req.as_of),
                       get_video_segments(self.ds, ids, req.as_of)]
            for res in results:
                for sid in res.source_ids:
                    self.assertTrue(sid.startswith(PREFIX[res.table]), (req.case_id, sid))
                for row in res.rows:
                    for col in ("reported_on", "delivery_date"):
                        if col in row:
                            self.assertLessEqual(row[col], req.as_of, (req.case_id, res.table))
            oc = results[2]
            keys = [(r["delivery_id"], r["event"]) for r in oc.rows]
            self.assertEqual(len(keys), len(set(keys)), req.case_id)
            sc = results[3]
            keys = [(r["delivery_id"], r["metric"]) for r in sc.rows]
            self.assertEqual(len(keys), len(set(keys)), req.case_id)

    def _check(self, req, results):
        for res in results:
            for sid in res.source_ids:
                self.assertTrue(sid.startswith(PREFIX[res.table]), (req.case_id, res.table, sid))
            for row in res.rows:
                for col in ("reported_on", "delivery_date"):
                    if col in row:
                        self.assertLessEqual(row[col], req.as_of, (req.case_id, res.table))

    def test_every_case_peer_and_reference_lookups(self):
        """Sweep all 537 requests through get_peer_benchmarks and the
        reference-delivery lookup. An ambiguous same-date restatement raises
        in latest_by_key (with both rows in the message) and fails this test:
        it is reported, never silenced."""
        stats = Counter()
        for req in self.ds.requests + self.ds.sample_requests:
            try:
                pb = get_peer_benchmarks(self.ds, req.campaign_id, req.as_of)
                ref_ids = extract_reference_delivery_ids(req.question)
                ref = get_reference_evidence(self.ds, ref_ids, req.as_of, req.case_id)
            except ValueError as e:
                self.fail(f"{req.case_id}: {e}")
            self._check(req, pb.values())
            self._check(req, ref.values())
            stats["peer_deliveries"] += len(pb["deliveries"])
            if ref_ids:
                stats["with_reference"] += 1
                self.assertEqual(ref["deliveries"].filtered_out["unknown_id"], 0, req.case_id)
                self.assertEqual(ref["deliveries"].source_ids, ref_ids, req.case_id)
                self.assertTrue(ref["outcomes"].rows, req.case_id)
        self.assertEqual(stats["with_reference"], 57)
        print(f"\n  peer+reference sweep: 537 requests, {stats['with_reference']} with a "
              f"reference delivery, {stats['peer_deliveries']} peer delivery rows; no "
              f"ambiguous restatements")

class ReferenceDeliveryTest(unittest.TestCase):
    """benchmark_validity questions name a reference extract by delivery ID."""

    @classmethod
    def setUpClass(cls):
        cls.ds = shared_dataset()

    def test_named_ids_exist_and_count(self):
        named = {r.case_id: extract_reference_delivery_ids(r.question) for r in self.ds.requests}
        named = {c: ids for c, ids in named.items() if ids}
        types = Counter(classify(self.ds.request(c).question).type for c in named)
        print(f"\n  scored questions naming a delivery ID: {len(named)} {dict(types)}")
        self.assertEqual(len(named), 57)
        self.assertEqual(types, Counter(benchmark_validity=57))
        self.assertTrue(all(len(ids) == 1 for ids in named.values()))
        ids = sorted({i for v in named.values() for i in v})
        found = self.ds.query("delivery_report", "SELECT delivery_id FROM delivery_report "
                              f"WHERE delivery_id IN ({','.join('?' * len(ids))})", ids)
        self.assertEqual(sorted(r["delivery_id"] for r in found), ids)
        self.assertFalse(any(extract_reference_delivery_ids(r.question)
                             for r in self.ds.sample_requests))

    def test_reference_kinds(self):
        kinds = Counter()
        for r in self.ds.requests:
            ids = extract_reference_delivery_ids(r.question)
            if ids:
                kinds[get_deliveries_by_id(self.ds, ids, r.as_of, r.case_id).rows[0]["reference_kind"]] += 1
        self.assertEqual(kinds, Counter(client=40, peer=17))

    def test_extract(self):
        q = "Use delivery_1963 as the reference; compare delivery_12 and delivery_1963."
        self.assertEqual(extract_reference_delivery_ids(q), ["delivery_1963", "delivery_12"])
        self.assertEqual(extract_reference_delivery_ids("no ids, xdelivery_1"), [])

    def _ref(self, case_id):
        req = self.ds.request(case_id)
        ids = extract_reference_delivery_ids(req.question)
        return req, ids, get_reference_evidence(self.ds, ids, req.as_of, case_id)

    def test_case_46_client_reference_in_ineligible_scope(self):
        req, ids, ev = self._ref("case_46")
        self.assertEqual(ids, ["delivery_1963"])
        row = ev["deliveries"].rows[0]
        self.assertEqual(row["reference_kind"], "client")
        self.assertEqual((row["ad_id"], row["ad_source"], row["ad_campaign_id"]),
                         ("ad_58", "campaign", req.campaign_id))
        self.assertEqual(row["scope"]["scope_id"], "scope_1081")
        self.assertEqual(row["scope"]["eligible"], 0)
        self.assertEqual(ev["scopes"].source_ids, ["scope_1081"])
        self.assertTrue(ev["outcomes"].rows)

    def test_case_57_client_reference(self):
        req, ids, ev = self._ref("case_57")
        self.assertEqual(ids, ["delivery_1967"])
        row = ev["deliveries"].rows[0]
        self.assertEqual(row["reference_kind"], "client")
        self.assertEqual((row["scope_id"], row["ad_id"]), ("scope_1084", "ad_28"))

    def test_case_68_peer_reference_in_caseless_scope(self):
        req, ids, ev = self._ref("case_68")
        self.assertEqual(ids, ["delivery_1977"])
        row = ev["deliveries"].rows[0]
        self.assertEqual(row["reference_kind"], "peer")
        self.assertEqual((row["scope_id"], row["ad_id"], row["ad_source"]),
                         ("scope_1091", "ad_95", "peer"))
        self.assertIsNone(row["scope"]["case_id"])
        self.assertEqual(len(ev["outcomes"].rows), 2)

    def test_cutoff_and_unknown_ids(self):
        # delivery_1977 is dated 2026-09-16; a cutoff the day before drops it.
        res = get_deliveries_by_id(self.ds, ["delivery_1977", "delivery_999999"], "2026-09-15")
        self.assertEqual(res.rows, [])
        self.assertEqual(res.filtered_out, {"after_as_of": 1, "unknown_id": 1})
        self.assertEqual(get_deliveries_by_id(self.ds, [], "2026-12-31").rows, [])

    def test_kind_rules(self):
        from agent.retrieval import reference_kind
        self.assertEqual(reference_kind({"ad_source": "peer", "scope": {"case_id": "case_1"}}, "case_1"), "peer")
        self.assertEqual(reference_kind({"ad_source": "campaign", "scope": {"case_id": None}}, "case_1"), "archive")
        self.assertEqual(reference_kind({"ad_source": "campaign", "scope": {"case_id": "case_2"}}, "case_1"), "other_case")


class TraceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ds = shared_dataset()

    def test_trace_entry(self):
        req = self.ds.request("case_58")
        oc = get_outcomes(self.ds, ["delivery_698", "delivery_699"], req.as_of)
        t = oc.trace("get_outcomes", delivery_ids=["delivery_698", "delivery_699"], as_of=req.as_of)
        self.assertEqual(t["row_ids_returned"], oc.source_ids)
        self.assertIn("after_as_of", t["filtered_out"])


if __name__ == "__main__":
    unittest.main()
