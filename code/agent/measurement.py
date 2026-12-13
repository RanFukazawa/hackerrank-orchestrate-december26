"""Measurement gate (architecture §2.1, §2.2, R3, R22).

Maps ``outcome_reports.measurement_definition`` text to an *effect* before
any metric is computed, and checks secondary ``window_days`` against an
expected window.

Effects (one per phrase rule, first match wins):

- ``usable``          blank, plain, signed or reconciled definitions. The
                      status is left as the row implies (count NULL ->
                      pending, otherwise confirmed): the gate changes nothing.
- ``pending``         the definition says a review or reconciliation is
                      still open.
- ``partial_window``  the definition says the final day is incomplete or the
                      export covers only part of a day.
- ``unavailable``     placeholder, dashboard export, provisional or
                      planning-deck row. If an earlier row for the same
                      (delivery, event), reported on or before ``as_of`` and
                      ``usable`` with a count, exists in ``Result.superseded``,
                      the newest such row is used instead (``fallback``), and
                      the decision records which row and why.

Rules match phrases, not whole strings: the 166 distinct definition texts
(plus NULL on 4,049 of 4,571 rows) differ mostly by dates, ad IDs and
exclusion lists; they collapse to 50 normalized phrases. The
listing and the hand-check live in ``docs/phase2_measurement_definitions.md``
(``scripts/phase2_listings.py``).

Secondary window: no campaign brief states a window for a secondary metric
(the only brief window, campaign_06's "seven-day activation window", is about
the primary). The expected window therefore comes from the metric name
(``seven_day_uninstall_rate`` -> 7) or an explicit argument; a row whose
``window_days`` is shorter is ``partial_window``.

This module never sees the question type (it must not import ``rules``).
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable

from . import readings
from .extract import extract_reference_delivery_ids
from .loader import Dataset, Request
from .retrieval import (Result, get_case_scopes, get_deliveries, get_outcomes,
                        get_peer_benchmarks, get_reference_evidence, get_secondary)

Row = dict[str, Any]

USABLE, PENDING, PARTIAL, UNAVAILABLE = "usable", "pending", "partial_window", "unavailable"
EFFECTS: tuple[str, ...] = (USABLE, PENDING, PARTIAL, UNAVAILABLE)
STATUSES: tuple[str, ...] = ("confirmed", "pending", "partial_window", "unavailable")


@dataclass(frozen=True)
class PhraseRule:
    key: str
    effect: str
    pattern: str
    note: str

    @property
    def rx(self) -> re.Pattern:
        return _COMPILED[self.key]


# Order matters: the first matching rule wins. "Operational dashboard export
# ... pending model checks" must hit the unavailable rule before any pending
# one, so pending patterns are specific phrases, never the bare word.
PHRASE_RULES: tuple[PhraseRule, ...] = (
    PhraseRule("dashboard_placeholder", UNAVAILABLE, r"\bdashboard placeholder\b",
               "placeholder; the signed qualifying outcome report controls the decision"),
    PhraseRule("operational_dashboard_export", UNAVAILABLE, r"\boperational dashboard export\b",
               "rolling dashboard export with repeat submissions and unchecked rows"),
    PhraseRule("provisional_rows", UNAVAILABLE, r"\bprovisional\b",
               "provisional session rows; previews and migrated drafts may repeat"),
    PhraseRule("planning_attribution", UNAVAILABLE, r"\bplanning (?:deck|attribution)\b",
               "planning-deck credit, not a measured count; confirm in delivery and outcome reports"),
    PhraseRule("review_open", PENDING, r"\breview (?:is )?still open\b",
               "qualification review still open"),
    PhraseRule("reconciliation_pending", PENDING, r"\breconciliation (?:is )?pending\b",
               "reconciliation still pending"),
    PhraseRule("final_day_incomplete", PARTIAL,
               r"\bfinal day is (?:incomplete|a partial export)\b",
               "final day of the reporting window is incomplete"),
    PhraseRule("partial_day_export", PARTIAL, r"\bonly the first \w+ hours of the following day\b",
               "export covers part of the last day"),
    PhraseRule("signed_or_reconciled", USABLE,
               r"^signed\b|\breconcil(?:ed|iation)\b|^final (?:unique|attributed)\b",
               "signed, reconciled or final count"),
    PhraseRule("proxy_count", USABLE,
               r"^(?:paid outbound clicks|all counted interactions|tracked starts|"
               r"attributed new|eligible first delivery attempts|numerator for)\b",
               "funnel/proxy count definition (clicks, interactions, starts, installs)"),
    PhraseRule("plain_definition", USABLE, r".",
               "plain definition of the counted event"),
)
BLANK_RULE = PhraseRule("blank", USABLE, r"^$", "no definition")
RULES_BY_KEY: dict[str, PhraseRule] = {r.key: r for r in PHRASE_RULES + (BLANK_RULE,)}
_COMPILED = {r.key: re.compile(r.pattern, re.I) for r in RULES_BY_KEY.values()}


_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_ID = re.compile(r"\b(ad|delivery|scope|campaign|case)_\d+\b")
_NUM = re.compile(r"\d+")
_EXCLUSIONS = re.compile(r"\bExclusions include [^.]+\.")
_BRAND_OUTCOME = re.compile(r"^.{1,40}? campaign outcome\. ")


def normalize(text: str | None) -> str:
    """Grouping key: dates -> <DATE>, IDs -> ad_N, other numbers -> N, the
    exclusion list of a signed review -> <LIST>, a leading "<Brand> campaign
    outcome." -> "<BRAND> campaign outcome."."""
    t = " ".join((text or "").split())
    t = _DATE.sub("<DATE>", t)
    t = _ID.sub(lambda m: f"{m.group(1)}_N", t)
    t = _EXCLUSIONS.sub("Exclusions include <LIST>.", t)
    t = _BRAND_OUTCOME.sub("<BRAND> campaign outcome. ", t)
    return _NUM.sub("N", t)


def classify_definition(text: str | None) -> PhraseRule:
    t = " ".join((text or "").split())
    if not t:
        return BLANK_RULE
    for rule in PHRASE_RULES:
        if rule.rx.search(t):
            return rule
    raise AssertionError("plain_definition matches any non-empty text")  # pragma: no cover


def definition_effect(text: str | None) -> str:
    return classify_definition(text).effect


def base_status(value: Any) -> str:
    """Status before the gate: a NULL value is pending, anything else confirmed."""
    return "pending" if value is None else "confirmed"


# ------------------------------------------------------------------ outcomes
@dataclass(frozen=True)
class GateDecision:
    delivery_id: str
    event: str
    latest: Row                 # latest row on or before as_of (what retrieval kept)
    used: Row | None            # row whose count feeds metrics; None when nothing usable
    rule: str                   # phrase rule of the latest row
    effect: str
    status: str                 # confirmed / pending / partial_window / unavailable
    base: str                   # status the row implies without the gate
    fallback: bool = False
    reason: str = ""

    @property
    def changed(self) -> bool:
        return self.status != self.base or self.used is not self.latest

    @property
    def count(self) -> int | None:
        """Count of the used row for confirmed and partial_window (the output
        contract still reports a partial value); None for pending/unavailable."""
        if self.used is None or self.status not in ("confirmed", "partial_window"):
            return None
        return self.used["count"]

    def trace(self) -> dict[str, Any]:
        out = {"delivery_id": self.delivery_id, "event": self.event,
               "latest": self.latest["report_id"], "rule": self.rule,
               "effect": self.effect, "status": self.status}
        if self.fallback:
            out["used"] = self.used["report_id"] if self.used else None
            out["reason"] = self.reason
        elif self.effect != USABLE:
            out["reason"] = self.reason
        return out


def _usable_fallback(candidates: Iterable[Row], as_of: str) -> Row | None:
    ok = [r for r in candidates if r["reported_on"] <= as_of and r["count"] is not None
          and readings.current().definition(r.get("measurement_definition")).effect == USABLE]
    return max(ok, key=lambda r: r["reported_on"]) if ok else None


def gate_outcome_row(row: Row, superseded: Iterable[Row], as_of: str) -> GateDecision:
    rule = readings.current().definition(row.get("measurement_definition"))
    base = base_status(row["count"])
    common = dict(delivery_id=row["delivery_id"], event=row["event"], latest=row,
                  rule=rule.key, effect=rule.effect, base=base)
    if rule.effect == USABLE:
        return GateDecision(used=row, status=base, **common)
    if rule.effect == PENDING:
        return GateDecision(used=row, status="pending", reason=rule.note, **common)
    if rule.effect == PARTIAL:
        # A NULL count is still pending; the window only matters for a value.
        status = "pending" if row["count"] is None else "partial_window"
        return GateDecision(used=row, status=status, reason=rule.note, **common)
    prior = _usable_fallback(superseded, as_of)
    if prior is None:
        return GateDecision(used=None, status="unavailable",
                            reason=f"{rule.note}; no earlier usable row on or before {as_of}",
                            **common)
    why = (f"{row['report_id']} ({row['reported_on']}) is {rule.key}; using "
           f"{prior['report_id']} ({prior['reported_on']}), the newest usable row "
           f"on or before {as_of}")
    return GateDecision(used=prior, status=base_status(prior["count"]), fallback=True,
                        reason=why, **common)


def gate_outcomes(result: Result, as_of: str) -> list[GateDecision]:
    """One decision per kept (delivery, event) row of a ``get_outcomes`` result."""
    if result.table != "outcome_reports":
        raise ValueError(f"gate_outcomes needs outcome_reports, got {result.table}")
    earlier: dict[tuple[str, str], list[Row]] = defaultdict(list)
    for r in result.superseded:
        earlier[(r["delivery_id"], r["event"])].append(r)
    return [gate_outcome_row(r, earlier[(r["delivery_id"], r["event"])], as_of)
            for r in result.rows]


# ----------------------------------------------------------------- secondary
_WORD_NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
             "eight": 8, "nine": 9, "ten": 10, "fourteen": 14, "thirty": 30}
_METRIC_WINDOW = re.compile(r"(?:^|_)(\d+|[a-z]+)_day(?:_|$)")


def expected_window_days(metric: str) -> int | None:
    """Window stated by the metric name ('seven_day_uninstall_rate' -> 7), else None."""
    m = _METRIC_WINDOW.search(metric)
    if not m:
        return None
    n = m.group(1)
    return int(n) if n.isdigit() else _WORD_NUM.get(n)


@dataclass(frozen=True)
class SecondaryDecision:
    delivery_id: str
    metric: str
    row: Row
    status: str
    base: str
    expected_window_days: int | None
    reason: str = ""

    @property
    def changed(self) -> bool:
        return self.status != self.base

    def trace(self) -> dict[str, Any]:
        out = {"delivery_id": self.delivery_id, "metric": self.metric,
               "report": self.row["report_id"], "status": self.status,
               "window_days": self.row["window_days"]}
        if self.reason:
            out["reason"] = self.reason
        return out


def gate_secondary_row(row: Row, expected: int | None = None) -> SecondaryDecision:
    if expected is None:
        expected = expected_window_days(row["metric"])
    base = base_status(row["numerator"])
    status, reason = base, ""
    if base == "confirmed" and not row["denominator"]:
        # numerator present (CHECK: then denominator is not NULL), denominator 0
        status, reason = "unavailable", "zero denominator"
    elif base == "confirmed" and expected is not None and row["window_days"] < expected:
        status = "partial_window"
        reason = f"window_days {row['window_days']} < expected {expected}"
    return SecondaryDecision(row["delivery_id"], row["metric"], row, status, base, expected, reason)


def gate_secondary(result: Result, expected: int | dict[str, int] | None = None
                   ) -> list[SecondaryDecision]:
    """One decision per kept secondary row. ``expected`` overrides the
    metric-name window (an int for all metrics, or a per-metric dict)."""
    if result.table != "secondary_reports":
        raise ValueError(f"gate_secondary needs secondary_reports, got {result.table}")
    out = []
    for r in result.rows:
        exp = expected.get(r["metric"]) if isinstance(expected, dict) else expected
        out.append(gate_secondary_row(r, exp))
    return out


# ----------------------------------------------------------------- per case
# Source labels by the ad behind a delivery (ad_source + campaign_id).
CAMPAIGN_AD, PEER_AD, OTHER_CAMPAIGN_AD = "campaign", "peer", "other_campaign"


def ad_label(delivery: Row, campaign_id: str) -> str:
    """'campaign' (this client campaign's own ad), 'peer' or 'other_campaign'."""
    if delivery.get("ad_source") == "peer":
        return PEER_AD
    if delivery.get("ad_campaign_id") not in (None, campaign_id):
        return OTHER_CAMPAIGN_AD
    return CAMPAIGN_AD


@dataclass
class CaseGate:
    case_id: str
    as_of: str
    outcomes: list[GateDecision] = field(default_factory=list)
    secondary: list[SecondaryDecision] = field(default_factory=list)
    # report_id -> campaign / peer / other_campaign (the ad behind the row),
    # including the earlier row a fallback used
    sources: dict[str, str] = field(default_factory=dict)
    # report_id -> client / peer / reference (how the row was retrieved)
    groups: dict[str, str] = field(default_factory=dict)

    def status_counts(self) -> Counter:
        c = Counter(d.status for d in self.outcomes)
        c.update(f"secondary:{d.status}" for d in self.secondary)
        return c


def gate_case(ds: Dataset, req: Request) -> CaseGate:
    """Gate every outcome and secondary row a case can see at ``as_of``: its
    own scopes (eligible or not), its peer benchmarks and any reference
    deliveries named in the question. Each row is gated once."""
    as_of = req.as_of
    scopes = get_case_scopes(ds, req.case_id)
    client = get_deliveries(ds, scopes.source_ids, as_of)
    groups: list[tuple[str, list[Row]]] = [("client", client.rows)]
    peers = get_peer_benchmarks(ds, req.campaign_id, as_of)
    # peer deliveries come from peer ads only (get_ads(..., source="peer"))
    groups.append(("peer", [{**r, "ad_source": "peer"} for r in peers["deliveries"].rows]))
    refs = extract_reference_delivery_ids(req.question)
    if refs:
        ev = get_reference_evidence(ds, refs, as_of, req.case_id)
        groups.append(("reference", ev["deliveries"].rows))

    cg = CaseGate(req.case_id, as_of)
    seen: set[str] = set()
    for group, rows in groups:
        rows = [r for r in rows if r["delivery_id"] not in seen]
        seen.update(r["delivery_id"] for r in rows)
        if not rows:
            continue
        label = {r["delivery_id"]: ad_label(r, req.campaign_id) for r in rows}
        ids = list(label)

        def tag(report_id: str, delivery_id: str) -> None:
            cg.sources[report_id] = label[delivery_id]
            cg.groups[report_id] = group

        for d in gate_outcomes(get_outcomes(ds, ids, as_of), as_of):
            cg.outcomes.append(d)
            tag(d.latest["report_id"], d.delivery_id)
            if d.fallback and d.used is not None:
                tag(d.used["report_id"], d.delivery_id)
        for d in gate_secondary(get_secondary(ds, ids, as_of)):
            cg.secondary.append(d)
            tag(d.row["report_id"], d.delivery_id)
    return cg
