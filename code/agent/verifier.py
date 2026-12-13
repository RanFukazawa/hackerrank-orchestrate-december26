"""Deterministic verifier (architecture §2.6.3, R39).

``verify(plan, case_context)`` takes a plan (from the planner, or any JSON with
the plan shape) and the case's :class:`allocator.CaseAllocation`, and returns
the only allocations that reach ``output.csv``.

Plan shape (extra keys are ignored)::

    {"allocations": [{"ad_variant_id"|"ad": str, "scope_id"|"scope": str | {"scope_id"},
                      "allocation_usd"|"amount": number, "rule_refs": [rule_id, ...]}],
     "rule_refs": [rule_id, ...]}          # plan-level references, optional

``case_context.extra_rules`` (``[{"id", "kind", "args"}]``) holds the
validated extra rules of the request (interpretation layer; ``[]`` with
``--llm off``). A plan may deviate from the reference fill only through a
cited rule whose kind the verifier can check:

=================  ==========================================  ==================
kind               args                                        effect
=================  ==========================================  ==================
``min_outcomes``   ``{"min_outcomes": n}``                     exclude qualifying
                                                               pairs with fewer
                                                               confirmed outcomes
``hold_for_test``  ``{"amount_usd": x}``                       hold x from budget
``block_quote``    ``{"ad_id", "scope_id", "block_usd"}``      book exactly the
                                                               block or nothing
=================  ==========================================  ==================

Steps:

1. **Hard rules.** Each plan allocation is checked in order: unknown pair or
   duplicate -> rejected; a pair that does not qualify (allocator reason
   codes: ineligible scope, peer ad, unconfirmed primary, secondary limit,
   limit row, net <= 0, creative verdict not ``yes``) -> rejected; amount
   floored to whole dollars and clamped to min(ad cap, scope room, budget
   left) -> corrected; <= 0 after that -> rejected.
2. **Reference fill**, and the **justified fill**: the same greedy fill with
   the cited, checked rules applied. If the corrected plan equals the
   justified fill, each rule-driven difference from the reference is an
   ``accepted_deviation``. Otherwise the justified fill is used and every
   plan part that differs is ``overridden``.
3. ``unallocated_budget_usd`` is always recomputed (never read from the plan).

Every correction is ``{part, kind, before, after, rule}`` with ``kind`` in
corrected / rejected / overridden / accepted_deviation.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Mapping

from .allocator import BUDGET_HOLD, CaseAllocation, FillResult, money
from .limits import whole_dollars

Row = dict[str, Any]

CHECKABLE_KINDS: tuple[str, ...] = ("min_outcomes", "hold_for_test", "block_quote")
CORRECTION_KINDS: tuple[str, ...] = ("corrected", "rejected", "overridden", "accepted_deviation")


@dataclass
class VerifiedPlan:
    allocations: list[dict[str, Any]]           # {ad_id, scope_id, amount}, fill order
    unallocated: float | int
    reference: FillResult
    justified: FillResult
    corrections: list[dict[str, Any]] = field(default_factory=list)
    rules_applied: list[dict[str, Any]] = field(default_factory=list)
    rules_refused: list[dict[str, Any]] = field(default_factory=list)

    @property
    def matches_reference(self) -> bool:
        return self.as_set() == self.reference.as_set()

    def as_set(self) -> set[tuple[str, str, int]]:
        return {(a["ad_id"], a["scope_id"], a["amount"]) for a in self.allocations}

    def trace(self) -> dict[str, Any]:
        return {"reference_fill": self.reference.allocations,
                "reference_steps": self.reference.steps,
                "justified_fill": self.justified.allocations,
                "rules_applied": self.rules_applied, "rules_refused": self.rules_refused,
                "corrections": self.corrections, "final": self.allocations,
                "unallocated_budget_usd": self.unallocated,
                "matches_reference": self.matches_reference}


def _norm_alloc(a: Mapping[str, Any]) -> tuple[str | None, str | None, Any, list[str]]:
    ad = a.get("ad_variant_id", a.get("ad"))
    scope = a.get("scope_id", a.get("scope"))
    if isinstance(scope, Mapping):
        scope = scope.get("scope_id")
    amount = a.get("allocation_usd", a.get("amount"))
    return ad, scope, amount, list(a.get("rule_refs") or [])


def _part(ad, scope) -> str:
    return f"allocation {ad}/{scope}"


def _rule_effects(ctx: CaseAllocation, rule_ids: list[str]
                  ) -> tuple[set, dict, dict, list[dict], list[dict]]:
    """Check each cited rule. Returns (exclusions, holds, fixed, applied, refused)."""
    rules = {r.get("id"): r for r in getattr(ctx, "extra_rules", []) or []}
    exclusions, holds, fixed = set(), {}, {}
    applied, refused = [], []
    for rid in dict.fromkeys(rule_ids):
        rule = rules.get(rid)
        if rule is None:
            refused.append({"rule": rid, "why": "not a validated extra rule of this request"})
            continue
        kind, args = rule.get("kind"), rule.get("args") or {}
        if kind not in CHECKABLE_KINDS:
            refused.append({"rule": rid, "kind": kind, "why": "rule kind the verifier cannot check"})
            continue
        if kind == "min_outcomes":
            n = args.get("min_outcomes")
            if not isinstance(n, (int, float)):
                refused.append({"rule": rid, "kind": kind, "why": "min_outcomes is not a number"})
                continue
            hit = [d.pair for d in ctx.order if (d.metrics.qualifying_outcomes or 0) < n]
            exclusions.update(hit)
            applied.append({"rule": rid, "kind": kind, "min_outcomes": n,
                            "excluded": [list(p) for p in hit]})
        elif kind == "hold_for_test":
            x = args.get("amount_usd")
            if not isinstance(x, (int, float)) or x < 0 or x > ctx.budget:
                refused.append({"rule": rid, "kind": kind, "why": "hold is not within the budget"})
                continue
            holds[BUDGET_HOLD] = holds.get(BUDGET_HOLD, 0) + x
            applied.append({"rule": rid, "kind": kind, "amount_usd": x})
        elif kind == "block_quote":
            pair = (args.get("ad_id"), args.get("scope_id"))
            block = args.get("block_usd")
            if ctx.decision(*pair) is None or not isinstance(block, (int, float)) or block <= 0:
                refused.append({"rule": rid, "kind": kind, "why": "unknown pair or bad block amount"})
                continue
            fixed[pair] = block
            applied.append({"rule": rid, "kind": kind, "pair": list(pair), "block_usd": block})
    return exclusions, holds, fixed, applied, refused


def verify(plan: Mapping[str, Any], case_context: CaseAllocation) -> VerifiedPlan:
    ctx = case_context
    corrections: list[dict[str, Any]] = []
    budget_left = ctx.budget
    in_scope: dict[str, float] = {}
    corrected: list[dict[str, Any]] = []
    rule_ids: list[str] = list(plan.get("rule_refs") or [])
    seen = set()

    # 1. hard rules, in plan order
    for raw in plan.get("allocations") or []:
        ad, scope, amount, refs = _norm_alloc(raw)
        rule_ids += refs
        part, before = _part(ad, scope), {"ad_id": ad, "scope_id": scope, "amount": amount}
        d = ctx.decision(ad, scope) if ad and scope else None
        if d is None:
            corrections.append({"part": part, "kind": "rejected", "before": before, "after": None,
                                "rule": "unknown_id"})
            continue
        if (ad, scope) in seen:
            corrections.append({"part": part, "kind": "rejected", "before": before, "after": None,
                                "rule": "duplicate_pair"})
            continue
        seen.add((ad, scope))
        if not d.qualifies:
            corrections.append({"part": part, "kind": "rejected", "before": before, "after": None,
                                "rule": ",".join(d.reasons)})
            continue
        if not isinstance(amount, (int, float)) or isinstance(amount, bool) or math.isnan(amount):
            corrections.append({"part": part, "kind": "rejected", "before": before, "after": None,
                                "rule": "amount_not_a_number"})
            continue
        room = {"ad_cap": math.inf if d.ad_cap is None else d.ad_cap,
                "scope_room": (math.inf if d.scope_cap is None else d.scope_cap)
                - in_scope.get(scope, 0),
                "budget_left": budget_left}
        new = amount
        if new != whole_dollars(new):
            new = whole_dollars(new)
            corrections.append({"part": part, "kind": "corrected", "before": amount, "after": new,
                                "rule": "floor_whole_dollars"})
        binding = min(room, key=lambda k: room[k])
        if new > room[binding]:
            clamped = max(whole_dollars(room[binding]), 0)
            corrections.append({"part": part, "kind": "corrected", "before": new, "after": clamped,
                                "rule": f"clamp_{binding}"})
            new = clamped
        if new <= 0:
            corrections.append({"part": part, "kind": "rejected", "before": before, "after": None,
                                "rule": "no_room" if amount > 0 else "non_positive_amount"})
            continue
        corrected.append({"ad_id": ad, "scope_id": scope, "amount": new})
        in_scope[scope] = in_scope.get(scope, 0) + new
        budget_left -= new

    # 2. reference fill and justified fill
    reference = ctx.reference_fill()
    exclusions, holds, fixed, applied, refused = _rule_effects(ctx, rule_ids)
    justified = ctx.fill(exclusions=exclusions, holds=holds, fixed=fixed) \
        if (exclusions or holds or fixed) else reference
    plan_set = {(a["ad_id"], a["scope_id"], a["amount"]) for a in corrected}
    ref_set, just_set = reference.as_set(), justified.as_set()

    if plan_set == just_set:
        final = corrected
        for x in sorted(just_set ^ ref_set):
            corrections.append({"part": _part(x[0], x[1]), "kind": "accepted_deviation",
                                "before": {"reference": x in ref_set, "amount": x[2]},
                                "after": {"plan": x in just_set, "amount": x[2]},
                                "rule": [r["rule"] for r in applied]})
    else:
        final = [{"ad_id": a["ad_id"], "scope_id": a["scope_id"], "amount": a["amount"]}
                 for a in justified.allocations]
        plan_by = {(a["ad_id"], a["scope_id"]): a["amount"] for a in corrected}
        just_by = {(a["ad_id"], a["scope_id"]): a["amount"] for a in final}
        for pair in list(dict.fromkeys(list(plan_by) + list(just_by))):
            if plan_by.get(pair) != just_by.get(pair):
                corrections.append({
                    "part": _part(*pair), "kind": "overridden",
                    "before": plan_by.get(pair), "after": just_by.get(pair),
                    "rule": ("justified fill (" + ", ".join(r["rule"] for r in applied) + ")")
                    if applied else "reference fill: deviation without a checkable rule_ref"})

    total = sum(a["amount"] for a in final)
    return VerifiedPlan(final, money(ctx.budget - total), reference, justified, corrections,
                        applied, refused)


def reference_plan(ctx: CaseAllocation) -> dict[str, Any]:
    """The plan used with ``--llm off``: the reference fill, no rule refs."""
    return {"allocations": [{"ad_variant_id": a["ad_id"], "scope_id": a["scope_id"],
                             "allocation_usd": a["amount"]}
                            for a in ctx.reference_fill().allocations], "rule_refs": []}


def rules_plan(ctx: CaseAllocation) -> dict[str, Any]:
    """The scored-run plan without a planner (R45): the fill with every
    validated, checkable extra rule of the request applied, citing them all.
    The verifier then re-checks it like any plan (unchecked kinds are refused
    there and leave the reference fill in place)."""
    ids = [r["id"] for r in getattr(ctx, "extra_rules", []) or []
           if r.get("kind") in CHECKABLE_KINDS]
    if not ids:
        return reference_plan(ctx)
    exclusions, holds, fixed, _, _ = _rule_effects(ctx, ids)
    fill = ctx.fill(exclusions=exclusions, holds=holds, fixed=fixed)
    return {"allocations": [{"ad_variant_id": a["ad_id"], "scope_id": a["scope_id"],
                             "allocation_usd": a["amount"]} for a in fill.allocations],
            "rule_refs": ids}
