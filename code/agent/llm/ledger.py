"""Usage ledger per stage (R10, R45): one JSON line per model call, per cache
replay summary and per fallback, in ``code/runs/llm_usage.jsonl``.
``summary()`` gives the per-stage totals that ``usage_report.md`` reports."""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config

KINDS = ("fresh", "cached", "fallback", "failed")


class UsageLedger:
    def __init__(self, path: Path | None = config.LEDGER_FILE, run_id: str = ""):
        self.path = Path(path) if path is not None else None
        self.run_id = run_id
        self.entries: list[dict[str, Any]] = []

    def record(self, stage: str, kind: str, model: str = "", items: int = 0,
               usage: dict[str, Any] | None = None, latency_ms: int = 0, requests: int = 0,
               batch_id: str = "", note: str = "") -> dict[str, Any]:
        if kind not in KINDS:
            raise ValueError(kind)
        u = usage or {}
        e = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
             "run_id": self.run_id, "stage": stage, "kind": kind, "model": model,
             "items": items, "requests": requests, "batch_id": batch_id,
             "input_tokens": int(u.get("input_tokens", 0)),
             "output_tokens": int(u.get("output_tokens", 0)),
             "thinking_tokens": int(u.get("thinking_tokens", 0)),
             "by_modality": u.get("by_modality", {}), "latency_ms": latency_ms, "note": note}
        self.entries.append(e)
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        return e

    def summary(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = defaultdict(lambda: defaultdict(int))
        for e in self.entries:
            s = out[e["stage"]]
            s[f"{e['kind']}_items"] += e["items"]
            s["requests"] += e["requests"]
            if e["kind"] in ("fresh", "failed"):
                s["calls"] += 1
                for k in ("input_tokens", "output_tokens", "thinking_tokens"):
                    s[k] += e[k]
            elif e["kind"] == "cached":
                for k in ("input_tokens", "output_tokens", "thinking_tokens"):
                    s[f"cached_{k}"] += e[k]
        return {k: dict(v) for k, v in out.items()}
