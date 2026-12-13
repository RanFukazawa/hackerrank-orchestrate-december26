"""Sample regression (architecture §4): our rows vs ``dataset/sample_output.csv``.

Per case: allocations as a set of (ad, scope, amount), exact; unallocated
exact; and, for every (ad, scope) in the sample's decision_metrics, the same
statuses and ``meets_limit`` with values within ±0.01. Text fields are not
compared.

Usage:  python3 code/evaluation/regression.py [our_csv]   (default code/runs/sample_output.csv)
"""
from __future__ import annotations

import csv
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

CODE_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = CODE_DIR.parent
SAMPLE_OUTPUT = REPO_ROOT / "dataset" / "sample_output.csv"


def _load(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def alloc_set(cell: Any) -> set[tuple[str, str, int]]:
    return {(a["ad_variant_id"], a["scope"]["scope_id"], int(a["allocation_usd"]))
            for a in _load(cell)}


def _num(x: Any) -> float:
    return float(x)


@dataclass
class CaseCheck:
    case_id: str
    ours: set
    expected: set
    unallocated: float
    expected_unallocated: float
    metric_issues: list[str] = field(default_factory=list)

    @property
    def allocations_ok(self) -> bool:
        return self.ours == self.expected

    @property
    def unallocated_ok(self) -> bool:
        return abs(self.unallocated - self.expected_unallocated) < 1e-9

    @property
    def passed(self) -> bool:
        return self.allocations_ok and self.unallocated_ok

    @property
    def metrics_ok(self) -> bool:
        return not self.metric_issues


def _metric_issues(ours: list[dict], expected: list[dict]) -> list[str]:
    by = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in ours}
    issues = []
    for e in expected:
        key = (e["ad_variant_id"], e["scope"]["scope_id"])
        o = by.get(key)
        if o is None:
            issues.append(f"{key}: missing")
            continue
        for part in ("primary", "secondary"):
            if o[part]["status"] != e[part]["status"]:
                issues.append(f"{key} {part} status {o[part]['status']} != {e[part]['status']}")
            ov, ev = o[part]["value"], e[part]["value"]
            if (ov is None) != (ev is None) or (ov is not None and abs(ov - ev) > 0.01 + 1e-9):
                issues.append(f"{key} {part} value {ov} != {ev}")
        if o["secondary"].get("meets_limit") != e["secondary"].get("meets_limit"):
            issues.append(f"{key} meets_limit {o['secondary'].get('meets_limit')} != "
                          f"{e['secondary'].get('meets_limit')}")
    return issues


def compare(rows: Iterable[Mapping[str, Any]], sample_csv: Path = SAMPLE_OUTPUT
            ) -> list[CaseCheck]:
    with Path(sample_csv).open(encoding="utf-8", newline="") as fh:
        expected = {r["case_id"]: r for r in csv.DictReader(fh)}
    out = []
    for r in rows:
        e = expected.get(r["case_id"])
        if e is None:
            continue
        out.append(CaseCheck(
            r["case_id"], alloc_set(r["allocations_json"]), alloc_set(e["allocations_json"]),
            _num(r["unallocated_budget_usd"]), _num(e["unallocated_budget_usd"]),
            _metric_issues(_load(r["decision_metrics_json"]), _load(e["decision_metrics_json"]))))
    return out


def _fmt(s: set) -> str:
    return ", ".join(f"{a}/{sc} ${amt}" for a, sc, amt in sorted(s)) or "—"


def table(checks: list[CaseCheck]) -> str:
    lines = ["| case | allocations | unallocated | metrics | ours | expected |",
             "|---|---|---|---|---|---|"]
    for c in checks:
        lines.append(
            f"| {c.case_id} | {'ok' if c.allocations_ok else 'FAIL'} | "
            f"{'ok' if c.unallocated_ok else 'FAIL'} ({c.unallocated:g} vs {c.expected_unallocated:g}) | "
            f"{'ok' if c.metrics_ok else f'{len(c.metric_issues)} issue(s)'} | "
            f"{_fmt(c.ours)} | {_fmt(c.expected)} |")
    passed = sum(c.passed for c in checks)
    lines.append(f"\nallocation pass: {passed}/{len(checks)}; decision_metrics pass: "
                 f"{sum(c.metrics_ok for c in checks)}/{len(checks)}")
    return "\n".join(lines)


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    ours = Path(argv[0]) if argv else CODE_DIR / "runs" / "sample_output.csv"
    with ours.open(encoding="utf-8", newline="") as fh:
        checks = compare(list(csv.DictReader(fh)))
    print(table(checks))
    for c in checks:
        for i in c.metric_issues:
            print(f"{c.case_id}: {i}")
    return 0 if all(c.passed for c in checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
