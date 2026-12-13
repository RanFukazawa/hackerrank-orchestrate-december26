"""Which reading the core uses (v7 fixes 3 and 4, §2.6.1): the review file,
the agree / reviewed / unreviewed rule, the limit merge, the gate effects,
the frozen VLM requirement text, the per-case trace record, and the 270/270
metric and 37/37 sample regressions with the cached LLM readings."""
import unittest

from agent import readings, vision
from agent.creative_baseline import BaselineCreativeProvider
from agent.interpret import baseline
from agent.interpret.layer import InterpretationTable, Text
from agent.limits import parse_reason, select_limit
from agent.loader import shared_dataset
from agent.measurement import PENDING, USABLE, gate_outcome_row
from agent.pipeline import run_case
from evaluation.regression import compare as compare_rows

LIMIT_TEXT = ("Signed placement clearance. Signed indivisible booking for the next flight: "
              "$80 total. The artwork must show the red mug.")
DEF_TEXT = "Signed qualifying order count after returns."


class FakeTable:
    """``entry(kind, text)`` from a function, like InterpretationTable.entry."""

    def __init__(self, fn):
        self.fn = fn

    def entry(self, kind, text):
        return self.fn(kind, text)


def entry(kind, text, llm, conflict=False, diffs=None):
    return {"item_id": Text(kind, text).item_id, "text": text, "llm": llm,
            "regex": baseline.read(kind, text), "used": "llm" if llm else "regex",
            "conflict": conflict, "diffs": diffs or ([{"field": "x", "conflict": True}]
                                                     if conflict else []),
            "fallback_reason": None if llm else "not cached"}


def limit_row(reason):
    return {"limit_id": "ad-limit_1", "scope_id": "s1", "ad_id": "ad_1", "max_spend_usd": 100,
            "remaining_capacity": None, "reported_on": "2026-01-01",
            "effective_on": "2026-01-01", "reason": reason}


class ReviewFileTest(unittest.TestCase):
    def test_parse(self):
        text = ("# Reviewed conflicts\n\n| item_id | kind | decision | note |\n|---|---|---|---|\n"
                "| `l_0123456789` | limit | regex error | the regex missed the block |\n"
                "| d_abcdef0123 | definition | Prompt fixed | v2 prompt |\n")
        r = readings.parse_review(text)
        self.assertEqual(r["l_0123456789"]["decision"], "regex error")
        self.assertEqual(r["d_abcdef0123"]["decision"], "prompt fixed")

    def test_rejects_per_case_and_unknown_decisions(self):
        with self.assertRaises(ValueError):
            readings.parse_review("| l_1 | limit | regex error | only for case_12 |\n")
        with self.assertRaises(ValueError):
            readings.parse_review("| l_1 | limit | override | use the LLM |\n")

    def test_repo_review_file_parses(self):
        self.assertTrue(readings.REVIEW_FILE.exists())
        readings.load_review()


class TableReadingsTest(unittest.TestCase):
    def llm_limit(self, **over):
        r = baseline.read_limit(LIMIT_TEXT)
        r.update(over)
        return r

    def test_agree_conflict_review(self):
        llm = self.llm_limit(block_quote_usd=90, no_capacity=True)
        # unreviewed conflict -> the regex reading
        src = readings.TableReadings(FakeTable(lambda k, t: entry(k, t, llm, conflict=True)),
                                     review={})
        sel = select_limit([limit_row(LIMIT_TEXT)], "s1", "ad_1", "2026-02-01", "2026-02-01")
        with readings.use(src):
            self.assertEqual(sel.block_quote_usd, 80)
            self.assertTrue(sel.fundable)
        log = src.take_log()
        self.assertEqual((log[0]["used"], log[0]["kind"]), ("regex", "limit"))
        self.assertIn("unreviewed conflict", log[0]["why"])
        # reviewed -> the LLM reading (block and gate)
        iid = Text("limit", LIMIT_TEXT).item_id
        src = readings.TableReadings(FakeTable(lambda k, t: entry(k, t, llm, conflict=True)),
                                     review={iid: {"kind": "limit", "decision": "regex error",
                                                   "note": ""}})
        sel = select_limit([limit_row(LIMIT_TEXT)], "s1", "ad_1", "2026-02-01", "2026-02-01")
        with readings.use(src):
            self.assertEqual(sel.block_quote_usd, 90)
            self.assertFalse(sel.fundable)
        self.assertEqual(src.take_log()[0]["used"], "llm")
        # agreeing reading -> llm, same numbers; not cached -> regex
        for llm_r, used in ((self.llm_limit(), "llm"), (None, "regex")):
            src = readings.TableReadings(FakeTable(lambda k, t: entry(k, t, llm_r)), review={})
            sel = select_limit([limit_row(LIMIT_TEXT)], "s1", "ad_1", "2026-02-01",
                               "2026-02-01")
            with readings.use(src):
                self.assertEqual(sel.block_quote_usd, 80)
            self.assertEqual(src.take_log()[0]["used"], used)

    def test_merge_keeps_regex_requirement_and_extras(self):
        regex = parse_reason(LIMIT_TEXT)
        llm = self.llm_limit(creative_requirement={"text_span": "something else",
                                                   "elements": []},
                             contribution_usd=5, block_quote_usd=None)
        m = readings.merge_limit(regex, llm)
        self.assertEqual(m["creative_requirement"], regex["creative_requirement"])
        self.assertEqual(m["contribution_usd"], 5)
        self.assertNotIn("block_quote_usd", m)
        self.assertEqual(m["status"], regex["status"])

    def test_definition_gate_effect(self):
        row = {"report_id": "r1", "delivery_id": "d1", "event": "order", "count": 7,
               "reported_on": "2026-01-01", "measurement_definition": DEF_TEXT}
        self.assertEqual(gate_outcome_row(row, [], "2026-02-01").status, "confirmed")
        llm = {"effect": PENDING, "reason_span": "after returns"}
        iid = Text("definition", DEF_TEXT).item_id
        src = readings.TableReadings(FakeTable(lambda k, t: entry(k, t, llm, conflict=True)),
                                     review={iid: {"kind": "definition",
                                                   "decision": "regex error", "note": ""}})
        with readings.use(src):
            g = gate_outcome_row(row, [], "2026-02-01")
        self.assertEqual((g.status, g.rule, g.effect), ("pending", "llm_reading", PENDING))
        self.assertIn("after returns", g.reason)
        # an agreeing reading keeps the phrase rule
        src = readings.TableReadings(FakeTable(lambda k, t: entry(
            k, t, {"effect": USABLE, "reason_span": None})), review={})
        with readings.use(src):
            g = gate_outcome_row(row, [], "2026-02-01")
        self.assertEqual((g.status, g.rule), ("confirmed", "signed_or_reconciled"))

    def test_audit_flags(self):
        from agent.audit import row_flags
        row = {"assignment_method": "Random split with disjoint subjects.",
               "changed_element": "Headline", "held_fixed": "Everything else"}
        self.assertEqual(row_flags(row), frozenset({"clean_assignment"}))
        src = readings.TableReadings(FakeTable(lambda k, t: entry(
            k, t, {"flags": ["clean_assignment"], "clean": True})), review={})
        with readings.use(src):
            self.assertEqual(row_flags(row), frozenset({"clean_assignment"}))
        self.assertEqual(src.take_log()[0]["kind"], "audit")

    def test_default_source_is_regex_and_silent(self):
        self.assertIsInstance(readings.current(), readings.RegexReadings)
        self.assertEqual(readings.current().name, "regex")
        self.assertFalse(readings.current().logging)


class FrozenVLMInputTest(unittest.TestCase):
    """v7 fix 4: VLM units stay keyed on the regex requirement text; an LLM
    limit reading (even a reviewed one that rewrites the requirement) never
    changes the VLM input."""

    def test_llm_limit_readings_never_change_vlm_units(self):
        ds = shared_dataset()
        base = BaselineCreativeProvider.from_dataset(ds)

        def units(cs):
            return {(c.hash, rid, r["text"], r["unit"]) for c in cs for rid, r in c.reqs.items()}

        regex_units = units(vision.collect_creatives(ds, base=base))

        def fake(kind, text):
            if kind != "limit":
                return None
            r = baseline.read_limit(text)
            r["creative_requirement"] = {"text_span": "Rewritten by the model.",
                                         "elements": ["anything"], "media_kind": "video",
                                         "max_video_seconds": 99}
            return entry(kind, text, r, conflict=True)

        class AllReviewed(dict):
            def get(self, k, d=None):
                return {"kind": "limit", "decision": "regex error", "note": ""}

        src = readings.TableReadings(FakeTable(fake), review=AllReviewed())
        with readings.use(src):
            llm_units = units(vision.collect_creatives(ds, base=base))
        self.assertTrue(any(x["used"] == "llm" for x in src.take_log()))
        self.assertEqual(llm_units, regex_units)
        self.assertGreater(len(regex_units), 100)


class LLMReadingsRegressionTest(unittest.TestCase):
    """Acceptance gate (§2.6.1 a): with the cached LLM readings, 270/270
    sample metric objects and 37/37 samples still pass. Skipped when no LLM
    reading is cached (a fresh checkout)."""

    @classmethod
    def setUpClass(cls):
        cls.ds = shared_dataset()
        cls.table = InterpretationTable.build(cls.ds)
        st = cls.table.stats()
        cls.n_llm = sum(s["llm"] for k, s in st.items() if k != "question")

    def setUp(self):
        if not self.n_llm:
            self.skipTest("no cached LLM limit/definition/audit readings")

    def test_270_metrics_and_37_samples(self):
        from tests.test_metrics import SAMPLE_EXACT_MATCHES, compare, sample_metrics
        from agent.metrics import compute_case_metrics
        src = readings.TableReadings(self.table)
        exact, bad = 0, []
        with readings.use(src):
            for case_id, objs in sample_metrics().items():
                ours = {(m.ad_id, m.scope_id): m
                        for m in compute_case_metrics(self.ds, self.ds.request(case_id))}
                for o in objs:
                    m = ours.get((o["ad_variant_id"], o["scope"]["scope_id"]))
                    d = ["missing"] if m is None else compare(o, m)
                    exact += not d
                    if d:
                        bad.append((case_id, d))
        self.assertTrue(any(x["used"] == "llm" for x in src.take_log()))
        self.assertEqual((exact, bad), (SAMPLE_EXACT_MATCHES, []))
        prov = BaselineCreativeProvider.from_dataset(self.ds)
        outs = [run_case(self.ds, r, prov, readings_source=src) for r in self.ds.sample_requests]
        checks = compare_rows([o.row for o in outs])
        self.assertEqual(sum(c.passed for c in checks), 37)
        self.assertEqual(sum(c.metrics_ok for c in checks), 37)
        self.assertEqual(outs[0].trace["readings"]["source"], "llm")
        self.assertTrue(any(o.trace["readings"]["llm_used"] for o in outs))


if __name__ == "__main__":
    unittest.main()
