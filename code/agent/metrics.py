"""Metric engine (architecture §2, R6, R7, R16, R21).

For one request: every campaign ad delivered in the case's client scopes
(eligible and ineligible), pooled per (scope, ad), with

- the primary metric for the request's objective, from gated outcome rows of
  ``success_event`` at stage ``outcome``;
- the secondary rate for ``secondary_metric``, from gated secondary rows, and
  the limit check;
- a status per metric taken from the measurement gate;
- every other outcome row on the pair's deliveries (funnel counts, proxy and
  planning-deck rows) kept as ``claims``: citable, never the primary.

Pooling (R7): spend, outcomes, numerator and denominator are summed across
the pair's deliveries; every delivery_id and report_id is kept.
Mixed rule (R21): if any part is pending, the pooled metric is pending with
value null; the settled parts appear in ``parts`` (trace) only.
Status precedence for a pool: pending > unavailable > partial_window > confirmed.

This module never sees the question type (it must not import ``rules``).
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from .extract import extract_per_ad_values
from .limits import select_case_limits
from .loader import Dataset, Request
from .measurement import (GateDecision, SecondaryDecision, classify_definition,
                          gate_outcomes, gate_secondary)
from .retrieval import get_case_scopes, get_deliveries, get_outcomes, get_secondary

Row = dict[str, Any]

PRIMARY_UNITS = {"cost_per_outcome": "USD", "net_value": "USD", "max_confirmed_outcomes": "count"}
STATUS_ORDER = ("pending", "unavailable", "partial_window", "confirmed")  # first present wins
VALUED = ("confirmed", "partial_window")   # statuses that carry a value


def pool_status(statuses: list[str]) -> str:
    for s in STATUS_ORDER:
        if s in statuses:
            return s
    return "unavailable"   # no parts at all


def r2(x: float | None) -> float | None:
    return None if x is None else round(x + 0.0, 2)


@dataclass
class Metric:
    name: str
    value: float | int | None
    unit: str
    status: str
    reason: str = ""

    def as_json(self) -> dict[str, Any]:
        return {"name": self.name, "value": self.value, "unit": self.unit, "status": self.status}


@dataclass
class SecondaryMetric(Metric):
    operator: str = "<="
    limit: float | int | None = None
    meets_limit: bool | None = None
    numerator: int | None = None
    denominator: int | None = None

    def as_json(self) -> dict[str, Any]:
        return {**super().as_json(), "operator": self.operator, "limit": self.limit,
                "meets_limit": self.meets_limit}


@dataclass
class PairMetrics:
    case_id: str
    ad_id: str
    scope_id: str
    eligible: bool
    delivery_ids: list[str]
    report_ids: list[str]          # outcome rows used + secondary rows, in delivery order
    spend_usd: float
    qualifying_outcomes: int | None
    primary: Metric
    secondary: SecondaryMetric
    claims: list[dict[str, Any]] = field(default_factory=list)
    parts: list[dict[str, Any]] = field(default_factory=list)   # per-delivery trace

    @property
    def mixed(self) -> bool:
        """Some parts settled and some pending (R21)."""
        st = {p["primary_status"] for p in self.parts}
        return "pending" in st and len(st) > 1

    @property
    def fundable_metric(self) -> bool:
        return self.primary.status == "confirmed" and self.secondary.meets_limit is True

    def as_json(self) -> dict[str, Any]:
        """One decision_metrics_json object."""
        return {"ad_variant_id": self.ad_id, "scope": {"scope_id": self.scope_id},
                "spend_usd": self.spend_usd, "qualifying_outcomes": self.qualifying_outcomes,
                "primary": self.primary.as_json(), "secondary": self.secondary.as_json()}


# -------------------------------------------------------------- value terms
def value_terms(req: Request, limit_contribution: dict[tuple[str, str], float] | None = None
                ) -> tuple[dict | float | None, float, str]:
    """(value, incentive, source), first source that gives terms wins:

    1. request columns: one number (``outcome_value_usd``) for every ad;
    2. question per-ad terms: ``{ad_id: value}``;
    3. ad_limits contribution: ``{(scope_id, ad_id): contribution_usd}`` from
       the selected limit row of each pair (signed reservation terms, stated
       "before the per-order incentive", so the request incentive still applies);
    4. None.
    """
    incentive = req.incentive_cost_usd or 0
    if req.outcome_value_usd is not None:
        return req.outcome_value_usd, incentive, "request columns"
    per_ad = extract_per_ad_values(req.question)
    if per_ad:
        return per_ad, incentive, "question per-ad terms"
    if limit_contribution:
        return dict(limit_contribution), incentive, "ad_limits contribution"
    return None, incentive, "no value terms"


def limit_contributions(ds: Dataset, req: Request, scope_ids) -> dict[tuple[str, str], float]:
    """contribution_usd of the selected ad_limits row per (scope, ad), where stated."""
    sels, _ = select_case_limits(ds, req, scope_ids)
    return {pair: sel.reading["contribution_usd"] for pair, sel in sels.items()
            if sel.selected and sel.reading.get("contribution_usd") is not None}


def pair_value(value, value_source: str, scope_id: str, ad_id: str):
    """The value terms of one pair, in the form ``primary_value`` reads."""
    if value_source == "ad_limits contribution":
        v = value.get((scope_id, ad_id))
        return None if v is None else {ad_id: v}
    return value


# -------------------------------------------------------------------- core
def primary_value(objective: str, spend: float, outcomes: int, ad_id: str,
                  value: dict[str, float] | float | None, incentive: float
                  ) -> tuple[float | int | None, str]:
    if objective == "cost_per_outcome":
        if outcomes == 0:
            return None, "zero outcomes"
        return r2(spend / outcomes), ""
    if objective == "net_value":
        v = value.get(ad_id) if isinstance(value, dict) else value
        if v is None:
            return None, "no value terms for this ad"
        return r2((v - incentive) * outcomes - spend), ""
    if objective == "max_confirmed_outcomes":
        return outcomes, ""
    raise ValueError(f"unknown objective {objective!r}")


def limit_check(rate: float, operator: str, limit: float) -> bool:
    if operator == "<=":
        return rate <= limit
    if operator == ">=":
        return rate >= limit
    raise ValueError(f"unknown operator {operator!r}")


def _claim(d: GateDecision) -> dict[str, Any]:
    row = d.used or d.latest
    return {"report_id": row["report_id"], "delivery_id": d.delivery_id, "event": d.event,
            "stage": row["stage"], "count": row["count"], "rule": d.rule, "status": d.status}


def compute_case_metrics(ds: Dataset, req: Request) -> list[PairMetrics]:
    """PairMetrics for every (scope, campaign ad) with a delivery on or before as_of."""
    as_of = req.as_of
    scopes = get_case_scopes(ds, req.case_id)
    eligible = {s["scope_id"]: bool(s["eligible"]) for s in scopes.rows}
    deliveries = get_deliveries(ds, scopes.source_ids, as_of, campaign_id=req.campaign_id)
    ids = deliveries.source_ids

    # all outcome rows on these deliveries, gated once; split primary vs claims
    gated = gate_outcomes(get_outcomes(ds, ids, as_of), as_of)
    prim: dict[str, GateDecision] = {}
    claims: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for d in gated:
        if d.event == req.success_event and d.latest["stage"] == "outcome":
            prim[d.delivery_id] = d
        else:
            claims[d.delivery_id].append(_claim(d))
    sec: dict[str, SecondaryDecision] = {
        d.delivery_id: d for d in gate_secondary(get_secondary(ds, ids, as_of,
                                                               metric=req.secondary_metric))}

    contrib = None
    if req.objective == "net_value" and req.outcome_value_usd is None:
        contrib = limit_contributions(ds, req, scopes.source_ids)
    value, incentive, value_source = value_terms(req, contrib)
    pairs: dict[tuple[str, str], list[Row]] = defaultdict(list)
    for r in deliveries.rows:
        pairs[(r["scope_id"], r["ad_id"])].append(r)

    out = []
    for (scope_id, ad_id), rows in sorted(pairs.items()):
        out.append(_pair(req, scope_id, ad_id, eligible[scope_id], rows, prim, sec, claims,
                         pair_value(value, value_source, scope_id, ad_id), incentive,
                         value_source))
    return out


def _pair(req: Request, scope_id: str, ad_id: str, is_eligible: bool, rows: list[Row],
          prim: dict[str, GateDecision], sec: dict[str, SecondaryDecision],
          claims: dict[str, list[dict[str, Any]]], value, incentive, value_source
          ) -> PairMetrics:
    parts, report_ids, pair_claims = [], [], []
    spend, outcomes, num, den = 0.0, 0, 0, 0
    p_status, s_status = [], []
    for r in rows:
        did = r["delivery_id"]
        spend += r["spend_usd"]
        pd, sd = prim.get(did), sec.get(did)
        part = {"delivery_id": did, "spend_usd": r["spend_usd"]}
        if pd is None:
            p_status.append("unavailable")
            part.update(primary_status="unavailable", primary_reason="no outcome report")
        else:
            report_ids.append((pd.used or pd.latest)["report_id"])
            p_status.append(pd.status)
            part.update(outcome_report=(pd.used or pd.latest)["report_id"],
                        primary_status=pd.status, outcomes=pd.count, gate=pd.trace())
            if pd.reason:
                part["primary_reason"] = pd.reason
            elif pd.status == "pending":
                part["primary_reason"] = "count not settled at as_of"
            if pd.count is not None:
                outcomes += pd.count
        if sd is None:
            s_status.append("unavailable")
            part.update(secondary_status="unavailable", secondary_reason="no secondary report")
        else:
            report_ids.append(sd.row["report_id"])
            s_status.append(sd.status)
            part.update(secondary_report=sd.row["report_id"], secondary_status=sd.status,
                        numerator=sd.row["numerator"], denominator=sd.row["denominator"])
            if sd.status in VALUED:
                num += sd.row["numerator"]
                den += sd.row["denominator"]
            if sd.reason:
                part["secondary_reason"] = sd.reason
            elif sd.status == "pending":
                part["secondary_reason"] = "rate not settled at as_of"
        parts.append(part)
        pair_claims += claims.get(did, [])

    def why(kind: str, status: str) -> str:
        rs = sorted({p[f"{kind}_reason"] for p in parts
                     if p[f"{kind}_status"] == status and f"{kind}_reason" in p})
        mixed = status == "pending" and len({p[f"{kind}_status"] for p in parts}) > 1
        return "; ".join((["mixed pool: a part is pending (R21)"] if mixed else []) + rs)

    # primary
    ps = pool_status(p_status)
    reason = why("primary", ps) if ps != "confirmed" else ""
    pval, q = None, None
    if ps in VALUED:
        q = outcomes
        pval, no_value = primary_value(req.objective, spend, outcomes, ad_id, value, incentive)
        if pval is None:
            ps, reason = "unavailable", no_value
            if value_source == "ad_limits contribution":
                reason = "no ad_limits contribution for this (scope, ad)"
    if req.objective == "net_value" and ps in VALUED:
        reason = f"value terms: {value_source}"
    primary = Metric(req.objective, pval, PRIMARY_UNITS[req.objective], ps, reason)

    # secondary
    ss = pool_status(s_status)
    sreason = why("secondary", ss) if ss != "confirmed" else ""
    sval, meets, n_out, d_out = None, None, None, None
    if ss in VALUED:
        if den == 0:
            ss, sreason = "unavailable", "zero denominator"
        else:
            sval, n_out, d_out = r2(100 * num / den), num, den
            if ss == "confirmed":
                meets = limit_check(100 * num / den, req.secondary_operator, req.secondary_limit_pct)
    secondary = SecondaryMetric(req.secondary_metric, sval, "percent", ss, sreason,
                                operator=req.secondary_operator, limit=req.secondary_limit_pct,
                                meets_limit=meets, numerator=n_out, denominator=d_out)

    return PairMetrics(req.case_id, ad_id, scope_id, is_eligible,
                       [r["delivery_id"] for r in rows], report_ids, r2(spend), q,
                       primary, secondary, pair_claims, parts)
