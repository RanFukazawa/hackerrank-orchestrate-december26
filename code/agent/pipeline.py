"""One case end to end (``--llm off``): metrics -> allocator -> plan -> verifier
-> builders, plus the trace (architecture §3). Used by ``main.py`` and tests.

With the model off, the plan is the reference fill (``verifier.reference_plan``)
and the extra rules are empty, so the verifier only re-checks it. Phase 6
swaps in the planner's plan and the interpretation layer's extra rules.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import readings
from .allocator import CaseAllocation, allocate_case
from .builders import build_row
from .creative import CreativeVerdictProvider
from .loader import Dataset, Request
from .verifier import VerifiedPlan, reference_plan, rules_plan, verify

MODE_OFF = "off"
MODE_INTERPRET = "interpret"


@dataclass
class CaseOutput:
    row: dict[str, Any]
    trace: dict[str, Any]
    allocation: CaseAllocation
    verified: VerifiedPlan


def run_case(ds: Dataset, req: Request, provider: CreativeVerdictProvider,
             run_id: str = "", mode: str = MODE_OFF,
             extra_rules: list[dict[str, Any]] | None = None,
             interpretation: dict[str, Any] | None = None,
             readings_source: readings.RegexReadings | None = None) -> CaseOutput:
    """``mode="interpret"`` (R45 scored path): the provider is the VLM-backed
    creative check and ``extra_rules`` are the validated readings of the
    question; the plan is the fill with those rules applied (no planner).

    ``readings_source`` decides which reading of each limit reason,
    measurement definition and audit text the core uses (``--interpret``;
    default: regex). Its lookups for this case go into ``trace["readings"]``."""
    src = readings_source or readings.RegexReadings()
    src.take_log()
    with readings.use(src):
        ctx = allocate_case(ds, req, provider)
        ctx.extra_rules = list(extra_rules or [])
        plan = rules_plan(ctx) if ctx.extra_rules else reference_plan(ctx)
        vp = verify(plan, ctx)
        row = build_row(ds, ctx, vp)
    lookups = src.take_log()
    trace = {
        "case_id": req.case_id, "run_id": run_id, "as_of": req.as_of, "mode": mode,
        "degraded": mode == MODE_OFF,
        "degraded_note": ("--llm off: catalog-only creative check, so pairs with an "
                          "unverified creative requirement stay unfunded; no interpretation "
                          "of extra rules; template text") if mode == MODE_OFF else
                         ("--llm interpret: cached interpretation readings and VLM verdicts; "
                          "plan = fill with checkable extra rules (no planner); template text"),
        "interpretation": interpretation,
        "readings": {"source": src.name,
                     "llm_used": sum(1 for x in lookups if x["used"] == "llm"),
                     "regex_used": sum(1 for x in lookups if x["used"] == "regex"),
                     "lookups": lookups},
        "request": {k: v for k, v in req.raw.items()},
        "creative": [v.as_json() | {"scope_id": d.scope_id}
                     for d in ctx.decisions for v in d.verdicts],
        "creative_provider": ctx.provider,
        "planner": {"mode": None if mode == MODE_OFF else "rules_plan", "plan": plan,
                    "revision": None},
        "verifier": vp.trace(),
        "facts": [{**d.metrics.as_json(), "eligible": d.metrics.eligible,
                   "delivery_ids": d.metrics.delivery_ids, "report_ids": d.metrics.report_ids,
                   "numerator": d.metrics.secondary.numerator,
                   "denominator": d.metrics.secondary.denominator,
                   "primary_reason": d.metrics.primary.reason,
                   "secondary_reason": d.metrics.secondary.reason,
                   "parts": d.metrics.parts, "claims": d.metrics.claims}
                  for d in ctx.decisions],
        "decision": {"objective": req.objective, "pairs": [d.summary() for d in ctx.decisions],
                     "rank_order": [list(d.pair) for d in ctx.order],
                     "extra_rules": ctx.extra_rules},
        "llm_calls": [],
        "output_row": row,
    }
    return CaseOutput(row, trace, ctx, vp)
