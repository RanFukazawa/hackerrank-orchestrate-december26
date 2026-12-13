"""output.csv writer: UTF-8, LF line endings, the exact header, compact JSON."""
from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Iterable

from .builders import COLUMNS

JSON_COLUMNS: tuple[str, ...] = tuple(c for c in COLUMNS if c.endswith("_json"))


def compact(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def cell(column: str, value: Any) -> str:
    if column in JSON_COLUMNS:
        return compact(value)
    if column == "unallocated_budget_usd":
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        return str(value)
    return "" if value is None else str(value)


def write_csv(path: Path | str, rows: Iterable[dict[str, Any]]) -> int:
    """Write rows (python values per column). Returns the row count."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
        w.writerow(COLUMNS)
        for row in rows:
            w.writerow([cell(c, row[c]) for c in COLUMNS])
            n += 1
    return n


def write_json(path: Path | str, obj: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1, default=str) + "\n",
                    encoding="utf-8", newline="\n")
