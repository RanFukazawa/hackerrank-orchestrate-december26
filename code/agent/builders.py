"""JSON column builders and the template rationale (architecture §2.4).

Every number written here comes from the metric engine, the allocator or the
verifier; nothing is computed from text. ``creative_recommendations_json`` and
``comparisons_json`` stay ``[]`` until the comparison engine and the writer
exist (phases 6–7).

This module never sees the question type (it must not import ``rules``).
"""
from __future__ import annotations

from datetime import date
from typing import Any, Iterable

from .allocator import CaseAllocation, PairDecision, money
from .creative import NO, UNCLEAR
from .loader import Dataset
from .retrieval import get_case_scopes
from .verifier import VerifiedPlan

Row = dict[str, Any]

COLUMNS: tuple[str, ...] = ("case_id", "allocations_json", "unallocated_budget_usd",
                            "decision_metrics_json", "creative_recommendations_json",
                            "comparisons_json", "evidence_refs_json", "rationale")


# ------------------------------------------------------------------ format
def day(iso: str | None) -> str:
    """'2026-01-17' -> 'Jan 17'."""
    if not iso:
        return "an unknown date"
    d = date.fromisoformat(iso)
    return f"{d:%b} {d.day}"


def usd(x: float | int | None) -> str:
    if x is None:
        return "n/a"
    x = money(round(x, 2))
    sign, x = ("-", -x) if x < 0 else ("", x)
    return f"{sign}${x:,}" if isinstance(x, int) else f"{sign}${x:,.2f}"


def pct(x: float | int | None) -> str:
    return "n/a" if x is None else f"{money(round(x, 2))}%"


def metric_name(name: str) -> str:
    return name.replace("_", " ")


def scope_label(scope: Row | None) -> str:
    if not scope:
        return "an unknown scope"
    return scope.get("region") or scope.get("country") or scope["scope_id"]


# ----------------------------------------------------------- JSON columns
def allocations_json(vp: VerifiedPlan) -> list[dict[str, Any]]:
    return [{"ad_variant_id": a["ad_id"], "scope": {"scope_id": a["scope_id"]},
             "allocation_usd": a["amount"]} for a in vp.allocations]


def _metric_order(ctx: CaseAllocation, vp: VerifiedPlan) -> list[PairDecision]:
    """Eligible pairs: funded (fill order), then other qualifying (rank order),
    then the rest by scope and ad."""
    funded = [ctx.decision(a["ad_id"], a["scope_id"]) for a in vp.allocations]
    seen = {d.pair for d in funded}
    ranked = [d for d in ctx.order if d.pair not in seen]
    seen |= {d.pair for d in ranked}
    rest = sorted((d for d in ctx.eligible() if d.pair not in seen),
                  key=lambda d: (d.scope_id, d.ad_id))
    return [d for d in funded + ranked + rest if d.metrics.eligible]


def decision_metrics_json(ctx: CaseAllocation, vp: VerifiedPlan) -> list[dict[str, Any]]:
    """One object per candidate ad x eligible scope (failing and pending included)."""
    return [d.metrics.as_json() for d in _metric_order(ctx, vp)]


# ---------------------------------------------------------- evidence refs
class _Refs:
    def __init__(self):
        self.items: list[dict[str, str]] = []
        self._ids: set[str] = set()

    def add(self, source_id: str | None, detail: str) -> None:
        if source_id and source_id not in self._ids:
            self._ids.add(source_id)
            self.items.append({"source_id": source_id, "detail": detail})


def _rows_by_id(ds: Dataset, db: str, key: str, ids: Iterable[str]) -> dict[str, Row]:
    ids = list(dict.fromkeys(ids))
    if not ids:
        return {}
    rows = ds.query(db, f"SELECT * FROM {db} WHERE {key} IN ({','.join('?' * len(ids))})", ids)
    return {r[key]: r for r in rows}


def evidence_refs_json(ds: Dataset, ctx: CaseAllocation, vp: VerifiedPlan,
                       scopes: dict[str, Row]) -> list[dict[str, str]]:
    req = ctx.request
    brief = ds.brief(req.campaign_id)
    refs = _Refs()
    refs.add(req.case_id,
             f"{brief.primary_metric.rstrip('.')}. The budget is {usd(ctx.budget)} and the "
             f"evidence cutoff is {day(req.as_of)}. {metric_name(req.secondary_metric).capitalize()} "
             f"must be {req.secondary_operator} {pct(req.secondary_limit_pct)}.")

    pairs = _metric_order(ctx, vp)
    funded = {(a["ad_id"], a["scope_id"]): a["amount"] for a in vp.allocations}
    report_ids = [r for d in pairs for r in d.metrics.report_ids]
    outcomes = _rows_by_id(ds, "outcome_reports", "report_id",
                           [r for r in report_ids if r.startswith("outcome-report_")])
    secondary = _rows_by_id(ds, "secondary_reports", "report_id",
                            [r for r in report_ids if r.startswith("secondary-report_")])
    deliveries = _rows_by_id(ds, "delivery_report", "delivery_id",
                             [x for d in pairs for x in d.metrics.delivery_ids])

    for d in pairs:
        scope = scopes.get(d.scope_id)
        where = scope_label(scope)
        cap = scope.get("max_spend_usd") if scope else None
        refs.add(d.scope_id, f"Eligible placement in {where}. "
                 + (f"Spend cap {usd(cap)}." if cap is not None else "No scope spend cap."))
        for rid in d.metrics.report_ids:
            if rid in outcomes:
                o = outcomes[rid]
                count = ("pending" + (f", expected {day(o['settles_on'])}" if o["settles_on"] else "")
                         if o["count"] is None else f"{metric_name(o['event'])} count {o['count']}")
                refs.add(rid, f"{where} qualifying outcome report for {d.ad_id}: {count}, "
                              f"reported {day(o['reported_on'])}.")
            elif rid in secondary:
                s = secondary[rid]
                name = metric_name(s["metric"]).capitalize()
                if s["numerator"] is None:
                    detail = f"{name} for {d.ad_id} in {where} is pending." + (
                        f" Expected {day(s['settles_on'])}." if s["settles_on"] else "")
                else:
                    detail = (f"{name} for {d.ad_id} in {where} was {s['numerator']} of "
                              f"{s['denominator']} over {s['window_days']} days.")
                refs.add(rid, detail)
        for did in d.metrics.delivery_ids:
            r = deliveries.get(did)
            if r:
                refs.add(did, f"{r['ad_id']} ran in {where} on {day(r['delivery_date'])} and "
                              f"spent {usd(r['spend_usd'])}.")
        if d.limit is not None and d.limit.selected:
            if not d.limit.fundable:
                detail = f"{where} {d.ad_id} cannot be funded: {d.limit.block_reason}."
            else:
                detail = f"{where} {d.ad_id} is capped at {usd(d.ad_cap)}."
                if d.pair in funded and funded[d.pair] == d.ad_cap:
                    detail += " The cap binds."
            if d.verdicts:
                detail += f" Creative requirement check: {d.verdict}."
            refs.add(d.limit_id, detail)

    for sid, scope in scopes.items():   # ineligible scopes where the campaign ran
        if not scope["eligible"] and any(x.scope_id == sid for x in ctx.decisions):
            refs.add(sid, f"Ineligible placement in {scope_label(scope)}; it cannot be funded.")
    return refs.items


# --------------------------------------------------------------- rationale
def _primary_phrase(objective: str, d: PairDecision) -> str:
    m = d.metrics
    if objective == "cost_per_outcome":
        return f"{usd(m.primary.value)} per qualifying outcome"
    if objective == "net_value":
        per = m.primary.value / m.spend_usd if m.spend_usd else None
        return (f"net {usd(m.primary.value)} on {usd(m.spend_usd)} spend"
                + (f" ({usd(per)} per dollar)" if per is not None else ""))
    return f"{m.qualifying_outcomes} confirmed outcomes on {usd(m.spend_usd)} spend"


def _secondary_phrase(d: PairDecision) -> str:
    s = d.metrics.secondary
    return f"{metric_name(s.name)} {pct(s.value)} vs {s.operator} {pct(s.limit)}"


def _short_reason(d: PairDecision) -> str:
    m, parts = d.metrics, []
    for code in d.reasons:
        if code == "secondary_fails_limit":
            parts.append(f"{metric_name(m.secondary.name)} {pct(m.secondary.value)} misses the "
                         f"{m.secondary.operator} {pct(m.secondary.limit)} limit")
        elif code == "secondary_unknown":
            parts.append(f"{metric_name(m.secondary.name)} is {m.secondary.status}")
        elif code == "primary_not_confirmed":
            parts.append(f"the qualifying result is {m.primary.status}")
        elif code == "limit_blocked":
            parts.append(f"{d.limit_id} allows no spend")
        elif code == "net_not_positive":
            parts.append(f"net {usd(m.primary.value)} is not positive")
        elif code == "creative_no":
            parts += [v.reason for v in d.verdicts if v.present == NO]
        elif code == "creative_unclear":
            kinds = {p["kind"] for v in d.verdicts if v.present == UNCLEAR for p in v.pending}
            parts.append("the creative requirement still needs a "
                         + ("visual check of the media" if "visual" in kinds else "copy check"))
        elif code == "not_campaign_ad":
            parts.append("it is not a campaign ad")
        elif code == "ineligible_scope":
            parts.append("the scope is not eligible")
    return "; ".join(dict.fromkeys(parts))


def rationale(ctx: CaseAllocation, vp: VerifiedPlan, scopes: dict[str, Row],
              max_rejections: int = 4) -> str:
    req, out = ctx.request, []
    if vp.allocations:
        booked = []
        for a in vp.allocations:
            d = ctx.decision(a["ad_id"], a["scope_id"])
            booked.append(f"{a['ad_id']} in {scope_label(scopes.get(a['scope_id']))} with "
                          f"{usd(a['amount'])} ({_primary_phrase(req.objective, d)}; "
                          f"{_secondary_phrase(d)})")
        out.append("Fund " + "; ".join(booked) + ".")
    else:
        out.append(f"Nothing can be committed today out of the {usd(ctx.budget)}.")
    funded = {(a["ad_id"], a["scope_id"]) for a in vp.allocations}
    rejected = [d for d in ctx.eligible() if not d.qualifies and d.pair not in funded]
    for d in rejected[:max_rejections]:
        out.append(f"{d.ad_id} in {scope_label(scopes.get(d.scope_id))} is not funded: "
                   f"{_short_reason(d)}.")
    if len(rejected) > max_rejections:
        out.append(f"{len(rejected) - max_rejections} more eligible placements do not qualify.")
    if vp.unallocated:
        bind = {a["binding"] for a in vp.justified.allocations}
        why = ""
        if vp.allocations and bind <= {"ad_cap", "scope_room"}:
            why = " because every qualifying placement is at its cap"
        elif not ctx.order:
            why = " because no eligible placement qualifies"
        out.append(f"{usd(vp.unallocated)} stays unallocated{why}.")
    return " ".join(out)


# --------------------------------------------------------------------- row
def build_row(ds: Dataset, ctx: CaseAllocation, vp: VerifiedPlan) -> dict[str, Any]:
    scopes = {s["scope_id"]: s for s in get_case_scopes(ds, ctx.request.case_id).rows}
    return {
        "case_id": ctx.request.case_id,
        "allocations_json": allocations_json(vp),
        "unallocated_budget_usd": vp.unallocated,
        "decision_metrics_json": decision_metrics_json(ctx, vp),
        "creative_recommendations_json": [],
        "comparisons_json": [],
        "evidence_refs_json": evidence_refs_json(ds, ctx, vp, scopes),
        "rationale": rationale(ctx, vp, scopes),
    }
