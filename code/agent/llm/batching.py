"""Batch packer and stage runner for static, batchable model inputs (R43, R45).

A *stage* is one kind of static input (question texts, limit reasons, ...,
media files). Its items are packed into calls of up to ``max_items`` under an
estimated input-token, output-token and media-byte target. Each item carries
one or more cache *units* (a text reading, or one verdict per requirement of
a media file); each unit is cached on its own, so re-batching never re-spends
a call.

Failure handling, per item, never per call:

- an item whose reading fails validation (or is missing from the response) is
  queued for the **next** batch with its validation errors, never retried in
  an immediate call of its own;
- after ``max_attempts`` tries it falls back (regex baseline, or the catalog
  verdict) and the ledger records ``fallback`` with the reason;
- a response that is not JSON spends the call and re-queues every item of the
  batch the same way.

The runner stops cleanly at the daily cap (``QuotaExhausted``), at an explicit
``max_calls`` budget, or after a 429 that survived its one backoff. Items still
waiting, with their attempts and errors, are saved to the queue file so
``--resume`` continues where the run stopped.
"""
from __future__ import annotations

import json
import os
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import config
from .cache import ItemCache
from .client import BaseClient, LLMError, RateLimited, ResponseFormatError
from .ledger import UsageLedger
from .quota import QuotaExhausted

Part = dict[str, Any]


@dataclass
class Item:
    id: str                              # label shown to the model (unique within the stage)
    hash: str                            # stable content hash
    payload: Any                         # what the stage needs to build the prompt
    est_in: int                          # estimated input tokens
    est_out: int                         # estimated output tokens
    est_bytes: int = 0                   # inline media bytes
    units: tuple[str, ...] = ()          # cache-unit hashes (default: (hash,))
    group: str | None = None             # items with the same group never share a batch
    attempts: int = 0
    errors: list[str] = field(default_factory=list)

    def __post_init__(self):
        if not self.units:
            self.units = (self.hash,)


@dataclass
class Outcome:
    """Parsed response for one item: valid values per unit, and errors."""
    values: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


@dataclass
class StageSpec:
    name: str
    prompt_version: str
    system: str
    response_schema: dict
    build_parts: Callable[[list[Item]], list[Part]]
    parse: Callable[[Any, list[Item]], dict[str, Outcome]]   # item id -> Outcome
    max_items: int
    input_target: int = config.BATCH_INPUT_TOKENS
    output_target: int = config.BATCH_OUTPUT_TOKENS
    byte_target: int | None = None
    overhead_tokens: int = 1_500           # system prompt + schema + framing
    media: bool = False
    narrow: Callable[[Item, tuple[str, ...]], Item] | None = None   # keep only these units
    on_response: Callable[[dict, list[Item]], Any] | None = None    # e.g. token measurement


# --------------------------------------------------------------------- packing
def _fits(batch: list[Item], item: Item, spec: StageSpec) -> bool:
    if not batch:
        return True
    if len(batch) >= spec.max_items:
        return False
    if item.group is not None and any(b.group == item.group for b in batch):
        return False
    if spec.overhead_tokens + sum(b.est_in for b in batch) + item.est_in > spec.input_target:
        return False
    if sum(b.est_out for b in batch) + item.est_out > spec.output_target:
        return False
    if spec.byte_target is not None and sum(b.est_bytes for b in batch) + item.est_bytes \
            > spec.byte_target:
        return False
    return True


def pack(items: list[Item], spec: StageSpec) -> list[list[Item]]:
    """First fit in input order. An item over a target on its own gets its own batch.
    With groups, items of the most frequent groups are placed first (first-fit
    decreasing by group size), which keeps the batch count near the minimum."""
    if any(i.group is not None for i in items):
        size: dict[str, int] = {}
        for i in items:
            if i.group is not None:
                size[i.group] = size.get(i.group, 0) + 1
        order = {id(i): n for n, i in enumerate(items)}
        items = sorted(items, key=lambda i: (-size.get(i.group, 0), order[id(i)]))
    batches: list[list[Item]] = []
    for it in items:
        for b in batches:
            if _fits(b, it, spec):
                b.append(it)
                break
        else:
            batches.append([it])
    return batches


def batch_estimate(batch: list[Item], spec: StageSpec) -> dict[str, int]:
    return {"items": len(batch), "units": sum(len(i.units) for i in batch),
            "est_input_tokens": spec.overhead_tokens + sum(i.est_in for i in batch),
            "est_output_tokens": sum(i.est_out for i in batch),
            "media_bytes": sum(i.est_bytes for i in batch)}


# --------------------------------------------------------------------- queue file
def _queue_key(spec: StageSpec, model: str) -> str:
    return f"{spec.name}|{model}|{spec.prompt_version}"


def load_queue(path: Path, spec: StageSpec, model: str) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8")).get(_queue_key(spec, model), {})


def save_queue(path: Path, spec: StageSpec, model: str, state: dict[str, dict[str, Any]]) -> None:
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if state:
        data[_queue_key(spec, model)] = state
    else:
        data.pop(_queue_key(spec, model), None)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# --------------------------------------------------------------------- runner
@dataclass
class StageResult:
    stage: str
    model: str
    items: int = 0
    units: int = 0
    cached_units: int = 0
    fresh_units: int = 0
    calls: int = 0
    requests: int = 0
    requeued: int = 0
    fallback: dict[str, str] = field(default_factory=dict)     # item id -> reason
    pending: list[str] = field(default_factory=list)           # item ids still waiting
    stopped: str | None = None                                 # daily_cap | max_calls | rate_limited | error
    stop_detail: str = ""
    values: dict[str, Any] = field(default_factory=dict)       # unit hash -> value

    @property
    def complete(self) -> bool:
        return not self.pending and self.stopped is None

    def summary(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if k != "values"}


def _uncached(item: Item, spec: StageSpec, model: str, cache: ItemCache,
              result: StageResult) -> Item | None:
    missing = []
    for u in item.units:
        hit = cache.get(spec.name, model, spec.prompt_version, u)
        if hit is None:
            missing.append(u)
        else:
            result.values[u] = hit["value"]
            result.cached_units += 1
    if not missing:
        return None
    if len(missing) < len(item.units) and spec.narrow is not None:
        return spec.narrow(item, tuple(missing))
    return item


def plan_stage(spec: StageSpec, items: list[Item], cache: ItemCache, model: str
               ) -> dict[str, Any]:
    """Dry run: the batches the runner would send now (cached units skipped)."""
    tmp = StageResult(spec.name, model)
    todo = [x for x in (_uncached(i, spec, model, cache, tmp) for i in items) if x is not None]
    batches = pack(todo, spec)
    return {"stage": spec.name, "model": model, "prompt_version": spec.prompt_version,
            "items": len(items), "units": sum(len(i.units) for i in items),
            "cached_units": tmp.cached_units, "uncached_items": len(todo),
            "calls": len(batches), "batches": [batch_estimate(b, spec) for b in batches]}


def pending_items(spec: StageSpec, items: list[Item], cache: ItemCache, model: str,
                  queue_file: Path | None = config.QUEUE_FILE,
                  max_attempts: int = config.MAX_ATTEMPTS) -> list[str]:
    """IDs of the items a run would still send (no call made): uncached, and not
    already given up on in an earlier run (those fall back to the regex reading)."""
    tmp = StageResult(spec.name, model)
    saved = load_queue(queue_file, spec, model) if queue_file else {}
    return [x.id for x in (_uncached(i, spec, model, cache, tmp) for i in items)
            if x is not None and saved.get(x.hash, {}).get("attempts", 0) < max_attempts]


def run_stage(spec: StageSpec, items: list[Item], client: BaseClient, cache: ItemCache,
              ledger: UsageLedger, max_attempts: int = config.MAX_ATTEMPTS,
              max_calls: int | None = None, queue_file: Path | None = config.QUEUE_FILE,
              resume: bool = False, log: Callable[[str], None] = lambda s: None
              ) -> StageResult:
    model = client.model
    res = StageResult(spec.name, model, items=len(items),
                      units=sum(len(i.units) for i in items))
    saved = load_queue(queue_file, spec, model) if (resume and queue_file) else {}
    todo: list[Item] = []
    for it in items:
        x = _uncached(it, spec, model, cache, res)
        if x is None:
            continue
        st = saved.get(x.hash)
        if st:
            x.attempts, x.errors = st.get("attempts", 0), list(st.get("errors", []))
            if x.attempts >= max_attempts:
                res.fallback[x.id] = "validation failed in earlier runs: " + "; ".join(x.errors)[:300]
                ledger.record(spec.name, "fallback", model, len(x.units), note=res.fallback[x.id])
                continue
        todo.append(x)
    if res.cached_units:
        ledger.record(spec.name, "cached", model, res.cached_units)

    queue: deque[Item] = deque(todo)
    n_batch = 0
    while queue:
        if max_calls is not None and res.calls >= max_calls:
            res.stopped, res.stop_detail = "max_calls", f"stopped after {res.calls} call(s)"
            break
        batch = pack(list(queue), spec)[0]
        ids = {id(b) for b in batch}
        queue = deque(q for q in queue if id(q) not in ids)
        n_batch += 1
        batch_id = f"{spec.name}:{n_batch}"
        est = batch_estimate(batch, spec)
        try:
            resp = client.generate(spec.name, spec.build_parts(batch), spec.response_schema,
                                   spec.system, est["est_input_tokens"], spec.media,
                                   note=f"{len(batch)} items")
        except QuotaExhausted as e:
            queue.extendleft(reversed(batch))
            res.stopped, res.stop_detail = "daily_cap", str(e)
            break
        except RateLimited as e:
            res.calls += 1
            res.requests += 2
            ledger.record(spec.name, "failed", model, len(batch), requests=2, batch_id=batch_id,
                          note=str(e))
            queue.extendleft(reversed(batch))
            res.stopped, res.stop_detail = "rate_limited", str(e)
            break
        except ResponseFormatError as e:
            res.calls += 1
            res.requests += getattr(e, "requests", 1)
            ledger.record(spec.name, "failed", model, len(batch), getattr(e, "usage", None),
                          requests=getattr(e, "requests", 1), batch_id=batch_id, note=str(e))
            outcomes = {b.id: Outcome(errors=[f"response was not JSON: {e}"]) for b in batch}
        except LLMError as e:
            res.calls += 1
            res.requests += 1
            ledger.record(spec.name, "failed", model, len(batch), requests=1, batch_id=batch_id,
                          note=str(e))
            queue.extendleft(reversed(batch))
            res.stopped, res.stop_detail = "error", str(e)
            break
        else:
            res.calls += 1
            res.requests += resp.requests
            outcomes = spec.parse(resp.data, batch)
            if spec.on_response is not None:
                spec.on_response(resp.usage, batch)
            n_units = max(1, sum(len(o.values) for o in outcomes.values()))
            share = {k: round(resp.usage[k] / n_units, 1)
                     for k in ("input_tokens", "output_tokens", "thinking_tokens")}
            for b in batch:
                for u, v in (outcomes.get(b.id) or Outcome()).values.items():
                    if u in b.units:
                        cache.put(spec.name, model, spec.prompt_version, u, v, batch_id, share)
                        res.values[u] = v
                        res.fresh_units += 1
            ledger.record(spec.name, "fresh", model, len(batch), resp.usage, resp.latency_ms,
                          resp.requests, batch_id, note=f"{est['est_input_tokens']} est in")
            log(f"  {batch_id}: {len(batch)} items, {resp.usage['input_tokens']} in / "
                f"{resp.usage['output_tokens']} out tokens")

        retry: list[Item] = []
        for b in batch:
            o = outcomes.get(b.id) or Outcome(errors=["missing from the response"])
            missing = tuple(u for u in b.units if u not in o.values)
            if not missing:
                continue
            nb = spec.narrow(b, missing) if (spec.narrow and len(missing) < len(b.units)) else b
            nb.attempts = b.attempts + 1
            nb.errors = o.errors or ["missing from the response"]
            if nb.attempts >= max_attempts:
                res.fallback[nb.id] = "; ".join(nb.errors)[:300]
                ledger.record(spec.name, "fallback", model, len(nb.units), batch_id=batch_id,
                              note=res.fallback[nb.id])
            else:
                retry.append(nb)
                res.requeued += 1
        # Re-queued items go into the next batch, never into a call of their own now.
        queue.extendleft(reversed(retry))

    res.pending = [q.id for q in queue]
    if queue_file is not None:
        state = {q.hash: {"attempts": q.attempts, "errors": q.errors} for q in queue}
        state.update({h: v for h, v in saved.items() if h not in state and
                      v.get("attempts", 0) >= max_attempts})
        for it in items:
            if it.id in res.fallback:
                state[it.hash] = {"attempts": max_attempts, "errors": [res.fallback[it.id]]}
        save_queue(queue_file, spec, model, state)
    return res
