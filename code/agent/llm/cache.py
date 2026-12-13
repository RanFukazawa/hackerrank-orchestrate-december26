"""Per-item disk cache keyed by (model, prompt version, item hash) (R10, R45).

Each item is stored on its own, even when it came from a batch, so packing the
same items into different batches never spends a call twice. An entry keeps
the batch it came from and its share of that batch's token usage, so a run
served from the cache can still report what the original calls cost.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config


def stable_hash(obj: Any) -> str:
    """SHA-256 of canonical JSON (or of the bytes / string itself)."""
    if isinstance(obj, bytes):
        data = obj
    elif isinstance(obj, str):
        data = obj.encode("utf-8")
    else:
        data = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")
                          ).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def cache_key(model: str, prompt_version: str, item_hash: str) -> str:
    return stable_hash(f"{model}\x1f{prompt_version}\x1f{item_hash}")


class ItemCache:
    def __init__(self, root: Path = config.CACHE_DIR):
        self.root = Path(root)

    def _path(self, stage: str, key: str) -> Path:
        return self.root / stage / key[:2] / f"{key}.json"

    def get(self, stage: str, model: str, prompt_version: str, item_hash: str
            ) -> dict[str, Any] | None:
        p = self._path(stage, cache_key(model, prompt_version, item_hash))
        if not p.exists():
            return None
        return json.loads(p.read_text(encoding="utf-8"))

    def has(self, stage: str, model: str, prompt_version: str, item_hash: str) -> bool:
        return self._path(stage, cache_key(model, prompt_version, item_hash)).exists()

    def put(self, stage: str, model: str, prompt_version: str, item_hash: str, value: Any,
            batch_id: str = "", usage_share: dict[str, Any] | None = None) -> None:
        key = cache_key(model, prompt_version, item_hash)
        p = self._path(stage, key)
        p.parent.mkdir(parents=True, exist_ok=True)
        entry = {"key": key, "stage": stage, "model": model, "prompt_version": prompt_version,
                 "item_hash": item_hash, "value": value, "batch_id": batch_id,
                 "usage_share": usage_share or {},
                 "created": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(entry, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        os.replace(tmp, p)
