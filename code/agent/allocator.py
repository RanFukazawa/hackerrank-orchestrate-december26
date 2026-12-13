"""Allocator: qualify, rank and greedy whole-dollar fill (architecture §2.1, R17, R32).

For one request:

1. **Qualify** every (scope, campaign ad) pair from ``metrics``. A pair
   qualifies only if all hold, and each failure adds a reason code:

   =========================  ==============================================
   ``ineligible_scope``       scope is not eligible for this case
   ``not_campaign_ad``        ad is a peer ad or another campaign's ad
   ``primary_not_confirmed``  primary metric status is not ``confirmed``
   ``secondary_fails_limit``  ``meets_limit`` is false
   ``secondary_unknown``      ``meets_limit`` is null (pending, unavailable)
   ``limit_blocked``          selected ad_limits row: $0 cap / capacity 0
   ``net_not_positive``       ``net_value`` objective and net <= 0
   ``creative_no``            a creative requirement verdict is ``no``
   ``creative_unclear``       a creative requirement verdict is ``unclear``
   =========================  ==============================================

2. **Rank** qualifying pairs by the objective, compared as **exact ratios**
   (``fractions.Fraction`` of the pooled inputs, never rounded floats): cost
   per outcome ascending, net per dollar of spend descending, outcomes per
   $100 descending. Ties (R32):
   creative verdict (``yes`` before no requirement), then higher qualifying
   count, then lower ad number, then scope ID. ``tie_broken_by`` records which
   key separated a pair from the one ranked just before it.

3. **Fill** in rank order: ``amount = floor(min(ad cap, scope cap - already in
   scope, budget - allocated))``; skip if <= 0. Scope caps come from
   ``case_scopes.max_spend_usd``; a missing cap is unlimited.
   ``unallocated = budget - sum``.

:meth:`CaseAllocation.fill` takes any order, exclusions and holds, so the
planner (phase 6) can propose an order and the code computes the amounts.

This module never sees the question type (it must not import ``rules``).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Iterable, Mapping, Sequence

from .creative import (NO, UNCLEAR, YES, CreativeVerdict, CreativeVerdictProvider,
                       combine, pair_requirements)
from .limits import LimitSelection, select_case_limits, whole_dollars
from .loader import Dataset, Request
from .metrics import PairMetrics, compute_case_metrics
from .retrieval import get_ads, get_case_scopes

Row = dict[str, Any]
Pair = tuple[str, str]          # (ad_id, scope_id)

REASON_CODES: tuple[str, ...] = (
    "ineligible_scope", "not_campaign_ad", "primary_not_confirmed", "secondary_fails_limit",
    "secondary_unknown", "limit_blocked", "net_not_positive", "creative_no", "creative_unclear")

RANK_KEYS = {
    "cost_per_outcome": "cost per outcome, ascending",
    "net_value": "net per dollar of spend, descending",
    "max_confirmed_outcomes": "outcomes per $100 of spend, descending",
}
TIE_KEYS: tuple[str, ...] = ("verdict", "qualifying_count", "ad_number", "scope_id")
BUDGET_HOLD = "budget"          # key in ``holds`` for dollars withheld from the budget


def ad_number(ad_id: str) -> int:
    tail = ad_id.rsplit("_", 1)[-1]
    return int(tail) if tail.isdigit() else 0


def money(x: float | int | None) -> float | int | None:
    """Whole numbers as int (180.0 -> 180), others unchanged."""
    if x is None:
        return None
    return int(x) if float(x).is_integer() else x


@dataclass
class PairDecision:
    metrics: PairMetrics
    ad_source: str | None
    ad_campaign_id: str | None
    scope_cap: float | int | None           # case_scopes.max_spend_usd; None = unlimited
    limit: LimitSelection | None
    verdicts: list[CreativeVerdict] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    rank: int | None = None
    rank_value: float | None = None          # display value (rounded metric, as before)
    rank_exact: Fraction | None = None       # exact ratio the ranking sorts and ties on
    tie_broken_by: str | None = None

    @property
    def pair(self) -> Pair:
        return (self.metrics.ad_id, self.metrics.scope_id)

    @property
    def ad_id(self) -> str:
        return self.metrics.ad_id

    @property
    def scope_id(self) -> str:
        return self.metrics.scope_id

    @property
    def qualifies(self) -> bool:
        return not self.reasons

    @property
    def ad_cap(self) -> float | int | None:
        return self.limit.cap_usd if (self.limit and self.limit.selected) else None

    @property
    def limit_id(self) -> str | None:
        return self.limit.limit_id if self.limit else None

    @property
    def verdict(self) -> str | None:
        return combine(self.verdicts)

    def reason_text(self) -> list[str]:
        """Reason codes with the evidence behind each, for traces and templates."""
        m, out = self.metrics, []
        for code in self.reasons:
            if code == "primary_not_confirmed":
                out.append(f"{code}: primary {m.primary.status}"
                           + (f" ({m.primary.reason})" if m.primary.reason else ""))
            elif code == "secondary_fails_limit":
                out.append(f"{code}: {m.secondary.value}% vs {m.secondary.operator} "
                           f"{m.secondary.limit}%")
            elif code == "secondary_unknown":
                out.append(f"{code}: secondary {m.secondary.status}"
                           + (f" ({m.secondary.reason})" if m.secondary.reason else ""))
            elif code == "limit_blocked":
                out.append(f"{code}: {self.limit.block_reason}")
            elif code == "net_not_positive":
                out.append(f"{code}: net {m.primary.value}")
            elif code in ("creative_no", "creative_unclear"):
                want = NO if code == "creative_no" else UNCLEAR
                out += [f"{code}: {v.reason}" for v in self.verdicts if v.present == want]
            else:
                out.append(code)
        return out

    def summary(self) -> dict[str, Any]:
        return {"ad_id": self.ad_id, "scope_id": self.scope_id,
                "eligible": self.metrics.eligible, "qualifies": self.qualifies,
                "reasons": self.reason_text(), "rank": self.rank, "rank_value": self.rank_value,
                "tie_broken_by": self.tie_broken_by, "ad_cap": self.ad_cap,
                "limit_id": self.limit_id, "scope_cap": self.scope_cap,
                "verdict": self.verdict, "verdicts": [v.as_json() for v in self.verdicts]}


# ------------------------------------------------------------- qualification
def qualify(d: PairDecision, req: Request) -> PairDecision:
    """Fill ``d.reasons`` from the hard rules. Returns ``d``."""
    m, r = d.metrics, []
    if not m.eligible:
        r.append("ineligible_scope")
    if d.ad_source != "campaign" or d.ad_campaign_id != req.campaign_id:
        r.append("not_campaign_ad")
    if m.primary.status != "confirmed":
        r.append("primary_not_confirmed")
    if m.secondary.meets_limit is False:
        r.append("secondary_fails_limit")
    elif m.secondary.meets_limit is None:
        r.append("secondary_unknown")
    if d.limit is not None and d.limit.selected and not d.limit.fundable:
        r.append("limit_blocked")
    if (req.objective == "net_value" and m.primary.status == "confirmed"
            and (m.primary.value is None or m.primary.value <= 0)):
        r.append("net_not_positive")
    v = d.verdict
    if v == NO:
        r.append("creative_no")
    elif v == UNCLEAR:
        r.append("creative_unclear")
    d.reasons = r
    return d


# ------------------------------------------------------------------- ranking
def rank_value(objective: str, m: PairMetrics) -> float:
    """Objective value where larger is better (so every objective sorts the same way)."""
    if objective == "cost_per_outcome":
        return -float(m.primary.value)
    if objective == "net_value":
        return m.primary.value / m.spend_usd if m.spend_usd else -math.inf
    if objective == "max_confirmed_outcomes":
        return 100 * (m.qualifying_outcomes or 0) / m.spend_usd if m.spend_usd else -math.inf
    raise ValueError(f"unknown objective {objective!r}")


def _exact(x: float | int) -> Fraction:
    """A money or count value as an exact fraction (its decimal text, so 0.1 is 1/10)."""
    return Fraction(str(x))


def rank_exact(objective: str, m: PairMetrics) -> Fraction | None:
    """The objective as an exact ratio, larger is better; None = -infinity.

    Computed from the pooled inputs, not the rounded metric value:
    cost per outcome = spend / outcomes; net per dollar = net / spend;
    outcomes per $100 = 100 x outcomes / spend. (The net value itself is a
    cents amount, so its two-decimal value is exact.)"""
    if objective == "cost_per_outcome":
        n = m.qualifying_outcomes
        if n:
            return -(_exact(m.spend_usd) / n)
        return None if m.primary.value is None else -_exact(m.primary.value)
    if objective == "net_value":
        if not m.spend_usd or m.primary.value is None:
            return None
        return _exact(m.primary.value) / _exact(m.spend_usd)
    if objective == "max_confirmed_outcomes":
        if not m.spend_usd:
            return None
        return 100 * Fraction(m.qualifying_outcomes or 0) / _exact(m.spend_usd)
    raise ValueError(f"unknown objective {objective!r}")


def _sort_key(d: PairDecision) -> tuple:
    verdict_rank = 0 if d.verdict == YES else 1
    exact = d.rank_exact
    return ((1, 0) if exact is None else (0, -exact), verdict_rank,
            -(d.metrics.qualifying_outcomes or 0), ad_number(d.ad_id), d.scope_id)


def rank(decisions: Iterable[PairDecision], objective: str) -> list[PairDecision]:
    """Qualifying pairs in fill order; sets ``rank``, ``rank_value``, ``tie_broken_by``."""
    q = [d for d in decisions if d.qualifies]
    for d in q:
        d.rank_value = rank_value(objective, d.metrics)
        d.rank_exact = rank_exact(objective, d.metrics)
    q.sort(key=_sort_key)
    prev = None
    for i, d in enumerate(q, 1):
        d.rank, d.tie_broken_by = i, None
        if prev is not None and prev.rank_exact == d.rank_exact:
            a, b = _sort_key(prev)[1:], _sort_key(d)[1:]
            d.tie_broken_by = next((k for k, x, y in zip(TIE_KEYS, a, b) if x != y), "identical")
        prev = d
    return q


# ---------------------------------------------------------------------- fill
@dataclass
class FillResult:
    allocations: list[dict[str, Any]]       # {ad_id, scope_id, amount, binding}
    unallocated: float | int
    steps: list[dict[str, Any]]             # every pair considered, with why it got what

    def as_set(self) -> set[tuple[str, str, int]]:
        return {(a["ad_id"], a["scope_id"], a["amount"]) for a in self.allocations}

    def total(self) -> int:
        return sum(a["amount"] for a in self.allocations)


@dataclass
class CaseAllocation:
    request: Request
    decisions: list[PairDecision]
    order: list[PairDecision]               # qualifying pairs, rank order
    provider: str
    # validated extra rules of the request ({id, kind, args}); the verifier
    # accepts a deviation from the reference fill only through one of these
    extra_rules: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self):
        self._by_pair = {d.pair: d for d in self.decisions}

    @property
    def budget(self) -> float | int:
        return money(self.request.budget_usd)

    def decision(self, ad_id: str, scope_id: str) -> PairDecision | None:
        return self._by_pair.get((ad_id, scope_id))

    def eligible(self) -> list[PairDecision]:
        return [d for d in self.decisions if d.metrics.eligible]

    def fill(self, order: Sequence[Pair | PairDecision] | None = None,
             exclusions: Iterable[Pair] = (), holds: Mapping[str, float] | None = None,
             fixed: Mapping[Pair, float] | None = None) -> FillResult:
        """Greedy whole-dollar fill.

        ``order``      pairs to try, in order (default: the reference rank order).
                       Non-qualifying or unknown pairs are skipped and logged.
        ``exclusions`` pairs never funded.
        ``holds``      dollars withheld: ``{"budget": x}`` from the budget, or
                       ``{scope_id: x}`` from that scope's room.
        ``fixed``      ``{pair: amount}``: book exactly this amount (a whole
                       block) when it fits under every cap, otherwise nothing.
        """
        holds = dict(holds or {})
        fixed = dict(fixed or {})
        excluded = set(exclusions)
        pairs = [x.pair if isinstance(x, PairDecision) else tuple(x)
                 for x in (self.order if order is None else order)]
        left = self.budget - holds.pop(BUDGET_HOLD, 0)
        in_scope: dict[str, float] = {}
        allocations, steps = [], []
        for pair in pairs:
            d = self._by_pair.get(pair)
            step: dict[str, Any] = {"ad_id": pair[0], "scope_id": pair[1]}
            steps.append(step)
            if d is None:
                step["skipped"] = "unknown pair"
                continue
            if not d.qualifies:
                step["skipped"] = "does not qualify: " + ", ".join(d.reasons)
                continue
            if pair in excluded:
                step["skipped"] = "excluded"
                continue
            if any(a["ad_id"] == pair[0] and a["scope_id"] == pair[1] for a in allocations):
                step["skipped"] = "already funded"
                continue
            room_scope = (math.inf if d.scope_cap is None else d.scope_cap) \
                - in_scope.get(d.scope_id, 0) - holds.get(d.scope_id, 0)
            limits = {"ad_cap": math.inf if d.ad_cap is None else d.ad_cap,
                      "scope_room": room_scope, "budget_left": left}
            binding = min(limits, key=lambda k: limits[k])
            room = limits[binding]
            if pair in fixed:
                block = fixed[pair]
                amount = whole_dollars(block) if block <= room + 1e-9 else 0
                binding = "fixed_block" if amount else f"fixed_block_exceeds_{binding}"
            else:
                amount = whole_dollars(room) if room != math.inf else None
                if amount is None:
                    raise ValueError(f"unbounded fill for {pair}: no cap and no budget")
            step.update(amount=amount, binding=binding,
                        limits={k: (None if v == math.inf else money(round(v, 2)))
                                for k, v in limits.items()})
            if amount <= 0:
                step["skipped"] = "no room"
                continue
            allocations.append({"ad_id": pair[0], "scope_id": pair[1], "amount": amount,
                                "binding": binding})
            in_scope[d.scope_id] = in_scope.get(d.scope_id, 0) + amount
            left -= amount
        total = sum(a["amount"] for a in allocations)
        return FillResult(allocations, money(self.budget - total), steps)

    def reference_fill(self) -> FillResult:
        return self.fill()


# ------------------------------------------------------------------- builder
def allocate_case(ds: Dataset, req: Request, provider: CreativeVerdictProvider,
                  metrics: list[PairMetrics] | None = None) -> CaseAllocation:
    """Qualify and rank every pair of one request (no amounts yet: call fill)."""
    pms = compute_case_metrics(ds, req) if metrics is None else metrics
    scopes = {s["scope_id"]: s for s in get_case_scopes(ds, req.case_id).rows}
    sels, _ = select_case_limits(ds, req, list(scopes))
    ads = {a["ad_id"]: a for a in get_ads(ds, [p.ad_id for p in pms]).rows}
    decisions = []
    for pm in pms:
        ad = ads.get(pm.ad_id, {})
        sel = sels.get((pm.scope_id, pm.ad_id))
        cap = scopes.get(pm.scope_id, {}).get("max_spend_usd")
        d = PairDecision(pm, ad.get("ad_source"), ad.get("campaign_id"), money(cap), sel)
        if pm.eligible and ad:
            d.verdicts = [provider.verdict(ad, r)
                          for r in pair_requirements(req.case_id, req.question, sel)]
        decisions.append(qualify(d, req))
    order = rank(decisions, req.objective)
    return CaseAllocation(req, decisions, order, provider.name)
