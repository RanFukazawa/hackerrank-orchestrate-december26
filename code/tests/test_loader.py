import os
import sqlite3
import unittest

from agent.loader import (DATASET_DIR, DB_NAMES, Dataset, Request, connect_ro,
                          parse_brief, shared_dataset)


class LoaderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ds = shared_dataset()

    def test_opens_every_sqlite_file_in_dataset(self):
        on_disk = sorted(p.stem for p in DATASET_DIR.glob("*.sqlite"))
        self.assertEqual(sorted(DB_NAMES), on_disk)
        self.assertEqual(len(self.ds.dbs), 8)
        for name, conn in self.ds.dbs.items():
            self.assertTrue(conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0] > 0, name)

    def test_connections_are_read_only(self):
        for name, conn in self.ds.dbs.items():
            with self.assertRaises(sqlite3.OperationalError, msg=name):
                conn.execute("CREATE TABLE _probe (x INTEGER)")
            with self.assertRaises(sqlite3.OperationalError, msg=name):
                conn.execute(f"DELETE FROM {name} WHERE 0")

    def test_connect_ro_without_query_only_still_refuses_writes(self):
        conn = connect_ro(DATASET_DIR / "ads.sqlite")
        conn.execute("PRAGMA query_only = OFF")  # mode=ro must still hold
        with self.assertRaises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE _probe (x INTEGER)")
        conn.close()

    def test_loading_does_not_touch_dataset(self):
        before = {p: p.stat().st_mtime_ns for p in DATASET_DIR.rglob("*") if p.is_file()}
        with Dataset() as ds:
            ds.query("ads", "SELECT count(*) AS n FROM ads")
        after = {p: p.stat().st_mtime_ns for p in DATASET_DIR.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        self.assertFalse(any(p.name.endswith(("-journal", "-wal", "-shm"))
                             for p in DATASET_DIR.glob("*")))

    def test_request_counts_and_unique_ids(self):
        self.assertEqual(len(self.ds.requests), 500)
        self.assertEqual(len(self.ds.sample_requests), 37)
        ids = [r.case_id for r in self.ds.requests + self.ds.sample_requests]
        self.assertEqual(len(ids), len(set(ids)))

    def test_request_field_parsing(self):
        r = self.ds.request("case_36")
        self.assertEqual(r.campaign_id, "campaign_02")
        self.assertEqual(r.budget_usd, 125)
        self.assertIsInstance(r.budget_usd, int)
        self.assertEqual(r.objective, "net_value")
        self.assertIsNone(r.outcome_value_usd)
        self.assertEqual((r.secondary_operator, r.secondary_limit_pct), ("<=", 6))
        # sample budgets are written as "160.0" and must come back whole
        self.assertTrue(all(isinstance(s.budget_usd, int) for s in self.ds.sample_requests))
        row = dict(r.raw, incentive_cost_usd="0.70")
        self.assertEqual(Request.from_row(row).incentive_cost_usd, 0.7)
        for req in self.ds.requests + self.ds.sample_requests:
            self.assertRegex(req.as_of, r"^\d{4}-\d{2}-\d{2}$")
            self.assertLessEqual(req.as_of, req.decision_deadline)
            self.assertIn(req.secondary_operator, ("<=", ">="))
            self.assertIn(req.objective, ("cost_per_outcome", "net_value", "max_confirmed_outcomes"))

    def test_every_campaign_has_a_parsed_brief(self):
        self.assertEqual(len(self.ds.briefs), 30)
        campaigns = {r.campaign_id for r in self.ds.requests + self.ds.sample_requests}
        self.assertLessEqual(campaigns, set(self.ds.briefs))
        for b in self.ds.briefs.values():
            self.assertTrue(b.primary_metric and b.qualifying_outcome and b.about, b.slug)
            self.assertGreater(b.total_budget_usd, 0, b.slug)
            self.assertLess(b.testing_allowance_usd, b.total_budget_usd, b.slug)
            self.assertIsNotNone(b.deadline_days, b.slug)

    def test_brief_values(self):
        amazon = self.ds.brief("campaign_18")
        self.assertEqual((amazon.brand, amazon.slug), ("Amazon", "amazon"))
        self.assertEqual((amazon.total_budget_usd, amazon.testing_allowance_usd), (640, 320))
        self.assertEqual(amazon.deadline_days, 4)
        self.assertTrue(amazon.primary_metric.startswith("Cost per fulfilled first grocery order"))
        self.assertEqual(self.ds.brief("campaign_04").deadline_days, 2)      # "48 hours"
        self.assertEqual(self.ds.brief("campaign_01").deadline_days, 3)      # "72 hours"

    def test_parse_brief_rejects_missing_fields(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "broken.md"
            p.write_text("# X · Y\n\n- **Campaign ID** `campaign_99`\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                parse_brief(p)

    def test_media_paths_resolve(self):
        missing = []
        for ad in self.ds.query("ads", "SELECT ad_id, media_path FROM ads WHERE media_path != ''"):
            for rel in ad["media_path"].splitlines():
                if rel.strip() and not self.ds.media_path(rel.strip()).exists():
                    missing.append((ad["ad_id"], rel))
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
