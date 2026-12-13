"""Retrieval tools: one as_of-filtered function per table.

Every function returns a :class:`Result` with the kept rows, their source IDs
(raw primary keys, never remapped) and counts of what was filtered out, so the
trace can record ``filtered_out: {after_as_of, superseded, ...}``.

Restatement rule: for tables with ``reported_on``, rows reported after
``as_of`` are dropped; among the rest, the latest ``reported_on`` wins per
natural key (e.g. (delivery_id, event) for outcomes). Losing rows are kept in
``Result.superseded`` for the measurement gate (phase 2), which may need an
earlier signed row when the latest one is a placeholder.

Dates are ISO ``YYYY-MM-DD`` strings throughout, so string comparison is date
comparison (checked for every date column in phase 1).
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence

from .loader import Dataset

Row = dict[str, Any]


@dataclass
class Result:
    table: str
    rows: list[Row]
    source_ids: list[str]
    filtered_out: dict[str, int] = field(default_factory=dict)
    superseded: list[Row] = field(default_factory=list)

    def __len__(self) -> int:
        return len(self.rows)

    def __iter__(self):
        return iter(self.rows)

    def trace(self, tool: str, **args: Any) -> dict[str, Any]:
        """Trace-schema entry (architecture §3)."""
        return {
            "tool": tool,
            "args": args,
            "row_ids_returned": list(self.source_ids),
            "filtered_out": {k: v for k, v in self.filtered_out.items() if v},
        }


def _placeholders(values: Sequence[Any]) -> str:
    return ",".join("?" * len(values))


def _unique(seq: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(seq))


def _select_in(ds: Dataset, db: str, table: str, column: str, values: Sequence[str],
               order_by: str) -> list[Row]:
    values = _unique(values)
    if not values:
        return []
    sql = (f"SELECT * FROM {table} WHERE {column} IN ({_placeholders(values)}) "
           f"ORDER BY {order_by}")
    return ds.query(db, sql, values)


def latest_by_key(rows: Iterable[Row], key: Callable[[Row], Any], as_of: str,
                  date_col: str = "reported_on") -> tuple[list[Row], list[Row], int]:
    """Drop rows dated after ``as_of``; keep the latest per key.

    Returns (winners, superseded, after_as_of_count). Raises if two rows share
    a key and a date, because "latest wins" would then be ambiguous.
    """
    best: dict[Any, Row] = {}
    superseded: list[Row] = []
    after = 0
    for row in rows:
        if row[date_col] > as_of:
            after += 1
            continue
        k = key(row)
        cur = best.get(k)
        if cur is None:
            best[k] = row
        elif row[date_col] == cur[date_col]:
            raise ValueError(f"ambiguous restatement for {k} on {row[date_col]}: "
                             f"{cur!r} vs {row!r}")
        elif row[date_col] > cur[date_col]:
            superseded.append(cur)
            best[k] = row
        else:
            superseded.append(row)
    return list(best.values()), superseded, after


# --------------------------------------------------------------------- scopes
def get_case_scopes(ds: Dataset, case_id: str, eligible_only: bool = False) -> Result:
    """Client scopes for a case (eligible and ineligible unless asked)."""
    rows = ds.query("case_scopes", "SELECT * FROM case_scopes WHERE case_id = ? "
                    "ORDER BY scope_id", [case_id])
    ineligible = sum(1 for r in rows if not r["eligible"])
    if eligible_only:
        rows = [r for r in rows if r["eligible"]]
    return Result("case_scopes", rows, [r["scope_id"] for r in rows],
                  {"ineligible": ineligible if eligible_only else 0})


def get_scopes(ds: Dataset, scope_ids: Sequence[str]) -> Result:
    rows = _select_in(ds, "case_scopes", "case_scopes", "scope_id", scope_ids, "scope_id")
    return Result("case_scopes", rows, [r["scope_id"] for r in rows])


# ------------------------------------------------------------------------ ads
def get_ads(ds: Dataset, ad_ids: Sequence[str] | None = None,
            campaign_id: str | None = None, source: str | None = None) -> Result:
    """Ad catalog rows. ``source`` is 'campaign' or 'peer'. No dates in this table."""
    clauses, params = [], []
    if ad_ids is not None:
        ad_ids = _unique(ad_ids)
        if not ad_ids:
            return Result("ads", [], [])
        clauses.append(f"ad_id IN ({_placeholders(ad_ids)})")
        params += ad_ids
    if campaign_id is not None:
        clauses.append("campaign_id = ?")
        params.append(campaign_id)
    if source is not None:
        clauses.append("ad_source = ?")
        params.append(source)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = ds.query("ads", f"SELECT * FROM ads {where} ORDER BY ad_id", params)
    return Result("ads", rows, [r["ad_id"] for r in rows])


# ----------------------------------------------------------------- deliveries
def get_deliveries(ds: Dataset, scope_ids: Sequence[str], as_of: str,
                   campaign_id: str | None = None) -> Result:
    """Deliveries in the given scopes dated on or before ``as_of``.

    Each row gains ``ad_source`` and ``ad_campaign_id`` from the ad catalog.
    With ``campaign_id`` set, only that campaign's own ads are kept (peer ads
    and ads of other campaigns are counted in ``filtered_out``).
    """
    raw = _select_in(ds, "delivery_report", "delivery_report", "scope_id",
                     scope_ids, "delivery_id")
    ads = {a["ad_id"]: a for a in get_ads(ds, [r["ad_id"] for r in raw]).rows}
    rows, after, peer, other = [], 0, 0, 0
    for r in raw:
        if r["delivery_date"] > as_of:
            after += 1
            continue
        ad = ads.get(r["ad_id"], {})
        r = {**r, "ad_source": ad.get("ad_source"), "ad_campaign_id": ad.get("campaign_id")}
        if campaign_id is not None:
            if r["ad_source"] != "campaign":
                peer += 1
                continue
            if r["ad_campaign_id"] != campaign_id:
                other += 1
                continue
        rows.append(r)
    return Result("delivery_report", rows, [r["delivery_id"] for r in rows],
                  {"after_as_of": after, "peer": peer, "other_campaign": other})


# ------------------------------------------------------------------- outcomes
def get_outcomes(ds: Dataset, delivery_ids: Sequence[str], as_of: str,
                 event: str | None = None, stage: str | None = None) -> Result:
    """Funnel and outcome snapshots; latest reported_on <= as_of per (delivery, event)."""
    raw = _select_in(ds, "outcome_reports", "outcome_reports", "delivery_id",
                     delivery_ids, "delivery_id, event, reported_on")
    other_event = 0
    if event is not None or stage is not None:
        kept = [r for r in raw if (event is None or r["event"] == event)
                and (stage is None or r["stage"] == stage)]
        other_event = len(raw) - len(kept)
        raw = kept
    rows, superseded, after = latest_by_key(raw, lambda r: (r["delivery_id"], r["event"]), as_of)
    return Result("outcome_reports", rows, [r["report_id"] for r in rows],
                  {"after_as_of": after, "superseded": len(superseded),
                   "other_event_or_stage": other_event}, superseded)


# ------------------------------------------------------------------ secondary
def get_secondary(ds: Dataset, delivery_ids: Sequence[str], as_of: str,
                  metric: str | None = None) -> Result:
    """Secondary metrics; latest reported_on <= as_of per (delivery, metric)."""
    raw = _select_in(ds, "secondary_reports", "secondary_reports", "delivery_id",
                     delivery_ids, "delivery_id, metric, reported_on")
    other_metric = 0
    if metric is not None:
        kept = [r for r in raw if r["metric"] == metric]
        other_metric = len(raw) - len(kept)
        raw = kept
    rows, superseded, after = latest_by_key(raw, lambda r: (r["delivery_id"], r["metric"]), as_of)
    return Result("secondary_reports", rows, [r["report_id"] for r in rows],
                  {"after_as_of": after, "superseded": len(superseded),
                   "other_metric": other_metric}, superseded)


# ------------------------------------------------------------------ ad limits
def get_ad_limit_rows(ds: Dataset, scope_ids: Sequence[str], as_of: str,
                      ad_ids: Sequence[str] | None = None) -> Result:
    """All limit rows reported on or before ``as_of`` (no 'latest wins' here).

    Selection (effective_on <= deadline, latest per (scope, ad)) lives in
    ``limits.py`` because it needs the decision deadline as well.
    """
    raw = _select_in(ds, "ad_limits", "ad_limits", "scope_id", scope_ids,
                     "scope_id, ad_id, reported_on, limit_id")
    if ad_ids is not None:
        wanted = set(ad_ids)
        raw = [r for r in raw if r["ad_id"] in wanted]
    rows = [r for r in raw if r["reported_on"] <= as_of]
    return Result("ad_limits", rows, [r["limit_id"] for r in rows],
                  {"after_as_of": len(raw) - len(rows)})


# ------------------------------------------------------------------- A/B tests
def get_ab_tests(ds: Dataset, delivery_ids: Sequence[str], as_of: str) -> Result:
    """Every arm row of any comparison that touches one of ``delivery_ids``.

    Arms may include deliveries outside the case's scopes; they are returned
    so both arms can be read. Rows reported after ``as_of`` are dropped. Source
    IDs are the comparison IDs (``ab-test_``); arm IDs stay on the rows.
    """
    hits = _select_in(ds, "ab_tests", "ab_tests", "delivery_id", delivery_ids,
                      "comparison_id")
    comparison_ids = _unique(r["comparison_id"] for r in hits)
    raw = _select_in(ds, "ab_tests", "ab_tests", "comparison_id", comparison_ids,
                     "comparison_id, arm_id, delivery_id")
    rows = [r for r in raw if r["reported_on"] <= as_of]
    return Result("ab_tests", rows, _unique(r["comparison_id"] for r in rows),
                  {"after_as_of": len(raw) - len(rows)})


# -------------------------------------------------------------- video segments
def get_video_segments(ds: Dataset, delivery_ids: Sequence[str], as_of: str) -> Result:
    """Segment rows; latest reported_on <= as_of per (delivery, start_ms, end_ms)."""
    raw = _select_in(ds, "video_segment_metrics", "video_segment_metrics", "delivery_id",
                     delivery_ids, "delivery_id, segment_start_ms, reported_on")
    rows, superseded, after = latest_by_key(
        raw, lambda r: (r["delivery_id"], r["segment_start_ms"], r["segment_end_ms"]), as_of)
    rows.sort(key=lambda r: (r["delivery_id"], r["segment_start_ms"]))
    return Result("video_segment_metrics", rows, [r["segment_report_id"] for r in rows],
                  {"after_as_of": after, "superseded": len(superseded)}, superseded)


# ------------------------------------------------------------- peer benchmarks
def get_peer_benchmarks(ds: Dataset, campaign_id: str, as_of: str) -> dict[str, Result]:
    """Peer ads linked to the client campaign, with their deliveries, scopes,
    outcomes and secondary rows (all as_of-filtered).

    Whether a peer is a *comparable* benchmark (same goal, audience, window)
    is decided later by ``comparability_check``; this only retrieves.
    """
    ads = get_ads(ds, campaign_id=campaign_id, source="peer")
    raw = _select_in(ds, "delivery_report", "delivery_report", "ad_id", ads.source_ids,
                     "delivery_id")
    kept = [r for r in raw if r["delivery_date"] <= as_of]
    deliveries = Result("delivery_report", kept, [r["delivery_id"] for r in kept],
                        {"after_as_of": len(raw) - len(kept)})
    scopes = get_scopes(ds, [r["scope_id"] for r in kept])
    return {
        "ads": ads,
        "deliveries": deliveries,
        "scopes": scopes,
        "outcomes": get_outcomes(ds, deliveries.source_ids, as_of),
        "secondary": get_secondary(ds, deliveries.source_ids, as_of),
    }


# ------------------------------------------------------ reference deliveries
def reference_kind(row: Row, case_id: str | None) -> str:
    """How a delivery relates to a case: 'peer' (peer ad), 'archive' (campaign
    ad in a scope with no case), 'client' (a scope of this case, eligible or
    not) or 'other_case'. In the scored set the 57 named references are 40
    client (all in ineligible scopes) and 17 peer."""
    if row.get("ad_source") == "peer":
        return "peer"
    scope_case = (row.get("scope") or {}).get("case_id")
    if scope_case is None:
        return "archive"
    return "client" if scope_case == case_id else "other_case"


def get_deliveries_by_id(ds: Dataset, delivery_ids: Sequence[str], as_of: str,
                         case_id: str | None = None) -> Result:
    """Deliveries named directly (e.g. a benchmark question's reference
    extract), dated on or before ``as_of``, whatever scope they sit in.

    Each row gains ``ad_source``, ``ad_campaign_id``, ``scope`` (the full
    case_scopes row, including scopes with no case_id) and, with ``case_id``,
    ``reference_kind``. IDs absent from delivery_report count as ``unknown_id``.
    """
    wanted = _unique(delivery_ids)
    raw = _select_in(ds, "delivery_report", "delivery_report", "delivery_id", wanted,
                     "delivery_id")
    ads = {a["ad_id"]: a for a in get_ads(ds, [r["ad_id"] for r in raw]).rows}
    scopes = {s["scope_id"]: s for s in get_scopes(ds, [r["scope_id"] for r in raw]).rows}
    rows, after = [], 0
    for r in raw:
        if r["delivery_date"] > as_of:
            after += 1
            continue
        ad = ads.get(r["ad_id"], {})
        r = {**r, "ad_source": ad.get("ad_source"), "ad_campaign_id": ad.get("campaign_id"),
             "scope": scopes.get(r["scope_id"])}
        if case_id is not None:
            r["reference_kind"] = reference_kind(r, case_id)
        rows.append(r)
    return Result("delivery_report", rows, [r["delivery_id"] for r in rows],
                  {"after_as_of": after, "unknown_id": len(wanted) - len(raw)})


def get_reference_evidence(ds: Dataset, delivery_ids: Sequence[str], as_of: str,
                           case_id: str | None = None) -> dict[str, Result]:
    """Named reference deliveries plus their scopes, outcomes and secondary
    rows, all as_of-filtered (same restatement rule as every other table)."""
    deliveries = get_deliveries_by_id(ds, delivery_ids, as_of, case_id)
    ids = deliveries.source_ids
    return {
        "deliveries": deliveries,
        "scopes": get_scopes(ds, [r["scope_id"] for r in deliveries.rows]),
        "outcomes": get_outcomes(ds, ids, as_of),
        "secondary": get_secondary(ds, ids, as_of),
    }


def source_id_counts(results: Iterable[Result]) -> Counter:
    """Helper for traces/tests: how many IDs each table contributed."""
    c: Counter = Counter()
    for r in results:
        c[r.table] += len(r.source_ids)
    return c
