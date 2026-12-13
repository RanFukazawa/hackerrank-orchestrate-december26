"""Gemini client: structured JSON output, quota, rate limit, one 429/503 backoff.

Every request goes: daily counter ``reserve`` (refuses past the cap) -> rate
limiter (RPM / TPM) -> HTTP -> on 429 (rate limit) or 503 (model overloaded)
one backoff and one retry (counted again, because a failed request still uses
the RPD) -> on a second 429/503, give up with :class:`RateLimited`. No other
automatic retries.

The key is read from the environment (``GEMINI_API_KEY``) or the repo-root
``.env`` and sent only in the ``x-goog-api-key`` header; it is never logged.
Settings are pinned in :mod:`agent.llm.config`: model ``gemini-3.8-flash``,
temperature 0, low thinking, JSON output against a response schema.

:class:`FakeClient` has the same interface and spends the same quota, but its
answers come from a Python function. Tests use only the fake client (or the
real client with a fake transport, which never opens a socket).
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import config
from .quota import DailyQuota, QuotaExhausted, RateLimiter  # noqa: F401  (re-export)

Part = dict[str, Any]


class LLMError(RuntimeError):
    pass


class RateLimited(LLMError):
    """Still 429 or 503 after the one backoff."""


class ResponseFormatError(LLMError):
    """The response was not JSON (the call is spent; its items are re-queued)."""


RETRY_STATUSES: tuple[int, ...] = (429, 503)


class _HTTP429(Exception):
    """A retryable HTTP status (429 rate limit, 503 overloaded)."""

    def __init__(self, retry_after: float | None, status: int = 429):
        self.retry_after = retry_after
        self.status = status


def load_api_key(env_file: Path = config.REPO_ROOT / ".env") -> str | None:
    """``GEMINI_API_KEY`` from the environment, else from the repo-root .env."""
    key = os.environ.get("GEMINI_API_KEY")
    if key:
        return key.strip()
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("export "):
                line = line[len("export "):]
            if line.startswith("GEMINI_API_KEY="):
                return line.split("=", 1)[1].strip().strip("'\"") or None
    return None


def list_models(api_key: str, transport: Callable[[str, dict[str, str]], dict] | None = None
                ) -> list[dict[str, Any]]:
    """Models the key can use for ``generateContent`` (``GET v1beta/models``,
    all pages). A metadata request, not a generation call: it does not use
    the daily counter. Returns ``[{name, display_name, input_token_limit,
    output_token_limit}]``."""
    def http_get(url: str, headers: dict[str, str]) -> dict:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode("utf-8"))

    get = transport or http_get
    out, token = [], None
    while True:
        url = f"{config.API_BASE}/models?pageSize=1000" + (f"&pageToken={token}" if token else "")
        page = get(url, {"x-goog-api-key": api_key})
        for m in page.get("models") or []:
            if "generateContent" in (m.get("supportedGenerationMethods") or []):
                out.append({"name": m.get("name", "").removeprefix("models/"),
                            "display_name": m.get("displayName"),
                            "input_token_limit": m.get("inputTokenLimit"),
                            "output_token_limit": m.get("outputTokenLimit")})
        token = page.get("nextPageToken")
        if not token:
            return out


@dataclass
class LLMResponse:
    data: Any
    usage: dict[str, Any]
    latency_ms: int
    model: str
    requests: int = 1                       # HTTP requests spent (2 after a 429 retry)
    raw_text: str = field(default="", repr=False)


def parse_usage(meta: dict[str, Any] | None) -> dict[str, Any]:
    meta = meta or {}
    by_mod: dict[str, int] = {}
    for d in meta.get("promptTokensDetails") or []:
        by_mod[d.get("modality", "UNKNOWN")] = by_mod.get(d.get("modality", "UNKNOWN"), 0) \
            + int(d.get("tokenCount") or 0)
    inp = int(meta.get("promptTokenCount") or 0)
    out = int(meta.get("candidatesTokenCount") or 0)
    think = int(meta.get("thoughtsTokenCount") or 0)
    return {"input_tokens": inp, "output_tokens": out, "thinking_tokens": think,
            "total_tokens": int(meta.get("totalTokenCount") or inp + out + think),
            "by_modality": by_mod}


def request_body(parts: list[Part], schema: dict, system: str | None,
                 media: bool = False) -> dict[str, Any]:
    gen: dict[str, Any] = {
        "temperature": config.TEMPERATURE,
        "responseMimeType": "application/json",
        "responseSchema": schema,
        "thinkingConfig": {"thinkingLevel": config.THINKING_LEVEL},
        "maxOutputTokens": config.MAX_OUTPUT_TOKENS,
    }
    if media:
        gen["mediaResolution"] = config.MEDIA_RESOLUTION
    body: dict[str, Any] = {"contents": [{"role": "user", "parts": parts}],
                            "generationConfig": gen}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    return body


def _response_json(payload: dict[str, Any]) -> tuple[Any, str]:
    cands = payload.get("candidates") or []
    if not cands:
        raise ResponseFormatError(f"no candidates (promptFeedback={payload.get('promptFeedback')})")
    parts = (cands[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    try:
        return json.loads(text), text
    except json.JSONDecodeError as e:
        raise ResponseFormatError(
            f"not JSON ({e}; finishReason={cands[0].get('finishReason')})") from e


class BaseClient:
    """Quota, rate limit and the single 429/503 backoff, shared by real and fake."""

    def __init__(self, model: str = config.MODEL_ID, quota: DailyQuota | None = None,
                 limiter: RateLimiter | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.model = model
        self.quota = quota if quota is not None else DailyQuota()
        self.limiter = limiter if limiter is not None else RateLimiter()
        self.sleep = sleep
        self.requests_sent = 0

    def _send(self, body: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def generate(self, stage: str, parts: list[Part], schema: dict, system: str | None = None,
                 est_tokens: int = 0, media: bool = False, note: str = "") -> LLMResponse:
        body = request_body(parts, schema, system, media)
        t0 = time.monotonic()
        spent, last_status = 0, None
        for attempt in (1, 2):
            self.quota.reserve(self.model, stage,
                               note if attempt == 1 else f"{note} ({last_status} retry)")
            spent += 1
            self.requests_sent += 1
            self.limiter.wait(est_tokens)
            try:
                payload = self._send(body)
                break
            except _HTTP429 as e:
                self.limiter.record(0)
                last_status = e.status
                if attempt == 2:
                    raise RateLimited(f"{self.model}: {e.status} after one backoff "
                                      f"({stage})") from None
                self.sleep(e.retry_after if e.retry_after is not None else config.BACKOFF_429_S)
        usage = parse_usage(payload.get("usageMetadata"))
        self.limiter.record(usage["total_tokens"] or est_tokens)
        latency = int((time.monotonic() - t0) * 1000)
        try:
            data, text = _response_json(payload)
        except ResponseFormatError as e:
            e.usage, e.requests = usage, spent  # type: ignore[attr-defined]
            raise
        return LLMResponse(data, usage, latency, self.model, spent, text)


Transport = Callable[[str, dict[str, str], bytes, float], tuple[int, dict[str, str], bytes]]


def urllib_transport(url: str, headers: dict[str, str], body: bytes, timeout: float
                     ) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read()


class GeminiClient(BaseClient):
    def __init__(self, api_key: str, model: str = config.MODEL_ID,
                 quota: DailyQuota | None = None, limiter: RateLimiter | None = None,
                 transport: Transport = urllib_transport,
                 sleep: Callable[[float], None] = time.sleep):
        if not api_key:
            raise LLMError("GEMINI_API_KEY is not set (environment or repo-root .env)")
        super().__init__(model, quota, limiter, sleep)
        self._key = api_key
        self.transport = transport

    def __repr__(self) -> str:  # never show the key
        return f"GeminiClient(model={self.model!r})"

    @property
    def url(self) -> str:
        return f"{config.API_BASE}/models/{self.model}:generateContent"

    def _send(self, body: dict[str, Any]) -> dict[str, Any]:
        headers = {"Content-Type": "application/json", "x-goog-api-key": self._key}
        status, resp_headers, raw = self.transport(
            self.url, headers, json.dumps(body).encode("utf-8"), config.HTTP_TIMEOUT_S)
        if status in RETRY_STATUSES:
            raise _HTTP429(_retry_after(resp_headers, raw), status)
        if status != 200:
            raise LLMError(f"{self.model}: HTTP {status}: {raw[:300].decode('utf-8', 'replace')}")
        return json.loads(raw)


def _retry_after(headers: dict[str, str], raw: bytes) -> float | None:
    for k, v in headers.items():
        if k.lower() == "retry-after":
            try:
                return float(v)
            except ValueError:
                pass
    try:  # google.rpc.RetryInfo: {"retryDelay": "17s"}
        for d in json.loads(raw).get("error", {}).get("details", []):
            if str(d.get("retryDelay", "")).endswith("s"):
                return float(d["retryDelay"][:-1])
    except (ValueError, AttributeError):
        pass
    return None


class FakeClient(BaseClient):
    """Answers from ``responder(body) -> payload`` (a generateContent-shaped dict,
    or plain data, which is wrapped). Raise ``FakeClient.RATE_LIMIT`` from the
    responder to simulate a 429."""

    RATE_LIMIT = _HTTP429

    def __init__(self, responder: Callable[[dict[str, Any]], Any], model: str = config.MODEL_ID,
                 quota: DailyQuota | None = None, limiter: RateLimiter | None = None,
                 sleep: Callable[[float], None] = lambda s: None):
        super().__init__(model, quota, limiter or RateLimiter(sleep=lambda s: None), sleep)
        self.responder = responder
        self.bodies: list[dict[str, Any]] = []

    def _send(self, body: dict[str, Any]) -> dict[str, Any]:
        self.bodies.append(body)
        out = self.responder(body)
        if isinstance(out, dict) and "candidates" in out:
            return out
        text = out if isinstance(out, str) else json.dumps(out)
        return {"candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": len(json.dumps(body)) // 4,
                                  "candidatesTokenCount": len(text) // 4,
                                  "totalTokenCount": len(json.dumps(body)) // 4 + len(text) // 4}}
