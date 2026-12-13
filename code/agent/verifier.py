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

==================  ===========================================  ==========================
kind                args                                         effect
==================  ===========================================  ==========================
``min_outcomes``    ``{"min_outcomes": n}``                      exclude qualifying pairs
                                                                 with fewer confirmed
                                                                 outcomes
``hold_for_test``   ``{"amount_usd": x}``                        hold x from the budget
``block_quote``     ``{"ad_id"?, "scope_id"?}`` (a flag only)    book exactly the block
                                                                 of each qualifying pair
                                                                 whose selected limit row
                                                                 states one
                                                                 (``block_quote_usd``),
                                                                 or nothing
``leave_open_if``   ``{"field", "op", "value", "effect",         evaluate the condition on
                    "subject_ad_id"?, "target"?,                 the subject's facts and
                    "scope_id"?}``                               apply the effect to the
                                                                 target (see below)
``test_price``      ``{"per_arm_usd", "arms"?, "fees_usd"?}``    no change to the fill:
                                                                 cost = per_arm x arms +
                                                                 fees, cross-checked
                                                                 against the selected
                                                                 limit rows' test terms,
                                                                 compared with budget -
                                                                 rollout (``test_inputs``)
``max_options``     ``{"n"}``                                    keep the first n
                                                                 qualifying pairs in rank
                                                                 order not excluded by
                                                                 another rule; exclude the
                                                                 rest (smallest n wins)
``recommend_if``    ``{"field", "op", "value",                   no change to the fill:
                    "target_ad_id", "subject_ad_id"?,            the condition on the
                    "scope_id"?}``                               subject's facts (default
                                                                 the target) goes to
                                                                 ``recommend_inputs``
                                                                 {holds, subject, target}
                                                                 for phase 6
==================  ===========================================  ==========================

``leave_open_if`` fields come from :data:`FACT_FIELDS`, operators from
:data:`CONDITION_OPS`, effects from :data:`LEAVE_OPEN_EFFECTS`:

- ``require``: only pairs that meet the condition may be funded ("only if X";
  the model never negates a condition). A null fact (e.g. a pending count)
  does not meet it, so the pair is not funded; it is listed as ``unknown``.
- ``exclude_pair``: pairs that meet the condition are not funded ("unless X",
  "not if X"); a null fact leaves the pair in and is listed as ``unknown``.
- ``hold_all``: the whole budget stays unallocated if the condition holds.

The condition is checked on ``subject_ad_id``'s facts (any of its pairs,
qualifying or not; refused if they disagree, unless ``scope_id`` narrows them)
and the effect applies to ``target``: an ad ID or ``"all"``. By default both are
each qualifying pair itself. ``test_price`` without ``arms`` assumes a two-arm
comparison and records that; it is refused when a selected limit row prices the
test differently. Its cost is never subtracted from the budget (§2.1, R29):
``VerifiedPlan.test_inputs`` carries it with ``available_for_test_usd`` =
budget - rollout for ``test_shortfall``. The block amount of ``block_quote``
always comes from the limit row, never from the question.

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

CHECKABLE_KINDS: tuple[str, ...] = ("min_outcomes", "hold_for_test", "block_quote",
                                    "leave_open_if", "test_price", "max_options", "recommend_if")
# kinds the verifier evaluates and records, but that never change the fill
RECORD_ONLY_KINDS: tuple[str, ...] = ("test_price", "recommend_if")
# leave_open_if vocabulary (also the interpretation schema's enums)
FACT_FIELDS: tuple[str, ...] = ("qualifying_outcomes", "primary.status", "primary.value",
                                "secondary.status", "secondary.value", "spend_usd")
STATUS_FIELDS: tuple[str, ...] = ("primary.status", "secondary.status")
CONDITION_OPS: tuple[str, ...] = ("==", "!=", "<", "<=", ">", ">=")
LEAVE_OPEN_EFFECTS: tuple[str, ...] = ("require", "exclude_pair", "hold_all")
TARGET_ALL = "all"
DEFAULT_ARMS = 2                # a comparison has two arms unless the text says otherwise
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
    test_inputs: list[dict[str, Any]] = field(default_factory=list)   # test_shortfall inputs
    recommend_inputs: list[dict[str, Any]] = field(default_factory=list)  # recommend_if results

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
                "test_inputs": self.test_inputs, "recommend_inputs": self.recommend_inputs,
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
    applied, refused, caps = [], [], []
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
            blocks = _limit_blocks(ctx, args)
            if not blocks:
                refused.append({"rule": rid, "kind": kind,
                                "why": "no qualifying pair has a selected limit row that states "
                                       "a block quote"})
                continue
            for pair, (block, limit_id) in blocks.items():
                fixed[pair] = block
            applied.append({"rule": rid, "kind": kind,
                            "blocks": [{"pair": list(p), "block_usd": b, "limit_id": lid}
                                       for p, (b, lid) in blocks.items()]})
        elif kind == "leave_open_if":
            res = _condition(ctx, args)
            if "why" in res:
                refused.append({"rule": rid, "kind": kind, "why": res["why"]})
                continue
            exclusions.update(res["excluded"])
            if res["hold_all"]:
                holds[BUDGET_HOLD] = ctx.budget
            applied.append({"rule": rid, "kind": kind, "field": args["field"], "op": args["op"],
                            "value": res["value"], "effect": args["effect"],
                            "subject": res["subject"], "target": res["target"],
                            "condition_holds": res.get("condition_holds"),
                            "met": [list(p) for p in res["met"]],
                            "unknown": [list(p) for p in res["unknown"]],
                            "excluded": [list(p) for p in res["excluded"]],
                            "held_all": res["hold_all"]})
        elif kind == "max_options":
            n = args.get("n")
            if isinstance(n, bool) or not isinstance(n, (int, float)) or n < 1 or n != int(n):
                refused.append({"rule": rid, "kind": kind, "why": f"n {n!r} is not a whole "
                                                                   "number >= 1"})
                continue
            caps.append((rid, int(n)))          # applied last, after the other exclusions
        elif kind == "recommend_if":
            res = _recommend(ctx, args)
            if "why" in res:
                refused.append({"rule": rid, "kind": kind, "why": res["why"]})
                continue
            applied.append({"rule": rid, "kind": kind, **res})
        elif kind == "test_price":
            # Not a hold (§2.1, R29): the test cost is compared with budget - rollout
            # after the fill (test_inputs), never subtracted from it.
            res = _test_cost(ctx, args)
            if "why" in res:
                refused.append({"rule": rid, "kind": kind, "why": res["why"]})
                continue
            applied.append({"rule": rid, "kind": kind, **res})
    if caps:
        # max_options: keep the first n qualifying pairs in rank order that no other
        # rule excluded; the smallest n wins when several are cited
        n = min(c[1] for c in caps)
        open_pairs = [d.pair for d in ctx.order if d.pair not in exclusions]
        kept, dropped = open_pairs[:n], open_pairs[n:]
        exclusions.update(dropped)
        for rid, k in caps:
            applied.append({"rule": rid, "kind": "max_options", "n": k, "n_used": n,
                            "kept": [list(p) for p in kept],
                            "excluded": [list(p) for p in dropped]})
    return exclusions, holds, fixed, applied, refused


def _recommend(ctx: CaseAllocation, args: Mapping[str, Any]) -> dict[str, Any]:
    """recommend_if: the condition on ``subject_ad_id``'s facts (default: the
    ``target_ad_id`` itself). Never changes the fill; phase 6 reads it."""
    c = _parse_condition(args)
    if "why" in c:
        return c
    target = args.get("target_ad_id")
    if not target:
        return {"why": "recommend_if needs target_ad_id (the ad the recommendation is about)"}
    if not any(d.ad_id == target for d in ctx.decisions):
        return {"why": f"target {target!r} is not an ad of this case"}
    subject = args.get("subject_ad_id") or target
    sh = _subject_holds(ctx, c, subject, args.get("scope_id"))
    if "why" in sh:
        return sh
    return {"holds": sh["holds"], "subject": subject, "target": target, "field": c["field"],
            "op": c["op"], "value": c["value"], "met": [list(p) for p in sh["met"]],
            "unknown": [list(p) for p in sh["unknown"]]}


def _num(x: Any) -> float | None:
    if isinstance(x, bool):
        return None
    if isinstance(x, (int, float)):
        return float(x)
    try:
        return float(str(x).replace(",", "").replace("$", "").strip())
    except (TypeError, ValueError):
        return None


def pair_fact(d, field_name: str) -> Any:
    """One :data:`FACT_FIELDS` value of a pair decision."""
    m = d.metrics
    return {"qualifying_outcomes": m.qualifying_outcomes, "primary.status": m.primary.status,
            "primary.value": m.primary.value, "secondary.status": m.secondary.status,
            "secondary.value": m.secondary.value, "spend_usd": m.spend_usd}[field_name]


_OPS = {"==": lambda a, b: a == b, "!=": lambda a, b: a != b, "<": lambda a, b: a < b,
        "<=": lambda a, b: a <= b, ">": lambda a, b: a > b, ">=": lambda a, b: a >= b}


def _parse_condition(args: Mapping[str, Any]) -> dict[str, Any]:
    """field / op / value of a leave_open_if or recommend_if condition, or {"why"}."""
    f, op = args.get("field"), args.get("op")
    if f not in FACT_FIELDS:
        return {"why": f"field {f!r} is not one of {FACT_FIELDS}"}
    if op not in CONDITION_OPS:
        return {"why": f"operator {op!r} is not one of {CONDITION_OPS}"}
    if f in STATUS_FIELDS:
        if op not in ("==", "!="):
            return {"why": f"a status field takes == or !=, not {op}"}
        value: Any = str(args.get("value") or "").strip().lower()
        if not value:
            return {"why": "no status value"}
    else:
        value = _num(args.get("value"))
        if value is None:
            return {"why": f"value {args.get('value')!r} is not a number"}
    return {"field": f, "op": op, "value": value}


def _subject_holds(ctx: CaseAllocation, cond: Mapping[str, Any], subject: str,
                   scope: str | None) -> dict[str, Any]:
    """The condition read once on ``subject``'s facts (any of its pairs,
    qualifying or not; ``scope`` narrows them): {holds: True / False / None
    (unknown), pairs, met, unknown}, or {"why"}."""
    subj = [d for d in ctx.decisions if d.ad_id == subject and (not scope or d.scope_id == scope)]
    if not subj:
        return {"why": f"subject {subject!r} has no pair in this case"}
    res = {}
    for d in subj:
        fact = pair_fact(d, cond["field"])
        res[d.pair] = None if fact is None else bool(_OPS[cond["op"]](fact, cond["value"]))
    known = {v for v in res.values() if v is not None}
    if len(known) > 1:
        return {"why": f"the condition differs across the subject's pairs {sorted(res)}; "
                       "give scope_id"}
    return {"holds": None if None in res.values() else known.pop(), "pairs": list(res),
            "met": [p for p, v in res.items() if v is True],
            "unknown": [p for p, v in res.items() if v is None]}


def _condition(ctx: CaseAllocation, args: Mapping[str, Any]) -> dict[str, Any]:
    """Evaluate a leave_open_if condition. ``{"why"}`` when the rule is malformed.

    Without ``subject_ad_id`` each qualifying pair (of ``target``, if given) is
    its own subject. With ``subject_ad_id`` the condition is read once, on that
    ad's facts (any of its pairs, qualifying or not; ``scope_id`` narrows them),
    and the effect lands on ``target``: an ad ID, ``"all"``, or by default the
    subject's own pairs. Returns ``met`` / ``unknown`` subject pairs, the target
    pairs, and ``excluded`` / ``hold_all`` for the effect."""
    effect = args.get("effect")
    c = _parse_condition(args)
    if "why" in c:
        return c
    if effect not in LEAVE_OPEN_EFFECTS:
        return {"why": f"effect {effect!r} is not one of {LEAVE_OPEN_EFFECTS}"}
    f, op, value = c["field"], c["op"], c["value"]
    subject, target = args.get("subject_ad_id"), args.get("target")
    scope = args.get("scope_id")
    legacy_ad = args.get("ad_id")            # schema v2: restricts each-pair mode to one ad

    def holds(d) -> bool | None:
        fact = pair_fact(d, f)
        return None if fact is None else bool(_OPS[op](fact, value))

    def target_pairs(default: list) -> list | None:
        if target in (None, ""):
            return default
        if target == "all":
            return [d.pair for d in ctx.order]
        if not any(d.ad_id == target for d in ctx.decisions):
            return None
        return [d.pair for d in ctx.order if d.ad_id == target]

    out: dict[str, Any] = {"value": value, "subject": subject or "each pair",
                           "target": target or ("subject" if subject else "each pair")}
    if not subject:
        pool = [d for d in ctx.order
                if (not legacy_ad or d.ad_id == legacy_ad) and (not scope or d.scope_id == scope)]
        if target not in (None, "", "all"):
            pool = [d for d in pool if d.ad_id == target]
            if not any(d.ad_id == target for d in ctx.decisions):
                return {"why": f"target {target!r} is not an ad of this case"}
        res = {d.pair: holds(d) for d in pool}
        met = [p for p, v in res.items() if v is True]
        unknown = [p for p, v in res.items() if v is None]
        if effect == "require":
            excluded = [p for p, v in res.items() if v is not True]
        elif effect == "exclude_pair":
            excluded = met
        else:
            excluded = []
        return {**out, "met": met, "unknown": unknown, "targets": list(res),
                "excluded": excluded, "hold_all": effect == "hold_all" and bool(met)}

    sh = _subject_holds(ctx, c, subject, scope)
    if "why" in sh:
        return sh
    cond, res = sh["holds"], dict.fromkeys(sh["pairs"])
    if effect == "hold_all" and target not in (None, "", "all"):
        return {"why": "hold_all holds the whole budget; target must be empty or 'all'"}
    tps = target_pairs([d.pair for d in ctx.order if d.pair in res])
    if tps is None:
        return {"why": f"target {target!r} is not an ad of this case"}
    if effect == "require":
        excluded = tps if cond is not True else []
    elif effect == "exclude_pair":
        excluded = tps if cond is True else []
    else:
        excluded = []
    return {**out, "met": sh["met"], "unknown": sh["unknown"], "targets": tps,
            "condition_holds": cond, "excluded": excluded,
            "hold_all": effect == "hold_all" and cond is True}


def _limit_blocks(ctx: CaseAllocation, args: Mapping[str, Any]) -> dict[tuple, tuple]:
    """{pair: (block_usd, limit_id)} for qualifying pairs whose selected limit
    row states a whole-block price."""
    out = {}
    for d in ctx.order:
        if args.get("ad_id") and d.ad_id != args["ad_id"]:
            continue
        if args.get("scope_id") and d.scope_id != args["scope_id"]:
            continue
        lim = d.limit
        block = lim.block_quote_usd if (lim is not None and lim.selected) else None
        if isinstance(block, (int, float)) and block > 0:
            out[d.pair] = (block, lim.limit_id)
    return out


def _test_cost(ctx: CaseAllocation, args: Mapping[str, Any]) -> dict[str, Any]:
    """Test cost = per_arm x arms + fees, cross-checked against the selected
    limit rows' test terms (when any row prices a test). It feeds
    ``test_shortfall`` (phase 6); it does not change the fill."""
    per_arm = _num(args.get("per_arm_usd"))
    if per_arm is None or per_arm < 0:
        return {"why": "per_arm_usd is not a number"}
    arms_given = args.get("arms")
    arms = DEFAULT_ARMS if arms_given is None else _num(arms_given)
    if arms is None or arms < 1 or arms != int(arms):
        return {"why": f"arms {arms_given!r} is not a whole number"}
    fees = _num(args.get("fees_usd")) if args.get("fees_usd") is not None else 0.0
    if fees is None or fees < 0:
        return {"why": "fees_usd is not a number"}
    hold = per_arm * int(arms) + fees          # the estimated test cost
    hold = int(hold) if float(hold).is_integer() else round(hold, 2)
    priced, matched = [], None
    seen = set()
    for d in ctx.decisions:
        lim = d.limit
        if lim is None or not lim.selected or lim.limit_id in seen:
            continue
        seen.add(lim.limit_id)
        tt = lim.test_terms or {}
        slot_totals = [s.get("total_usd") for s in (tt.get("slots") or {}).values()
                       if s.get("total_usd") is not None]
        if tt.get("per_arm_usd") is None and tt.get("setup_usd") is None and not slot_totals:
            continue
        priced.append(lim.limit_id)
        ok_terms = (tt.get("per_arm_usd") is not None
                    and abs(tt["per_arm_usd"] - per_arm) < 0.005
                    and abs((tt.get("setup_usd") or 0) - fees) < 0.005)
        ok_slot = any(abs(t - hold) < 0.005 for t in slot_totals)
        if (ok_terms or ok_slot) and matched is None:
            matched = lim.limit_id
    if priced and matched is None:
        return {"why": f"test price {per_arm} x {int(arms)} + {fees} = {hold} disagrees with "
                       f"the test terms of the selected limit row(s) {priced}"}
    return {"test_cost_usd": hold, "per_arm_usd": per_arm, "arms": int(arms),
            "arms_assumed": arms_given is None, "fees_usd": fees,
            "cross_checked_with": matched}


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
                        applied, refused, test_inputs(ctx.budget, total, applied),
                        [{"rule": a["rule"], **{k: a[k] for k in ("holds", "subject", "target",
                                                                   "field", "op", "value")}}
                         for a in applied if a["kind"] == "recommend_if"])


def test_inputs(budget: float | int, rollout: float | int,
                applied: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``test_shortfall`` inputs for comparisons_json (R9, R29): each applied
    test_price's cost against ``available_for_test_usd`` = budget - rollout."""
    available = money(budget - rollout)
    out = []
    for a in applied:
        if a.get("kind") != "test_price":
            continue
        cost = a["test_cost_usd"]
        out.append({"rule": a["rule"], "estimated_cost_usd": cost,
                    "available_for_test_usd": available,
                    "test_shortfall_usd": money(cost - available),     # <= 0 means it fits
                    "fits_budget": cost <= available,
                    "cross_checked_with": a.get("cross_checked_with")})
    return out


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
