"""VLM creative check (§2.6.2, R45): grouping per creative, opaque labels,
verdict validation (wrong file rejected), requeue and narrowing, token
measurement, the baseline-vs-VLM rule, and the --llm interpret scored path
(VLM verdicts + checkable extra rules). Fake client only."""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from agent import vision
from agent.allocator import allocate_case
from agent.creative import NO, UNCLEAR, YES, Requirement
from agent.creative_baseline import BaselineCreativeProvider
from agent.llm.batching import run_stage
from agent.llm.cache import ItemCache
from agent.llm.client import FakeClient
from agent.llm.ledger import UsageLedger
from agent.llm.quota import DailyQuota
from agent.loader import shared_dataset
from agent.pipeline import MODE_INTERPRET, run_case


def creative(tmp: Path, name: str, reqs: dict[str, str]) -> vision.Creative:
    f = tmp / f"{name}-secret-file-name.jpg"
    f.write_bytes(b"\xff\xd8fake-jpeg-" + name.encode())
    h = vision.stable_hash(name)
    return vision.Creative(h, f"creative_{h[:8]}", [f], f"copy {name}", "Learn More", [],
                           ["ad_1"], {rid: {"text": t, "unit": vision.unit_hash(h, rid)}
                                      for rid, t in reqs.items()})


def verdict(label, rids, present="yes", source="media", ts=None):
    return {"file": label, "requirement_ids": rids, "present": present, "evidence": "seen",
            "timestamp": ts, "source": source}


class DatasetGroupingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ds = shared_dataset()
        cls.cs = vision.collect_creatives(cls.ds)

    def test_counts_and_grouping(self):
        self.assertEqual(len(self.cs), 60)
        units = [r["unit"] for c in self.cs for r in c.reqs.values()]
        self.assertEqual(len(units), 113)
        self.assertEqual(len(set(units)), 113)
        self.assertEqual(len({c.label for c in self.cs}), 60)
        self.assertEqual(sum(1 for c in self.cs if not c.files), 3)          # copy-only creatives
        self.assertEqual(sum(1 for c in self.cs if "video" in c.kinds), 24)

    def test_only_baseline_unclear_pairs_are_sent(self):
        base = BaselineCreativeProvider.from_dataset(self.ds)
        idx = vision.CreativeIndex(self.ds)
        sent = {r["unit"] for c in self.cs for r in c.reqs.values()}
        rec = vision._Recorder(base)
        for req in self.ds.requests + self.ds.sample_requests:
            allocate_case(self.ds, req, rec)
        for ad, req, v in rec.asked:
            self.assertEqual(idx.unit(ad, req) in sent, v.present == UNCLEAR)

    def test_prompt_never_shows_file_names(self):
        items = vision.make_items(self.cs)
        texts = " ".join(p["text"] for p in vision.build_parts(items[:12]) if "text" in p)
        for c in self.cs:
            self.assertTrue(c.label.startswith("creative_"))
            for f in c.files:
                self.assertNotIn(f.stem, texts)
                self.assertNotIn(f.name, c.label)

    def test_packing(self):
        spec = vision.stage_spec()
        from agent.llm.batching import pack
        batches = pack(vision.make_items(self.cs), spec)
        self.assertEqual(len(batches), 6)
        for b in batches:
            self.assertLessEqual(len(b), vision.MAX_CREATIVES_PER_CALL)
            self.assertLessEqual(sum(i.est_bytes for i in b), spec.byte_target)


class ParseTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.a = creative(tmp, "a", {"r_a1": "must show a red mug", "r_a2": "must show a logo"})
        self.b = creative(tmp, "b", {"r_b1": "must show a blue cup"})
        self.batch = vision.make_items([self.a, self.b],
                                       {"image_tokens": 300, "video_tokens_per_s": 100})

    def tearDown(self):
        self._tmp.cleanup()

    def test_valid(self):
        out = vision.parse({"verdicts": [verdict(self.a.label, ["r_a1", "r_a2"]),
                                         verdict(self.b.label, ["r_b1"], "no")]}, self.batch)
        self.assertEqual(out[self.a.label].errors, [])
        self.assertEqual(len(out[self.a.label].values), 2)
        v = out[self.b.label].values[self.b.reqs["r_b1"]["unit"]]
        self.assertEqual((v["present"], v["file"], v["requirement_id"]), ("no", self.b.label, "r_b1"))

    def test_wrong_file_is_rejected(self):
        out = vision.parse({"verdicts": [verdict(self.a.label, ["r_a1", "r_a2"]),
                                         verdict(self.a.label, ["r_b1"])]}, self.batch)
        self.assertEqual(out[self.b.label].values, {})
        self.assertTrue(any("wrong file" in e for e in out[self.b.label].errors))
        self.assertTrue(any("not one of its requirements" in e for e in out[self.a.label].errors))
        out = vision.parse({"verdicts": [verdict("creative_ffffffff", ["r_b1"])]}, self.batch)
        self.assertEqual(out[self.b.label].values, {})
        self.assertTrue(any("not its creative" in e for e in out[self.b.label].errors))

    def test_missing_contradictory_and_bad_timestamp(self):
        out = vision.parse({"verdicts": [verdict(self.a.label, ["r_a1"]),
                                         verdict(self.a.label, ["r_a1"], "no"),
                                         verdict(self.b.label, ["r_b1"], ts="three seconds")]},
                           self.batch)
        self.assertEqual(out[self.a.label].values, {})
        self.assertTrue(any("two different verdicts" in e for e in out[self.a.label].errors))
        self.assertTrue(any("no verdict for requirement r_a2" in e for e in out[self.a.label].errors))
        self.assertTrue(any("mm:ss-mm:ss" in e for e in out[self.b.label].errors))
        ok = vision.parse({"verdicts": [verdict(self.b.label, ["r_b1"], ts="00:03-00:04")]},
                          self.batch)
        self.assertEqual(len(ok[self.b.label].values), 1)


class VisionStageTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cache = ItemCache(self.tmp / "cache")
        now = lambda: datetime(2026, 12, 12, 18, tzinfo=timezone.utc)  # noqa: E731
        self.quota = DailyQuota(self.tmp / "q.json", cap=18, now=now)
        self.cs = [creative(self.tmp, n, {f"r_{n}1": f"must show {n} one",
                                          f"r_{n}2": f"must show {n} two"}) for n in "abcd"]
        self.spec = vision.stage_spec(self.tmp / "measured.json")
        self.spec.max_items = 2

    def tearDown(self):
        self._tmp.cleanup()

    @staticmethod
    def labels_and_reqs(body):
        out = {}
        for p in body["contents"][0]["parts"]:
            if "text" in p and p["text"].startswith("{"):
                info = json.loads(p["text"])
                out[info["creative"]] = [r["id"] for r in info["requirements"]]
        return out

    def run_(self, responder):
        c = FakeClient(responder, quota=self.quota)
        r = run_stage(self.spec, vision.make_items(self.cs), c, self.cache,
                      UsageLedger(None), queue_file=self.tmp / "queue.json")
        return r, c

    def test_wrong_file_requeued_and_partial_answer_narrowed(self):
        a, b = self.cs[0], self.cs[1]
        seen = {"n": 0}

        def respond(body):
            seen["n"] += 1
            out = []
            for label, rids in self.labels_and_reqs(body).items():
                if seen["n"] == 1 and label == b.label:
                    out.append(verdict(a.label, rids))          # names the wrong file
                elif seen["n"] == 1 and label == a.label:
                    out.append(verdict(label, rids[:1]))        # answers only one requirement
                else:
                    out.append(verdict(label, rids))
            return {"verdicts": out}
        r, c = self.run_(respond)
        self.assertTrue(r.complete, r.summary())
        self.assertEqual(r.fresh_units, 8)
        second = self.labels_and_reqs(c.bodies[1])
        self.assertEqual(second[a.label], ["r_a2"])                 # narrowed to the missing one
        self.assertEqual(second[b.label], ["r_b1", "r_b2"])        # re-sent whole
        self.assertEqual(len(c.bodies), 3)
        self.assertNotIn("secret-file-name", json.dumps(c.bodies))
        self.assertEqual(c.bodies[0]["generationConfig"]["mediaResolution"],
                         "MEDIA_RESOLUTION_LOW")

    def test_token_measurement_from_first_batch(self):
        def respond(body):
            out = [verdict(l, r) for l, r in self.labels_and_reqs(body).items()]
            return {"candidates": [{"content": {"parts": [{"text": json.dumps({"verdicts": out})}]}}],
                    "usageMetadata": {"promptTokenCount": 900, "candidatesTokenCount": 50,
                                      "totalTokenCount": 950, "promptTokensDetails": [
                                          {"modality": "IMAGE", "tokenCount": 560},
                                          {"modality": "TEXT", "tokenCount": 340}]}}
        r, _ = self.run_(respond)
        self.assertTrue(r.complete)
        m = json.loads((self.tmp / "measured.json").read_text())
        self.assertEqual(m["image_tokens"], 280.0)
        self.assertEqual(m["image_basis"], {"images": 2, "IMAGE_tokens": 560})

    def test_measure_video_and_no_overwrite(self):
        p = self.tmp / "m.json"
        item = vision.make_items(self.cs[:1])[0]
        item.payload.video_seconds = lambda: 10.0        # pretend a 10 s video
        item.payload.files = []
        got = vision.measure_tokens({"by_modality": {"VIDEO": 700, "AUDIO": 320}}, [item], p)
        self.assertEqual(got["video_tokens_per_s"], 102.0)
        self.assertIsNone(vision.measure_tokens({"by_modality": {"VIDEO": 1}}, [item], p))


class ProviderRuleTest(unittest.TestCase):
    T = "The shipped creative must use the Learn More button and show the red mug on screen."

    def setUp(self):
        self.base = BaselineCreativeProvider(["Learn More", "Shop Now"])
        self.req = Requirement("question", "x", self.T, (self.T,))

    def provider(self, answer):
        p = vision.VisionCreativeProvider.__new__(vision.VisionCreativeProvider)
        p.base, p.conflicts = self.base, []
        p.index = type("I", (), {"unit": lambda s, ad, req: "u"})()
        p.lookup = lambda u: answer
        return p

    def ad(self, cta):
        return {"ad_id": "ad_1", "cta": cta, "ad_copy": "Hello", "media_path": "media/x/a.jpg"}

    def test_rule(self):
        yes = {"present": YES, "evidence": "red mug at 00:02", "timestamp": None, "source": "media"}
        no_cta = {"present": NO, "evidence": "button reads Shop", "timestamp": None, "source": "cta"}
        no_media = {**no_cta, "source": "media", "evidence": "no mug"}
        # baseline no (failed CTA check) stays no, whatever the VLM says
        v = self.provider(yes).verdict(self.ad("Shop Now"), self.req)
        self.assertEqual(v.present, NO)
        # baseline unclear + VLM yes -> yes
        v = self.provider(yes).verdict(self.ad("Learn More"), self.req)
        self.assertEqual((v.present, v.provider), (YES, "vlm+catalog"))
        # VLM no from the CTA the catalog check passed -> conflict, left unclear
        p = self.provider(no_cta)
        v = p.verdict(self.ad("Learn More"), self.req)
        self.assertEqual(v.present, UNCLEAR)
        self.assertEqual(len(p.conflicts), 1)
        # VLM no from the media -> no
        self.assertEqual(self.provider(no_media).verdict(self.ad("Learn More"), self.req).present, NO)
        # not cached -> the baseline's unclear, with the reason
        v = self.provider(None).verdict(self.ad("Learn More"), self.req)
        self.assertEqual(v.present, UNCLEAR)
        self.assertIn("not cached", v.reason)


class SlotWindowTest(ProviderRuleTest):
    """v7 fix 5: with max_video_seconds, a VLM yes counts only if its timestamp
    ends at or before that second; otherwise unclear (slot window not confirmed)."""

    def test_slot_window(self):
        req4 = Requirement("ad_limits", "x", self.T, (self.T,), max_video_seconds=4)
        self.assertEqual(vision.requirement_hash(req4), vision.requirement_hash(self.req))
        ad = self.ad("Learn More")

        def yes(ts):
            return {"present": YES, "evidence": "red mug", "timestamp": ts, "source": "media"}

        self.assertEqual(self.provider(yes("00:00-00:04")).verdict(ad, req4).present, YES)
        self.assertEqual(self.provider(yes("0:01 - 0:03")).verdict(ad, req4).present, YES)
        for ts in ("00:02-00:05", None, "later"):
            v = self.provider(yes(ts)).verdict(ad, req4)
            self.assertEqual(v.present, UNCLEAR, ts)
            self.assertIn(vision.SLOT_NOT_CONFIRMED, v.reason)
        # no slot length: the timestamp is not checked
        self.assertEqual(self.provider(yes("00:02-00:09")).verdict(ad, self.req).present, YES)
        # a VLM no is never upgraded or changed by the slot check
        no = {"present": NO, "evidence": "no mug", "timestamp": "00:00-00:02", "source": "media"}
        self.assertEqual(self.provider(no).verdict(ad, req4).present, NO)

    def test_requirements_carry_the_regex_slot_length(self):
        from agent.creative import pair_requirements
        from agent.limits import select_limit
        reason = ("Signed placement clearance. The opening must show the red mug in a "
                  "maximum 4-second slot.")
        row = {"limit_id": "ad-limit_1", "scope_id": "s1", "ad_id": "ad_1",
               "max_spend_usd": 50, "remaining_capacity": None, "reported_on": "2026-01-01",
               "effective_on": "2026-01-01", "reason": reason}
        sel = select_limit([row], "s1", "ad_1", "2026-02-01", "2026-02-01")
        reqs = pair_requirements("syn_1", "Synthetic.", sel)
        self.assertEqual([r.max_video_seconds for r in reqs], [4])


class InterpretPathTest(unittest.TestCase):
    """The R45 scored path: cached VLM verdicts release creative-blocked pairs,
    and checkable extra rules reach the verifier as accepted deviations."""

    @classmethod
    def setUpClass(cls):
        cls.ds = shared_dataset()
        cls.base = BaselineCreativeProvider.from_dataset(cls.ds)

    def test_vlm_yes_releases_a_creative_blocked_case(self):
        blocked = None
        for req in self.ds.requests:
            ctx = allocate_case(self.ds, req, self.base)
            if not ctx.reference_fill().allocations and any(
                    d.reasons == ["creative_unclear"] for d in ctx.decisions):
                blocked = req
                break
        self.assertIsNotNone(blocked)
        p = vision.VisionCreativeProvider(self.ds, self.base, lookup=lambda u: {
            "present": YES, "evidence": "seen", "timestamp": None, "source": "media"})
        out = run_case(self.ds, blocked, p, mode=MODE_INTERPRET)
        self.assertTrue(out.row["allocations_json"])
        self.assertTrue(out.verified.allocations)
        self.assertFalse(out.trace["degraded"])

    def test_min_outcomes_rule_is_an_accepted_deviation(self):
        for req in self.ds.sample_requests:
            ctx = allocate_case(self.ds, req, self.base)
            funded = ctx.reference_fill().allocations
            outs = sorted({ctx.decision(a["ad_id"], a["scope_id"]).metrics.qualifying_outcomes
                           for a in funded})
            if len(outs) >= 2:
                break
        else:
            self.fail("no sample with two funded pairs of different outcome counts")
        rule = {"id": "q_test#1", "kind": "min_outcomes", "args": {"min_outcomes": outs[-1]}}
        out = run_case(self.ds, req, self.base, mode=MODE_INTERPRET, extra_rules=[rule])
        kinds = {c["kind"] for c in out.verified.corrections}
        self.assertIn("accepted_deviation", kinds)
        self.assertNotIn("overridden", kinds)
        self.assertEqual(out.trace["planner"]["plan"]["rule_refs"], ["q_test#1"])
        for a in out.verified.allocations:
            d = out.allocation.decision(a["ad_id"], a["scope_id"])
            self.assertGreaterEqual(d.metrics.qualifying_outcomes, outs[-1])


if __name__ == "__main__":
    unittest.main()
