"""Free-tier quota: a persistent daily counter and an RPM/TPM rate limiter (R45).

``DailyQuota`` counts every HTTP request sent to a model, including a retry
after a 429 (a failed request still counts against the free-tier RPD). The
count lives in ``code/runs/llm_quota.json``, per model, and resets at midnight
America/Los_Angeles. ``reserve()`` is called *before* each request and raises
:class:`QuotaExhausted` once the day's cap is reached, so a run stops cleanly
instead of spending past it.

``RateLimiter`` keeps the last 60 s of requests and tokens and sleeps until a
new request fits under both RPM and TPM.
"""
from __future__ import annotations

import json
import os
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from . import config


class QuotaExhausted(RuntimeError):
    """The daily cap for this model is reached; resume after midnight Pacific."""


def _write_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


class DailyQuota:
    def __init__(self, path: Path = config.QUOTA_FILE, cap: int = config.DAILY_CAP,
                 tz: str = config.QUOTA_TZ,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.path, self.cap, self.tz, self._now = Path(path), int(cap), ZoneInfo(tz), now

    # -- state ------------------------------------------------------------
    def today(self) -> str:
        return self._now().astimezone(self.tz).date().isoformat()

    def _load(self) -> dict:
        if self.path.exists():
            return json.loads(self.path.read_text(encoding="utf-8"))
        return {"timezone": str(self.tz), "models": {}}

    def _entry(self, state: dict, model: str) -> dict:
        e = state["models"].get(model)
        if e is None or e.get("day") != self.today():
            e = {"day": self.today(), "calls": 0, "log": []}
            state["models"][model] = e
        return e

    def used(self, model: str) -> int:
        return self._entry(self._load(), model)["calls"]

    def remaining(self, model: str) -> int:
        return max(0, self.cap - self.used(model))

    # -- spend --------------------------------------------------------------
    def reserve(self, model: str, stage: str, note: str = "") -> int:
        """Count one request before it is sent. Raises QuotaExhausted at the cap."""
        state = self._load()
        e = self._entry(state, model)
        if e["calls"] >= self.cap:
            raise QuotaExhausted(
                f"{model}: daily cap reached ({e['calls']}/{self.cap} calls on {e['day']}, "
                f"{self.tz}); resume after midnight with --resume")
        e["calls"] += 1
        e["log"].append({"at": self._now().isoformat(timespec="seconds"), "stage": stage,
                         "note": note})
        _write_atomic(self.path, state)
        return e["calls"]


class RateLimiter:
    """Sliding 60-second window over requests (RPM) and tokens (TPM)."""

    def __init__(self, rpm: int = config.RPM, tpm: int = config.TPM,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.rpm, self.tpm, self.clock, self.sleep = rpm, tpm, clock, sleep
        self.window: deque[list] = deque()     # [t, tokens]
        self.slept = 0.0

    def _trim(self, now: float) -> None:
        while self.window and now - self.window[0][0] >= 60:
            self.window.popleft()

    def wait(self, est_tokens: int) -> None:
        est_tokens = min(int(est_tokens), self.tpm)
        while True:
            now = self.clock()
            self._trim(now)
            used = sum(t for _, t in self.window)
            if len(self.window) < self.rpm and used + est_tokens <= self.tpm:
                self.window.append([now, est_tokens])
                return
            delay = max(0.05, 60 - (now - self.window[0][0]))
            self.slept += delay
            self.sleep(delay)

    def record(self, actual_tokens: int) -> None:
        """Replace the last request's estimate with its actual token count."""
        if self.window:
            self.window[-1][1] = int(actual_tokens)
