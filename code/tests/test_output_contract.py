"""output.csv contract (problem statement, dataset/output_json.md) on a fresh
--llm off run of the 500 scored requests, written by the real writer and read
back. The same checks run on the root output.csv when it exists.

Eligibility and ad source are re-checked with direct SQL, not through the
allocator."""
import csv
import json
import tempfile
import unittest
from pathlib import Path

from agent.builders import COLUMNS
from agent.creative_baseline import BaselineCreativeProvider
from agent.loader import DATASET_DIR, REPO_ROOT, shared_dataset
from agent.pipeline import run_case
from agent.writer import JSON_COLUMNS, write_csv

EXPECTED_HEADER = ("case_id,allocations_json,unallocated_budget_usd,decision_metrics_json,"
                   "creative_recommendations_json,comparisons_json,evidence_refs_json,rationale")


def check_file(tc: unittest.TestCase, path: Path) -> None:
    ds = shared_dataset()
    raw = path.read_bytes()
    tc.assertNotIn(b"\r", raw, "LF line endings only")
    raw.decode("utf-8")
    tc.assertEqual(raw.split(b"\n", 1)[0].decode("utf-8"), EXPECTED_HEADER)
    with path.open(encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    with (DATASET_DIR / "marketing_requests.csv").open(encoding="utf-8", newline="") as fh:
        expected_ids = [r["case_id"] for r in csv.DictReader(fh)]
    ids = [r["case_id"] for r in rows]
    tc.assertEqual(len(rows), 500)
    tc.assertEqual(len(set(ids)), 500)
    tc.assertEqual(set(ids), set(expected_ids))

    scopes = {r["scope_id"]: r for r in ds.query(
        "case_scopes", "SELECT scope_id, case_id, eligible FROM case_scopes")}
    ads = {r["ad_id"]: r for r in ds.query("ads", "SELECT ad_id, campaign_id, ad_source FROM ads")}
    for row in rows:
        cid, req = row["case_id"], ds.request(row["case_id"])
        tc.assertEqual(list(row), list(COLUMNS))
        for col in JSON_COLUMNS:
            value = json.loads(row[col])
            tc.assertIsInstance(value, list, (cid, col))
            tc.assertTrue(all(isinstance(o, dict) for o in value), (cid, col))
            tc.assertEqual(row[col], json.dumps(value, separators=(",", ":"), ensure_ascii=False),
                           (cid, col, "compact JSON"))
        allocs = json.loads(row["allocations_json"])
        unalloc = float(row["unallocated_budget_usd"])
        tc.assertTrue(unalloc.is_integer(), cid)
        total = 0
        for a in allocs:
            tc.assertEqual(set(a), {"ad_variant_id", "scope", "allocation_usd"}, cid)
            amt = a["allocation_usd"]
            tc.assertIsInstance(amt, int, cid)
            tc.assertGreater(amt, 0, cid)
            total += amt
            s = scopes[a["scope"]["scope_id"]]
            tc.assertEqual(s["case_id"], cid, (cid, "scope of another case"))
            tc.assertEqual(s["eligible"], 1, (cid, "ineligible scope funded"))
            ad = ads[a["ad_variant_id"]]
            tc.assertEqual(ad["ad_source"], "campaign", (cid, "peer ad funded"))
            tc.assertEqual(ad["campaign_id"], req.campaign_id, (cid, "other campaign's ad"))
        tc.assertAlmostEqual(total + unalloc, float(req.budget_usd), places=9, msg=cid)
        tc.assertGreaterEqual(unalloc, 0, cid)
        for m in json.loads(row["decision_metrics_json"]):
            for part in ("primary", "secondary"):
                tc.assertTrue({"name", "value", "unit", "status"} <= set(m[part]), cid)
            tc.assertTrue({"operator", "limit", "meets_limit"} <= set(m["secondary"]), cid)
        for e in json.loads(row["evidence_refs_json"]):
            tc.assertEqual(set(e), {"source_id", "detail"}, cid)
        tc.assertTrue(row["rationale"].strip(), cid)


class OutputContractTest(unittest.TestCase):
    def test_fresh_run(self):
        ds = shared_dataset()
        prov = BaselineCreativeProvider.from_dataset(ds)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "output.csv"
            n = write_csv(path, (run_case(ds, r, prov).row for r in ds.requests))
            self.assertEqual(n, 500)
            check_file(self, path)

    def test_root_output_csv(self):
        path = REPO_ROOT / "output.csv"
        if not path.exists():
            self.skipTest("root output.csv not generated yet (python3 code/main.py --llm off)")
        check_file(self, path)


if __name__ == "__main__":
    unittest.main()
