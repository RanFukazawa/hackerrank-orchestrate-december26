"""LLM client infrastructure (R45): quota, rate limiter, client, cache, packer,
stage runner, ledger, day plan and the dry run. No network: the real client
is only built with a fake transport, everything else uses FakeClient, and
every file lives in a temporary directory."""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from agent.llm import config
from agent.llm.batching import (Item, Outcome, StageSpec, pack, pending_items, plan_stage,
                                 run_stage)
from agent.llm.cache import ItemCache, cache_key
from agent.llm.client import (FakeClient, GeminiClient, LLMError, RateLimited, ResponseFormatError,
                              load_api_key)
from agent.llm.ledger import UsageLedger
from agent.llm.plan import PlannedStage, day_plan
from agent.llm.quota import DailyQuota, QuotaExhausted, RateLimiter


def utc(s: str):
    return lambda: datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


class TmpMixin:
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()


# ----------------------------------------------------------------------- quota
class DailyQuotaTest(TmpMixin, unittest.TestCase):
    def test_counts_persist_and_cap_refuses(self):
        path = self.tmp / "q.json"
        q = DailyQuota(path, cap=3, now=utc("2026-12-12T18:00:00"))
        for n in (1, 2, 3):
            self.assertEqual(q.reserve("m", "s"), n)
        q2 = DailyQuota(path, cap=3, now=utc("2026-12-12T19:00:00"))   # same Pacific day
        self.assertEqual(q2.used("m"), 3)
        with self.assertRaises(QuotaExhausted):
            q2.reserve("m", "s")
        self.assertEqual(json.loads(path.read_text())["models"]["m"]["calls"], 3)

    def test_resets_at_midnight_pacific_not_utc(self):
        path = self.tmp / "q.json"
        DailyQuota(path, cap=2, now=utc("2026-12-13T07:00:00")).reserve("m", "s")  # 23:00 PST Dec 12
        DailyQuota(path, cap=2, now=utc("2026-12-13T07:59:00")).reserve("m", "s")  # 23:59 PST Dec 12
        late = DailyQuota(path, cap=2, now=utc("2026-12-13T07:59:30"))
        self.assertEqual(late.today(), "2026-12-12")
        with self.assertRaises(QuotaExhausted):
            late.reserve("m", "s")
        nextday = DailyQuota(path, cap=2, now=utc("2026-12-13T08:00:00"))       # 00:00 PST Dec 13
        self.assertEqual(nextday.today(), "2026-12-13")
        self.assertEqual(nextday.used("m"), 0)
        self.assertEqual(nextday.reserve("m", "s"), 1)

    def test_models_have_separate_counters(self):
        q = DailyQuota(self.tmp / "q.json", cap=1, now=utc("2026-12-12T18:00:00"))
        q.reserve("a", "s")
        q.reserve("b", "s")
        self.assertEqual(q.remaining("a"), 0)
        self.assertEqual(q.remaining("b"), 0)

    def test_default_cap_is_18_of_20(self):
        self.assertEqual(config.DAILY_CAP, 18)
        self.assertEqual(config.RPD, 20)
        self.assertEqual((config.RPM, config.TPM), (5, 250_000))
        self.assertEqual(config.QUOTA_TZ, "America/Los_Angeles")
        self.assertEqual(config.QUOTA_FILE, config.CODE_DIR / "runs" / "llm_quota.json")


class RateLimiterTest(unittest.TestCase):
    def setUp(self):
        self.t = 0.0
        self.slept = []

    def clock(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s

    def test_rpm_window(self):
        rl = RateLimiter(rpm=5, tpm=10**9, clock=self.clock, sleep=self.sleep)
        for _ in range(5):
            rl.wait(10)
        self.assertEqual(self.slept, [])
        rl.wait(10)
        self.assertAlmostEqual(sum(self.slept), 60, places=3)

    def test_tpm_window_uses_actual_tokens(self):
        rl = RateLimiter(rpm=100, tpm=250_000, clock=self.clock, sleep=self.sleep)
        rl.wait(10_000)
        rl.record(200_000)           # the call turned out larger than estimated
        self.t = 5
        rl.wait(60_000)              # 200k + 60k > 250k -> wait for the window
        self.assertAlmostEqual(sum(self.slept), 55, places=3)


# ----------------------------------------------------------------------- client
def ok_payload(data, usage=None):
    return {"candidates": [{"content": {"parts": [{"text": json.dumps(data)}]},
                            "finishReason": "STOP"}],
            "usageMetadata": usage or {"promptTokenCount": 100, "candidatesTokenCount": 20,
                                       "thoughtsTokenCount": 5, "totalTokenCount": 125}}


class FakeTransport:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, url, headers, body, timeout):
        self.calls.append({"url": url, "headers": headers, "body": json.loads(body)})
        status, payload = self.replies.pop(0)
        return status, {}, json.dumps(payload).encode()


class ClientTest(TmpMixin, unittest.TestCase):
    def client(self, replies, cap=18):
        self.transport = FakeTransport(replies)
        self.sleeps = []
        self.quota = DailyQuota(self.tmp / "q.json", cap=cap, now=utc("2026-12-12T18:00:00"))
        return GeminiClient("test-key-not-real", quota=self.quota, transport=self.transport,
                            limiter=RateLimiter(sleep=lambda s: None),
                            sleep=self.sleeps.append)

    def test_request_shape(self):
        c = self.client([(200, ok_payload({"items": []}))])
        schema = {"type": "OBJECT", "properties": {"items": {"type": "ARRAY"}}}
        r = c.generate("st", [{"text": "hi"}], schema, system="sys")
        call = self.transport.calls[0]
        self.assertEqual(call["headers"]["x-goog-api-key"], "test-key-not-real")
        self.assertNotIn("key=", call["url"])
        self.assertTrue(call["url"].endswith("/models/gemini-3.8-flash:generateContent"))
        gen = call["body"]["generationConfig"]
        self.assertEqual(gen["temperature"], 0)
        self.assertEqual(gen["thinkingConfig"], {"thinkingLevel": "low"})
        self.assertEqual(gen["responseMimeType"], "application/json")
        self.assertEqual(gen["responseSchema"], schema)
        self.assertEqual(call["body"]["systemInstruction"]["parts"][0]["text"], "sys")
        self.assertEqual(r.data, {"items": []})
        self.assertEqual(r.usage["input_tokens"], 100)
        self.assertEqual(r.usage["thinking_tokens"], 5)
        self.assertEqual(self.quota.used("gemini-3.8-flash"), 1)
        self.assertNotIn("test-key", repr(c))

    def test_one_backoff_on_429_and_both_requests_count(self):
        err = {"error": {"code": 429, "details": [{"retryDelay": "7s"}]}}
        c = self.client([(429, err), (200, ok_payload({"x": 1}))])
        r = c.generate("st", [{"text": "hi"}], {})
        self.assertEqual(r.data, {"x": 1})
        self.assertEqual(r.requests, 2)
        self.assertEqual(self.sleeps, [7.0])
        self.assertEqual(self.quota.used("gemini-3.8-flash"), 2)

    def test_second_429_gives_up(self):
        c = self.client([(429, {}), (429, {}), (200, ok_payload({}))])
        with self.assertRaises(RateLimited):
            c.generate("st", [{"text": "hi"}], {})
        self.assertEqual(len(self.transport.calls), 2)          # no third try
        self.assertEqual(self.sleeps, [config.BACKOFF_429_S])
        self.assertEqual(self.quota.used("gemini-3.8-flash"), 2)

    def test_503_is_retried_like_429(self):
        err = {"error": {"code": 503, "status": "UNAVAILABLE"}}
        c = self.client([(503, err), (200, ok_payload({"x": 1}))])
        r = c.generate("st", [{"text": "hi"}], {})
        self.assertEqual((r.data, r.requests), ({"x": 1}, 2))
        self.assertEqual(self.sleeps, [config.BACKOFF_429_S])
        self.assertEqual(self.quota.used("gemini-3.8-flash"), 2)       # both counted
        c = self.client([(503, err), (503, err), (200, ok_payload({}))])
        with self.assertRaises(RateLimited) as cm:
            c.generate("st", [{"text": "hi"}], {})
        self.assertIn("503 after one backoff", str(cm.exception))
        self.assertEqual(len(self.transport.calls), 2)
        # other errors are still not retried
        c = self.client([(500, {}), (200, ok_payload({}))])
        with self.assertRaises(LLMError):
            c.generate("st", [{"text": "hi"}], {})
        self.assertEqual(len(self.transport.calls), 1)

    def test_cap_refuses_before_sending(self):
        c = self.client([(200, ok_payload({}))], cap=0)
        with self.assertRaises(QuotaExhausted):
            c.generate("st", [{"text": "hi"}], {})
        self.assertEqual(self.transport.calls, [])

    def test_retry_at_cap_is_refused(self):
        c = self.client([(429, {}), (200, ok_payload({}))], cap=1)
        with self.assertRaises(QuotaExhausted):
            c.generate("st", [{"text": "hi"}], {})
        self.assertEqual(len(self.transport.calls), 1)

    def test_non_json_response(self):
        bad = {"candidates": [{"content": {"parts": [{"text": "not json"}]},
                               "finishReason": "MAX_TOKENS"}], "usageMetadata": {}}
        c = self.client([(200, bad)])
        with self.assertRaises(ResponseFormatError):
            c.generate("st", [{"text": "hi"}], {})
        self.assertEqual(self.quota.used("gemini-3.8-flash"), 1)

    def test_thought_parts_are_ignored(self):
        payload = {"candidates": [{"content": {"parts": [
            {"text": "thinking...", "thought": True}, {"text": '{"a": 1}'}]}}],
            "usageMetadata": {"promptTokenCount": 1, "promptTokensDetails": [
                {"modality": "IMAGE", "tokenCount": 560}, {"modality": "TEXT", "tokenCount": 9}]}}
        r = self.client([(200, payload)]).generate("st", [], {})
        self.assertEqual(r.data, {"a": 1})
        self.assertEqual(r.usage["by_modality"], {"IMAGE": 560, "TEXT": 9})

    def test_missing_key_refused(self):
        from agent.llm.client import LLMError
        with self.assertRaises(LLMError):
            GeminiClient("", transport=FakeTransport([]))


class ListModelsTest(unittest.TestCase):
    def test_pages_and_filter(self):
        from agent.llm.client import list_models
        pages = {None: {"models": [
                     {"name": "models/gemini-a", "displayName": "A",
                      "supportedGenerationMethods": ["generateContent"],
                      "inputTokenLimit": 10, "outputTokenLimit": 5},
                     {"name": "models/embed-b", "supportedGenerationMethods": ["embedContent"]}],
                     "nextPageToken": "p2"},
                 "p2": {"models": [{"name": "models/gemini-c",
                                    "supportedGenerationMethods": ["generateContent"]}]}}
        seen = []

        def transport(url, headers):
            seen.append((url, headers))
            return pages["p2" if "pageToken=p2" in url else None]

        got = list_models("k", transport)
        self.assertEqual([m["name"] for m in got], ["gemini-a", "gemini-c"])
        self.assertTrue(all(h == {"x-goog-api-key": "k"} for _, h in seen))
        self.assertTrue(all("key=" not in u for u, _ in seen))


class ApiKeyTest(TmpMixin, unittest.TestCase):
    def test_env_then_dotenv(self):
        env = self.tmp / ".env"
        env.write_text("OTHER=1\nexport GEMINI_API_KEY='from-file'\n")
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "from-env"}):
            self.assertEqual(load_api_key(env), "from-env")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(load_api_key(env), "from-file")
            self.assertIsNone(load_api_key(self.tmp / "missing.env"))

    def test_default_env_file_is_repo_root(self):
        import inspect
        self.assertEqual(inspect.signature(load_api_key).parameters["env_file"].default,
                         config.REPO_ROOT / ".env")


# ----------------------------------------------------------------------- cache
class CacheTest(TmpMixin, unittest.TestCase):
    def test_key_parts(self):
        self.assertNotEqual(cache_key("m1", "v1", "h"), cache_key("m2", "v1", "h"))
        self.assertNotEqual(cache_key("m1", "v1", "h"), cache_key("m1", "v2", "h"))
        c = ItemCache(self.tmp)
        c.put("st", "m1", "v1", "h", {"a": 1}, "st:1", {"input_tokens": 3})
        self.assertEqual(c.get("st", "m1", "v1", "h")["value"], {"a": 1})
        self.assertEqual(c.get("st", "m1", "v1", "h")["usage_share"], {"input_tokens": 3})
        self.assertIsNone(c.get("st", "m1", "v2", "h"))


# ----------------------------------------------------------------------- packer + runner
def toy_items(n, est_in=10, est_out=10, groups=None):
    return [Item(id=f"t{i}", hash=f"h{i}", payload=f"text {i}", est_in=est_in, est_out=est_out,
                 group=(groups[i] if groups else None)) for i in range(n)]


def toy_spec(max_items=3, **kw):
    def build(batch):
        return [{"text": json.dumps([{"item_id": b.id, "text": b.payload,
                                      "previous_errors": b.errors} for b in batch])}]

    def parse(data, batch):
        out = {b.id: Outcome() for b in batch}
        for row in data.get("items", []):
            b = next((x for x in batch if x.id == row["item_id"]), None)
            if b is None:
                continue
            if row["reading"] == b.payload.upper():
                out[b.id].values[b.hash] = row["reading"]
            else:
                out[b.id].errors.append("wrong reading")
        return out
    return StageSpec("toy", "toy/1", "sys", {}, build, parse, max_items=max_items,
                     overhead_tokens=0, **kw)


def toy_responder(bad=None):
    """Answers each item correctly, except item ids in ``bad`` on their first sight."""
    seen = set()

    def respond(body):
        items = json.loads(body["contents"][0]["parts"][0]["text"])
        out = []
        for it in items:
            r = it["text"].upper()
            if bad and it["item_id"] in bad and it["item_id"] not in seen:
                r = "nope"
            seen.add(it["item_id"])
            out.append({"item_id": it["item_id"], "reading": r})
        return {"items": out}
    return respond


def sent_ids(client):
    return [[x["item_id"] for x in json.loads(b["contents"][0]["parts"][0]["text"])]
            for b in client.bodies]


class PackerTest(unittest.TestCase):
    def test_max_items_and_targets(self):
        spec = toy_spec(max_items=4, input_target=35, output_target=1000)
        self.assertEqual([len(b) for b in pack(toy_items(10), spec)], [3, 3, 3, 1])
        spec = toy_spec(max_items=4, input_target=10**6, output_target=25)
        self.assertEqual([len(b) for b in pack(toy_items(5), spec)], [2, 2, 1])
        spec = toy_spec(max_items=4)
        self.assertEqual([len(b) for b in pack(toy_items(10), spec)], [4, 4, 2])

    def test_oversize_item_alone(self):
        spec = toy_spec(max_items=5, input_target=100)
        items = toy_items(3)
        items[1].est_in = 500
        self.assertEqual([[i.id for i in b] for b in pack(items, spec)], [["t0", "t2"], ["t1"]])

    def test_media_bytes(self):
        spec = toy_spec(max_items=10, byte_target=100)
        items = toy_items(4)
        for i in items:
            i.est_bytes = 40
        self.assertEqual([len(b) for b in pack(items, spec)], [2, 2])

    def test_groups_never_share_a_batch_and_stay_near_minimum(self):
        groups = ["a", "a", "a", "b", "b", "c", "d", "e", "f", "g", "h", "a"]
        batches = pack(toy_items(12, groups=groups), toy_spec(max_items=5))
        for b in batches:
            self.assertEqual(len({i.group for i in b}), len(b))
        self.assertEqual(len(batches), 4)          # 4 items of group "a" need 4 batches
        self.assertEqual(sum(len(b) for b in batches), 12)


class RunStageTest(TmpMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.cache = ItemCache(self.tmp / "cache")
        self.ledger = UsageLedger(self.tmp / "ledger.jsonl", run_id="t")
        self.qfile = self.tmp / "queue.json"

    def fake(self, responder, cap=18, now="2026-12-12T18:00:00"):
        return FakeClient(responder, quota=DailyQuota(self.tmp / "q.json", cap=cap, now=utc(now)))

    def run_(self, spec, items, client, **kw):
        return run_stage(spec, items, client, self.cache, self.ledger, queue_file=self.qfile, **kw)

    def test_all_valid_then_rebatching_spends_nothing(self):
        c = self.fake(toy_responder())
        r = self.run_(toy_spec(max_items=3), toy_items(7), c)
        self.assertTrue(r.complete)
        self.assertEqual((r.calls, r.fresh_units, r.cached_units), (3, 7, 0))
        c2 = self.fake(toy_responder())
        r2 = self.run_(toy_spec(max_items=2), toy_items(7), c2)   # different batching
        self.assertEqual((r2.calls, r2.cached_units, c2.requests_sent), (0, 7, 0))
        self.assertEqual(r2.values["h4"], "TEXT 4")

    def test_failed_item_rides_in_the_next_batch_with_errors(self):
        c = self.fake(toy_responder(bad={"t1"}))
        r = self.run_(toy_spec(max_items=3), toy_items(6), c)
        self.assertTrue(r.complete)
        ids = sent_ids(c)
        self.assertEqual(ids[0], ["t0", "t1", "t2"])
        self.assertIn("t1", ids[1])                 # next batch, together with fresh items
        self.assertGreater(len(ids[1]), 1)
        self.assertEqual(r.requeued, 1)
        retry = [x for x in json.loads(c.bodies[1]["contents"][0]["parts"][0]["text"])
                 if x["item_id"] == "t1"][0]
        self.assertEqual(retry["previous_errors"], ["wrong reading"])
        self.assertEqual(r.calls, 3)                # 6 items + 1 retry slot, 3 per call

    def test_fallback_after_max_attempts(self):
        c = self.fake(lambda body: {"items": []})      # never answers
        r = self.run_(toy_spec(max_items=5), toy_items(2), c, max_attempts=2)
        self.assertEqual(r.calls, 2)
        self.assertEqual(set(r.fallback), {"t0", "t1"})
        self.assertEqual(self.ledger.summary()["toy"]["fallback_items"], 2)
        state = json.loads(self.qfile.read_text())["toy|gemini-3.8-flash|toy/1"]
        self.assertEqual(state["h0"]["attempts"], 2)
        # --resume skips items that already used up their attempts (no new call)
        c2 = self.fake(toy_responder())
        r2 = self.run_(toy_spec(max_items=5), toy_items(2), c2, resume=True)
        self.assertEqual(c2.requests_sent, 0)
        self.assertEqual(set(r2.fallback), {"t0", "t1"})

    def test_stops_at_daily_cap_and_resumes_next_day(self):
        c = self.fake(toy_responder(bad={"t0"}), cap=1)
        r = self.run_(toy_spec(max_items=2), toy_items(6), c)
        self.assertEqual(r.stopped, "daily_cap")
        self.assertEqual(r.calls, 1)
        self.assertFalse(r.complete)
        self.assertIn("t0", r.pending)
        saved = json.loads(self.qfile.read_text())["toy|gemini-3.8-flash|toy/1"]
        self.assertEqual(saved["h0"], {"attempts": 1, "errors": ["wrong reading"]})
        # next day (after midnight Pacific): --resume continues, attempts kept
        c2 = self.fake(toy_responder(), cap=3, now="2026-12-13T09:00:00")
        r2 = self.run_(toy_spec(max_items=2), toy_items(6), c2, resume=True)
        self.assertTrue(r2.complete)
        self.assertEqual((r2.cached_units, r2.fresh_units), (1, 5))
        self.assertEqual(r2.calls, 3)
        retry = json.loads(c2.bodies[0]["contents"][0]["parts"][0]["text"])
        self.assertEqual([x["previous_errors"] for x in retry if x["item_id"] == "t0"],
                         [["wrong reading"]])
        self.assertNotIn("toy|gemini-3.8-flash|toy/1", json.loads(self.qfile.read_text()))

    def test_max_calls(self):
        c = self.fake(toy_responder())
        r = self.run_(toy_spec(max_items=2), toy_items(6), c, max_calls=1)
        self.assertEqual((r.stopped, r.calls, len(r.pending)), ("max_calls", 1, 4))

    def test_bad_json_requeues_the_batch(self):
        calls = {"n": 0}

        def respond(body):
            calls["n"] += 1
            return "garbage" if calls["n"] == 1 else toy_responder()(body)
        c = self.fake(respond)
        r = self.run_(toy_spec(max_items=3), toy_items(3), c)
        self.assertTrue(r.complete)
        self.assertEqual(r.calls, 2)
        self.assertEqual(self.ledger.summary()["toy"]["calls"], 2)

    def test_rate_limited_stops_the_stage(self):
        def respond(body):
            raise FakeClient.RATE_LIMIT(1.0)
        c = self.fake(respond)
        r = self.run_(toy_spec(max_items=3), toy_items(3), c)
        self.assertEqual(r.stopped, "rate_limited")
        self.assertEqual(c.quota.used("gemini-3.8-flash"), 2)
        self.assertEqual(len(r.pending), 3)

    def test_plan_stage_skips_cached(self):
        self.run_(toy_spec(max_items=3), toy_items(3), self.fake(toy_responder()))
        p = plan_stage(toy_spec(max_items=3), toy_items(7), self.cache, "gemini-3.8-flash")
        self.assertEqual((p["cached_units"], p["uncached_items"], p["calls"]), (3, 4, 2))

    def test_pending_items_without_a_call(self):
        # an unselected stage counts as incomplete while items are uncached ...
        self.run_(toy_spec(max_items=3), toy_items(3), self.fake(toy_responder()))
        self.assertEqual(pending_items(toy_spec(), toy_items(5), self.cache, "gemini-3.8-flash",
                                       self.qfile), ["t3", "t4"])
        # ... but not for items already given up on (they fall back to regex)
        self.run_(toy_spec(max_items=5), toy_items(5), self.fake(lambda body: {"items": []}),
                  max_attempts=2)
        self.assertEqual(pending_items(toy_spec(), toy_items(5), self.cache, "gemini-3.8-flash",
                                       self.qfile, max_attempts=2), [])

    def test_ledger_summary(self):
        self.run_(toy_spec(max_items=3), toy_items(4), self.fake(toy_responder()))
        s = self.ledger.summary()["toy"]
        self.assertEqual((s["calls"], s["fresh_items"], s["requests"]), (2, 4, 2))
        lines = (self.tmp / "ledger.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 2)


# ----------------------------------------------------------------------- day plan + dry run
class DayPlanTest(unittest.TestCase):
    def test_cap_reserve_and_dependency(self):
        st = [PlannedStage("a", "s1", 20), PlannedStage("a", "s2", 5),
              PlannedStage("b", "j", 3, after="s2")]
        days = day_plan(st, cap=18, used_today={"a": 4}, reserve=2)
        self.assertEqual(days[0], {"a": {"s1": 12}})             # 18 - 2 reserve - 4 used
        self.assertEqual(days[1], {"a": {"s1": 8, "s2": 5}})
        self.assertEqual(days[2], {"b": {"j": 3}})               # after s2 finished
        for d in days:
            for m in d.values():
                self.assertLessEqual(sum(m.values()), 16)


class DryRunTest(unittest.TestCase):
    def test_dry_run_makes_no_call_and_needs_no_key(self):
        import main
        before = config.QUOTA_FILE.read_text() if config.QUOTA_FILE.exists() else None
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": ""}), \
                mock.patch("agent.llm.client.urllib_transport",
                           side_effect=AssertionError("network")), redirect_stdout(buf):
            rc = main.main(["--llm", "interpret", "--dry-run"])
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("DRY RUN: no model calls", out)
        for stage in ("interpret_question", "interpret_limit", "interpret_definition",
                      "interpret_audit", "vision"):
            self.assertIn(f"[{stage}]", out)
        self.assertIn("day 1:", out)
        self.assertRegex(out, r"37 samples -> 8 batches")
        after = config.QUOTA_FILE.read_text() if config.QUOTA_FILE.exists() else None
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
