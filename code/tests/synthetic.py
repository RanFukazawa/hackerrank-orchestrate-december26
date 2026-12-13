"""Synthetic requests, pairs and case allocations for allocator/verifier tests
(no dataset access)."""
from __future__ import annotations

from agent.allocator import CaseAllocation, PairDecision, qualify, rank
from agent.creative import NO, UNCLEAR, YES, CreativeVerdict, Requirement
from agent.limits import LimitSelection
from agent.loader import Request
from agent.metrics import Metric, PairMetrics, SecondaryMetric

CAMPAIGN = "campaign_x"


def request(objective="cost_per_outcome", budget=200, case_id="syn_1",
            question="Synthetic.") -> Request:
    return Request.from_row({
        "case_id": case_id, "campaign_id": CAMPAIGN, "question": question,
        "as_of": "2026-01-10", "decision_deadline": "2026-01-12", "budget_usd": str(budget),
        "objective": objective, "success_event": "order", "outcome_value_usd": "",
        "incentive_cost_usd": "", "secondary_metric": "return_rate",
        "secondary_operator": "<=", "secondary_limit_pct": "10"})


def pair(ad, scope, spend=100.0, outcomes=10, value=None, objective="cost_per_outcome",
         eligible=True, p_status="confirmed", s_value=5.0, s_status="confirmed",
         meets=True) -> PairMetrics:
    if value is None and p_status == "confirmed":
        value = {"cost_per_outcome": round(spend / outcomes, 2), "max_confirmed_outcomes": outcomes,
                 "net_value": 50.0}[objective]
    unit = "count" if objective == "max_confirmed_outcomes" else "USD"
    return PairMetrics(
        "syn_1", ad, scope, eligible, [f"delivery_{ad}_{scope}"], [], spend,
        outcomes if p_status == "confirmed" else None,
        Metric(objective, value if p_status == "confirmed" else None, unit, p_status),
        SecondaryMetric("return_rate", s_value if s_status == "confirmed" else None, "percent",
                        s_status, operator="<=", limit=10,
                        meets_limit=meets if s_status == "confirmed" else None))


def limit(ad, scope, cap, capacity=None, reason="Signed clearance.") -> LimitSelection:
    return LimitSelection(scope, ad, {"limit_id": f"ad-limit_{ad}_{scope}", "scope_id": scope,
                                      "ad_id": ad, "max_spend_usd": cap,
                                      "remaining_capacity": capacity, "reason": reason})


def verdict(ad, present) -> CreativeVerdict:
    r = Requirement("ad_limits", "ad-limit_x", "Artwork must show X.", ("Artwork must show X.",))
    return CreativeVerdict(ad, r, present, provider="synthetic", reason=f"synthetic {present}")


def decision(pm, req, scope_cap=None, lim=None, verdicts=(), source="campaign",
             campaign=CAMPAIGN) -> PairDecision:
    return qualify(PairDecision(pm, source, campaign, scope_cap, lim, list(verdicts)), req)


def case(req, decisions, extra_rules=()) -> CaseAllocation:
    return CaseAllocation(req, list(decisions), rank(decisions, req.objective), "synthetic",
                          list(extra_rules))


__all__ = ["request", "pair", "limit", "verdict", "decision", "case", "YES", "NO", "UNCLEAR"]
