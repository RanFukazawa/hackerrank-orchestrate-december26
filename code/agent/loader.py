"""Loader: read-only SQLite connections, request CSVs and parsed campaign briefs.

Nothing in this module writes to ``dataset/``. Every SQLite file is opened with
``mode=ro`` through a URI, plus ``PRAGMA query_only`` as a second guard.
"""
from __future__ import annotations

import csv
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

REPO_ROOT = Path(__file__).resolve().parents[2]
DATASET_DIR = REPO_ROOT / "dataset"

# The dataset ships 8 SQLite files (architecture.md says "9 DBs"; the ninth
# source-ID prefix, ``case_``, comes from the request CSV, not a database).
DB_NAMES: tuple[str, ...] = (
    "ab_tests",
    "ad_limits",
    "ads",
    "case_scopes",
    "delivery_report",
    "outcome_reports",
    "secondary_reports",
    "video_segment_metrics",
)

SCORED_REQUESTS = "marketing_requests.csv"
SAMPLE_REQUESTS = "sample_marketing_requests.csv"

_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "seventy-two": 72,
}


def connect_ro(path: Path) -> sqlite3.Connection:
    """Open one SQLite file strictly read-only."""
    if not path.exists():  # mode=ro would fail anyway; fail with a clear message
        raise FileNotFoundError(path)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _num(text: str | None) -> float | int | None:
    """'160' -> 160, '160.0' -> 160, '0.70' -> 0.7, '' -> None."""
    if text is None:
        return None
    text = text.strip()
    if not text:
        return None
    value = float(text)
    return int(value) if value.is_integer() else value


@dataclass(frozen=True)
class Request:
    case_id: str
    campaign_id: str
    question: str
    as_of: str               # ISO date, the evidence cutoff
    decision_deadline: str   # ISO date
    budget_usd: float | int
    objective: str           # cost_per_outcome | net_value | max_confirmed_outcomes
    success_event: str
    outcome_value_usd: float | int | None
    incentive_cost_usd: float | int | None
    secondary_metric: str
    secondary_operator: str  # '<=' or '>='
    secondary_limit_pct: float | int
    raw: dict[str, str] = field(repr=False, compare=False, hash=False)

    @classmethod
    def from_row(cls, row: dict[str, str]) -> "Request":
        return cls(
            case_id=row["case_id"].strip(),
            campaign_id=row["campaign_id"].strip(),
            question=row["question"],
            as_of=row["as_of"].strip(),
            decision_deadline=row["decision_deadline"].strip(),
            budget_usd=_num(row["budget_usd"]),
            objective=row["objective"].strip(),
            success_event=row["success_event"].strip(),
            outcome_value_usd=_num(row.get("outcome_value_usd")),
            incentive_cost_usd=_num(row.get("incentive_cost_usd")),
            secondary_metric=row["secondary_metric"].strip(),
            secondary_operator=row["secondary_operator"].strip(),
            secondary_limit_pct=_num(row["secondary_limit_pct"]),
            raw=dict(row),
        )


@dataclass(frozen=True)
class Brief:
    campaign_id: str
    slug: str                      # file stem, e.g. "amazon"
    brand: str
    title: str
    about: str
    primary_metric: str
    qualifying_outcome: str
    total_budget_usd: int | float | None
    testing_allowance_usd: int | float | None
    decision_deadline_text: str
    deadline_days: float | None    # "Within four days" -> 4, "72 hours" -> 3
    path: Path = field(repr=False, compare=False)


_BULLET = re.compile(r"^-\s+\*\*(?P<key>[^*]+)\*\*\s*(?P<val>.*)$")
_USD = re.compile(r"USD\s*([\d,]+(?:\.\d+)?)")
_WITHIN = re.compile(
    r"Within\s+(?P<n>\d+|[a-z-]+)\s+(?P<unit>days?|hours?)", re.IGNORECASE
)


def _usd(text: str) -> int | float | None:
    m = _USD.search(text)
    return _num(m.group(1).replace(",", "")) if m else None


def _deadline_days(text: str) -> float | None:
    m = _WITHIN.search(text)
    if not m:
        return None
    raw = m.group("n").lower()
    n = int(raw) if raw.isdigit() else _NUMBER_WORDS.get(raw)
    if n is None:
        return None
    return n / 24 if m.group("unit").lower().startswith("hour") else float(n)


def parse_brief(path: Path) -> Brief:
    """Parse one campaign brief. Raises ValueError if a required field is missing."""
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    heading = next((l[2:].strip() for l in lines if l.startswith("# ")), "")
    brand, _, title = heading.partition(" · ")

    fields: dict[str, str] = {}
    for line in lines:
        m = _BULLET.match(line.strip())
        if m:
            fields[m.group("key").strip().lower()] = m.group("val").strip()

    about_lines: list[str] = []
    in_about = False
    for line in lines:
        if line.startswith("## "):
            in_about = line.strip().lower() == "## what the campaign is about"
            continue
        if in_about and line.strip():
            about_lines.append(line.strip())

    campaign_id = fields.get("campaign id", "").strip("` ")
    required = ["campaign id", "primary metric", "qualifying outcome",
                "total budget", "testing allowance", "decision deadline"]
    missing = [k for k in required if not fields.get(k)]
    if missing or not campaign_id:
        raise ValueError(f"{path.name}: missing brief fields {missing}")

    return Brief(
        campaign_id=campaign_id,
        slug=path.stem,
        brand=brand.strip(),
        title=title.strip(),
        about=" ".join(about_lines),
        primary_metric=fields["primary metric"],
        qualifying_outcome=fields["qualifying outcome"],
        total_budget_usd=_usd(fields["total budget"]),
        testing_allowance_usd=_usd(fields["testing allowance"]),
        decision_deadline_text=fields["decision deadline"],
        deadline_days=_deadline_days(fields["decision deadline"]),
        path=path,
    )


def load_requests(path: Path) -> list[Request]:
    with path.open(newline="", encoding="utf-8") as fh:
        return [Request.from_row(row) for row in csv.DictReader(fh)]


class Dataset:
    """All inputs for a run. Use as a context manager or call ``close()``."""

    def __init__(self, dataset_dir: Path | str = DATASET_DIR):
        self.dir = Path(dataset_dir)
        self.dbs: dict[str, sqlite3.Connection] = {
            name: connect_ro(self.dir / f"{name}.sqlite") for name in DB_NAMES
        }
        self.requests: list[Request] = load_requests(self.dir / SCORED_REQUESTS)
        self.sample_requests: list[Request] = load_requests(self.dir / SAMPLE_REQUESTS)
        self.briefs: dict[str, Brief] = {}
        for p in sorted((self.dir / "campaign_briefs").glob("*.md")):
            brief = parse_brief(p)
            if brief.campaign_id in self.briefs:
                raise ValueError(f"duplicate brief for {brief.campaign_id}: {p.name}")
            self.briefs[brief.campaign_id] = brief
        self._by_case: dict[str, Request] = {}
        for r in self.sample_requests + self.requests:
            if r.case_id in self._by_case:
                raise ValueError(f"duplicate case_id {r.case_id}")
            self._by_case[r.case_id] = r

    # -- access ---------------------------------------------------------
    def request(self, case_id: str) -> Request:
        return self._by_case[case_id]

    def brief(self, campaign_id: str) -> Brief:
        return self.briefs[campaign_id]

    def query(self, db: str, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in self.dbs[db].execute(sql, tuple(params))]

    def media_path(self, media_path: str) -> Path | None:
        return (self.dir / media_path) if media_path else None

    # -- lifecycle ------------------------------------------------------
    def close(self) -> None:
        for conn in self.dbs.values():
            conn.close()
        self.dbs.clear()

    def __enter__(self) -> "Dataset":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


_SHARED: Dataset | None = None


def shared_dataset() -> Dataset:
    """One process-wide Dataset (tests and scripts reuse it)."""
    global _SHARED
    if _SHARED is None:
        _SHARED = Dataset()
    return _SHARED
