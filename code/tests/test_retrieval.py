import unittest

from agent.loader import shared_dataset
from agent.retrieval import (get_ab_tests, get_ad_limit_rows, get_ads, get_case_scopes,
                             get_deliveries, get_outcomes, get_peer_benchmarks,
                             get_secondary, get_video_segments, latest_by_key)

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

    def test_trace_entry(self):
        req = self.ds.request("case_58")
        oc = get_outcomes(self.ds, ["delivery_698", "delivery_699"], req.as_of)
        t = oc.trace("get_outcomes", delivery_ids=["delivery_698", "delivery_699"], as_of=req.as_of)
        self.assertEqual(t["row_ids_returned"], oc.source_ids)
        self.assertIn("after_as_of", t["filtered_out"])


if __name__ == "__main__":
    unittest.main()
