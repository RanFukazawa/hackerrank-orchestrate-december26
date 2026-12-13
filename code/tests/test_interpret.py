"""Interpretation layer (§2.6.1): schemas, span validation, baseline adapters,
batched stages with a fake client, the {llm, regex, used, agree} table and the
conflicts report. No network."""
import json
import tempfile
import unittest
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from agent.interpret import baseline, layer
from agent.interpret.schemas import (READING_SCHEMAS, batch_schema, in_source, numbers_in,
                                     validate)
from agent.llm.batching import run_stage
from agent.llm.cache import ItemCache
from agent.llm.client import FakeClient
from agent.llm.ledger import UsageLedger
from agent.llm.quota import DailyQuota
from agent.loader import shared_dataset
from agent.measurement import definition_effect

Q = ("Commit $120 today across the two Boston ads. Require at least 9 confirmed outcomes "
     "before funding an unproven option, and keep $30 back for a test. "
     "Use delivery_77 as the reference extract.")


def q_reading(**over):
    r = {"type": "commit_today", "facets": [],
         "sub_questions": [{"id": "q1", "text": "Commit $120 today across the two Boston ads.",
                            "answer_kind": "allocation"}],
         "extra_rules": [
             {"kind": "min_outcomes", "span": "Require at least 9 confirmed outcomes",
              "args": {"min_outcomes": 9}},
             {"kind": "hold_for_test", "span": "keep $30 back for a test",
              "args": {"amount_usd": 30}},
             {"kind": "reference_delivery", "span": "Use delivery_77 as the reference extract",
              "args": {"delivery_id": "delivery_77"}}],
         "ids_mentioned": ["delivery_77"]}
    r.update(over)
    return r


class SpanTest(unittest.TestCase):
    def test_helpers(self):
        self.assertTrue(in_source("keep  $30 back", Q))
        self.assertTrue(in_source("“quoted”", 'a "quoted" b'))
        self.assertFalse(in_source("keep $31 back", Q))
        self.assertEqual(numbers_in("$1,250.50 and four days"), [1250.5, 4.0])


class QuestionValidationTest(unittest.TestCase):
    def test_good_reading(self):
        self.assertEqual(validate("question", q_reading(), Q), [])

    def test_number_not_in_span(self):
        r = q_reading()
        r["extra_rules"][0]["args"]["min_outcomes"] = 10
        self.assertTrue(any("does not appear in its span" in e for e in validate("question", r, Q)))

    def test_span_not_verbatim(self):
        r = q_reading()
        r["extra_rules"][1]["span"] = "hold back $30 for testing"
        self.assertTrue(any("not verbatim" in e for e in validate("question", r, Q)))

    def test_id_not_in_source(self):
        r = q_reading(ids_mentioned=["delivery_78"])
        self.assertTrue(any("delivery_78" in e for e in validate("question", r, Q)))
        r = q_reading()
        r["extra_rules"][2]["args"]["delivery_id"] = "delivery_7"
        self.assertTrue(validate("question", r, Q))

    def test_vocabulary_and_required_args(self):
        self.assertTrue(validate("question", q_reading(type="made_up"), Q))
        r = q_reading()
        r["extra_rules"][0]["args"] = {}
        self.assertTrue(any("without args.min_outcomes" in e for e in validate("question", r, Q)))
        self.assertTrue(validate("question", {"type": "none"}, Q))      # missing keys


class OtherValidationTest(unittest.TestCase):
    L = ("Signed placement clearance. $22 for each arm; readout setup is $6 once. Each arm must "
         "book 15 distinct eligible recipients. The shipped still must show the \"Order ahead\" "
         "line.")

    def limit(self, **over):
        r = {"status_tags": ["signed_clearance"],
             "creative_requirement": {"text_span": "The shipped still must show the \"Order ahead\" line.",
                                      "elements": ["Order ahead"], "media_kind": "image",
                                      "max_video_seconds": None},
             "test_terms": {"per_arm_usd": 22, "setup_usd": 6, "required_per_arm": 15},
             "contribution_usd": None, "block_quote_usd": None, "cap_in_text_usd": None,
             "no_capacity": False,
             "spans": [{"field": "test_terms.per_arm_usd", "span": "$22 for each arm"},
                       {"field": "test_terms.setup_usd", "span": "readout setup is $6 once"},
                       {"field": "test_terms.required_per_arm",
                        "span": "must book 15 distinct"}], "notes": []}
        r.update(over)
        return r

    def test_limit(self):
        self.assertEqual(validate("limit", self.limit(), self.L), [])
        r = self.limit()
        r["spans"] = r["spans"][1:]
        self.assertTrue(any("per_arm_usd=22: no span" in e for e in validate("limit", r, self.L)))
        r = self.limit(contribution_usd=9.2)
        self.assertTrue(validate("limit", r, self.L))
        r = self.limit()
        r["creative_requirement"]["elements"] = ["Order now"]
        self.assertTrue(validate("limit", r, self.L))
        self.assertTrue(validate("limit", self.limit(status_tags=["invented"]), self.L))

    def test_definition(self):
        t = "Qualification review still open for late orders."
        self.assertEqual(validate("definition", {"effect": "pending",
                                                 "reason_span": "review still open"}, t), [])
        self.assertTrue(validate("definition", {"effect": "pending", "reason_span": None}, t))
        self.assertEqual(validate("definition", {"effect": "usable", "reason_span": None}, t), [])
        self.assertTrue(validate("definition", {"effect": "settled", "reason_span": None}, t))

    def test_audit(self):
        t = ("assignment_method: Eligibility was established before randomization.\n"
             "changed_element: The CTA changed from Shop Now to Order Now.\nheld_fixed: copy")
        good = {"flags": ["clean_assignment"], "clean": True,
                "changed_element": "The CTA changed from Shop Now to Order Now",
                "evidence_spans": [{"flag": "clean_assignment",
                                    "span": "Eligibility was established before randomization"}]}
        self.assertEqual(validate("audit", good, t), [])
        self.assertTrue(any("contradicts" in e for e in validate("audit", {**good, "clean": False}, t)))
        self.assertTrue(any("no evidence span" in e for e in
                            validate("audit", {**good, "evidence_spans": []}, t)))


class SchemaShapeTest(unittest.TestCase):
    ALLOWED = {"type", "properties", "required", "items", "enum", "nullable"}
    TYPES = {"OBJECT", "ARRAY", "STRING", "NUMBER", "INTEGER", "BOOLEAN"}

    def walk(self, s, path="$"):
        self.assertLessEqual(set(s), self.ALLOWED, path)
        self.assertIn(s["type"], self.TYPES, path)
        if "enum" in s:
            self.assertTrue(all(isinstance(x, str) for x in s["enum"]), path)
        for k, v in (s.get("properties") or {}).items():
            self.walk(v, f"{path}.{k}")
        for r in s.get("required") or []:
            self.assertIn(r, s["properties"], path)
        if "items" in s:
            self.walk(s["items"], path + "[]")

    def test_gemini_schema_subset(self):
        for kind in READING_SCHEMAS:
            self.walk(batch_schema(kind), kind)


class BaselineAdapterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ds = shared_dataset()
        cls.texts = layer.collect_texts(cls.ds)

    def test_distinct_text_counts(self):
        self.assertEqual({k: len(v) for k, v in self.texts.items()},
                         {"question": 366, "limit": 263, "definition": 166, "audit": 205})
        scored = {layer.Text("question", r.question).hash for r in self.ds.requests}
        self.assertEqual(len(scored), 329)

    def test_baseline_matches_the_regex_modules(self):
        for t in self.texts["definition"]:
            self.assertEqual(baseline.read("definition", t.text)["effect"],
                             definition_effect(t.text))
        types = Counter(baseline.read("question", r.question)["type"] for r in self.ds.requests)
        self.assertEqual(sum(types.values()), 500)
        self.assertEqual(types["none"], 0)

    def test_baseline_readings_fit_the_schema(self):
        """Definition and audit regex readings pass the full validator (spans
        included); limit and question regex readings carry no spans, so only
        their structure is checked here."""
        for kind in ("definition", "audit"):
            for t in self.texts[kind]:
                self.assertEqual(validate(kind, baseline.read(kind, t.text), t.text), [], t.text)


def baseline_responder(kind, mutate=None):
    def respond(body):
        text = body["contents"][0]["parts"][0]["text"]
        items = json.loads(text[text.index("{"):])["items"]
        out = []
        for it in items:
            r = baseline.read(kind, it["text"])
            r.pop("phrase_rule", None)
            if mutate:
                r = mutate(it, r)
            out.append({"item_id": it["item_id"], "reading": r})
        return {"items": out}
    return respond


class LayerStageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ds = shared_dataset()
        cls.texts = layer.collect_texts(cls.ds)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cache = ItemCache(self.tmp / "cache")
        self.ledger = UsageLedger(self.tmp / "ledger.jsonl")
        now = lambda: datetime(2026, 12, 12, 18, tzinfo=timezone.utc)  # noqa: E731
        self.quota = DailyQuota(self.tmp / "q.json", cap=18, now=now)

    def tearDown(self):
        self._tmp.cleanup()

    def stage(self, kind, responder):
        c = FakeClient(responder, quota=self.quota)
        return run_stage(layer.stage_spec(kind), layer.make_items(self.texts[kind]), c,
                         self.cache, self.ledger, queue_file=self.tmp / "queue.json"), c

    def test_batched_stage_fills_the_cache_and_table_agrees(self):
        r, c = self.stage("definition", baseline_responder("definition"))
        self.assertTrue(r.complete)
        self.assertEqual((r.calls, r.fresh_units), (2, 166))       # 100 per call
        body = c.bodies[0]
        self.assertEqual(body["generationConfig"]["responseSchema"], batch_schema("definition"))
        self.assertNotIn("PROMPT_VERSION", body["systemInstruction"]["parts"][0]["text"])
        tab = layer.InterpretationTable.build(self.ds, self.cache)
        st = tab.stats()
        self.assertEqual(st["definition"], {"texts": 166, "llm": 166, "regex_fallback": 0,
                                            "agree": 166, "disagree": 0, "conflicts": 0})
        self.assertEqual(st["question"]["llm"], 0)
        e = tab.entry("definition", self.texts["definition"][0].text)
        self.assertEqual(set(e), {"item_id", "text", "llm", "regex", "used", "agree", "conflict",
                                  "diffs", "fallback_reason"})
        self.assertEqual(e["used"], "llm")

    def test_effect_disagreement_is_a_conflict_in_the_report(self):
        target = self.texts["definition"][3]

        def flip(it, r):
            if it["item_id"] == target.item_id:
                r = {"effect": "unavailable", "reason_span": it["text"][:20]}
            return r
        r, _ = self.stage("definition", baseline_responder("definition", flip))
        self.assertTrue(r.complete)
        tab = layer.InterpretationTable.build(self.ds, self.cache)
        e = tab.entry("definition", target.text)
        self.assertTrue(e["conflict"])
        self.assertEqual(tab.stats()["definition"]["conflicts"], 1)
        md = tab.report_md()
        self.assertIn(f"**CONFLICT** `{target.item_id}`", md)
        self.assertIn("effect: llm='unavailable'", md)

    def test_invalid_reading_falls_back_to_regex(self):
        target = self.texts["audit"][0]

        def bad(it, r):
            if it["item_id"] == target.item_id:
                r = {**r, "clean": not r["clean"]}
            return r
        r, c = self.stage("audit", baseline_responder("audit", bad))
        self.assertIn(target.item_id, r.fallback)
        self.assertEqual(len(c.bodies), 3)          # the retry rides in batch 2: no extra call
        sent = [target.item_id in b["contents"][0]["parts"][0]["text"] for b in c.bodies]
        self.assertEqual(sent, [True, True, False])
        tab = layer.InterpretationTable.build(self.ds, self.cache, fallback=r.fallback)
        e = tab.entry("audit", target.text)
        self.assertEqual(e["used"], "regex")
        self.assertIn("contradicts", e["fallback_reason"])
        self.assertIn("Validation fallbacks", tab.report_md())

    def test_extra_rules_only_from_validated_llm_readings(self):
        tab = layer.InterpretationTable("m")
        t = layer.Text("question", Q)
        tab.entries["question"] = {t.hash: {"item_id": t.item_id, "used": "llm",
                                            "llm": q_reading(), "regex": {}}}
        rules = tab.extra_rules_for(Q)
        self.assertEqual([(r["kind"], r["args"]) for r in rules],
                         [("min_outcomes", {"min_outcomes": 9}),
                          ("hold_for_test", {"amount_usd": 30})])
        self.assertEqual(rules[0]["id"], f"{t.item_id}#1")
        tab.entries["question"][t.hash]["used"] = "regex"
        self.assertEqual(tab.extra_rules_for(Q), [])


if __name__ == "__main__":
    unittest.main()
