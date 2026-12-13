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
                                                                 else the one dollar
                                                                 amount of the rule's span
                                                                 (see below), or nothing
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
``max_options``     ``{"n"}``                                    keep at most n qualifying
                                                                 pairs not excluded by
                                                                 another rule: the first n
                                                                 in rank order, or among
                                                                 fixed blocks the subset
                                                                 with the best projected
                                                                 total (see below);
                                                                 smallest n wins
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
- ``hold_all``: the whole budget stays unallocated if the condition holds on
  **every** eligible pair ("neither offers X"): every campaign ad in an
  eligible scope, qualifying or not. A null fact is not a hold, so one
  unknown pair keeps the budget in play (it is listed as ``unknown``).

The condition is checked on ``subject_ad_id``'s facts (any of its pairs,
qualifying or not; refused if they disagree, unless ``scope_id`` narrows them)
and the effect applies to ``target``: an ad ID or ``"all"``. By default both are
each qualifying pair itself. ``test_price`` without ``arms`` assumes a two-arm
comparison and records that; it is refused when a selected limit row prices the
test differently. Its cost is never subtracted from the budget (§2.1, R29):
``VerifiedPlan.test_inputs`` carries it with ``available_for_test_usd`` =
budget - rollout for ``test_shortfall``.

``block_quote`` block amounts: a pair's selected limit row price
(``block_quote_usd``) always wins. A qualifying pair without one takes the
rule's verified span price when that span holds exactly one dollar amount
("one more $125 block"): for the pairs of the ads the question names, or
every qualifying pair if it names none. Otherwise the pair has no block; no
block at all refuses the rule.

``max_options`` among fixed blocks (judgment; no worked sample covers it):
when every pair the cap would choose from is a fixed ``block_quote`` block,
rank order (a per-dollar rate) is the wrong test, because whole blocks cannot
be split. The cap then keeps the subset of at most n blocks that fits the
fill (budget, scope and ad caps, holds) and maximizes the projected objective
total: projected outcomes = floor(block / historical spend x qualifying
outcomes) for ``max_confirmed_outcomes`` and ``cost_per_outcome``; projected
net = block / historical spend x historical net for ``net_value``. Ties go to
rank order. The projections are recorded in ``rules_applied``.

``recommend_if`` subject: with no ``scope_id`` and several subject pairs, the
subject's pairs in eligible scopes of the case are read ("the current
cohort"); the rule is refused only if that is still not exactly one pair. A
settled report with 0 qualifying outcomes (primary reason ``zero outcomes``:
the count is known, only the cost per outcome is undefined) is a known 0; a
pending count stays unknown.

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

import itertools
import math
import re
from dataclasses import dataclass, field
from fractions import Fraction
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
            blocks, span_note = _blocks(ctx, args, rule.get("span"))
            if not blocks:
                refused.append({"rule": rid, "kind": kind,
                                "why": "no qualifying pair has a selected limit row that states "
                                       "a block quote" + (f", and {span_note}" if span_note
                                                          else "")})
                continue
            for pair, (block, _) in blocks.items():
                fixed[pair] = block
            applied.append({"rule": rid, "kind": kind,
                            "blocks": [{"pair": list(p), "block_usd": b, **src}
                                       for p, (b, src) in blocks.items()]})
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
                            "held_all": res["hold_all"],
                            **({"checked_on": res["checked_on"]} if "checked_on" in res
                               else {})})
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
        # max_options: keep at most n qualifying pairs that no other rule excluded
        # (the smallest n wins when several are cited): the first n in rank order,
        # or, when all of them are fixed blocks, the best-projecting subset
        n = min(c[1] for c in caps)
        open_pairs = [d.pair for d in ctx.order if d.pair not in exclusions]
        sel = None
        if len(open_pairs) > n and all(p in fixed for p in open_pairs):
            sel = _choose_blocks(ctx, open_pairs, n, fixed, holds, exclusions)
        if sel is not None and sel.get("kept") is not None:
            kept = sel["kept"]
            dropped = [p for p in open_pairs if p not in kept]
        else:
            kept, dropped = open_pairs[:n], open_pairs[n:]
        exclusions.update(dropped)
        for rid, k in caps:
            applied.append({"rule": rid, "kind": "max_options", "n": k, "n_used": n,
                            "selection": "rank_order" if sel is None or sel.get("kept") is None
                            else "projected_objective",
                            "kept": [list(p) for p in kept],
                            "excluded": [list(p) for p in dropped],
                            **({"block_choice": sel["record"]} if sel else {})})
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
    sh = _subject_holds(ctx, c, subject, args.get("scope_id"), eligible_scope=True)
    if "why" in sh:
        return sh
    return {"holds": sh["holds"], "subject": subject, "target": target, "field": c["field"],
            "op": c["op"], "value": c["value"], "met": [list(p) for p in sh["met"]],
            "unknown": [list(p) for p in sh["unknown"]], "read_on": sh["read_on"],
            "facts": sh["facts"]}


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
    q = m.qualifying_outcomes
    if q is None and m.primary.status != "pending" and m.primary.reason == "zero outcomes":
        q = 0           # a settled report of 0: the count is known, only the CPO is undefined
    return {"qualifying_outcomes": q, "primary.status": m.primary.status,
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
                   scope: str | None, eligible_scope: bool = False) -> dict[str, Any]:
    """The condition read once on ``subject``'s facts (any of its pairs,
    qualifying or not; ``scope`` narrows them): {holds: True / False / None
    (unknown), pairs, met, unknown, read_on, facts}, or {"why"}.

    ``eligible_scope`` (recommend_if): with no ``scope`` and several subject
    pairs, read only the subject's pairs in eligible scopes, and refuse unless
    that leaves exactly one."""
    subj = [d for d in ctx.decisions if d.ad_id == subject and (not scope or d.scope_id == scope)]
    if not subj:
        return {"why": f"subject {subject!r} has no pair in this case"}
    read_on = f"scope {scope}" if scope else ("its only pair" if len(subj) == 1 else "all pairs")
    if eligible_scope and not scope and len(subj) > 1:
        el = [d for d in subj if d.metrics.eligible]
        if len(el) != 1:
            return {"why": f"subject {subject!r} has {len(el)} pairs in eligible scopes "
                           f"({sorted(d.pair for d in el)}), not exactly one; give scope_id"}
        subj, read_on = el, "its pair in an eligible scope"
    res, facts = {}, []
    for d in subj:
        fact = pair_fact(d, cond["field"])
        res[d.pair] = None if fact is None else bool(_OPS[cond["op"]](fact, cond["value"]))
        facts.append({"pair": list(d.pair), "fact": fact, "eligible": d.metrics.eligible,
                      "primary_status": d.metrics.primary.status,
                      "primary_reason": d.metrics.primary.reason})
    known = {v for v in res.values() if v is not None}
    if len(known) > 1:
        return {"why": f"the condition differs across the subject's pairs {sorted(res)}; "
                       "give scope_id"}
    return {"holds": None if None in res.values() else known.pop(), "pairs": list(res),
            "met": [p for p, v in res.items() if v is True],
            "unknown": [p for p, v in res.items() if v is None],
            "read_on": read_on, "facts": facts}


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
        # require / exclude_pair act on each qualifying pair; hold_all ("neither
        # offers X") reads every eligible pair, qualifying or not
        base = [d for d in ctx.decisions if eligible_option(d)] if effect == "hold_all" \
            else ctx.order
        pool = [d for d in base
                if (not legacy_ad or d.ad_id == legacy_ad) and (not scope or d.scope_id == scope)]
        if target not in (None, "", "all"):
            pool = [d for d in pool if d.ad_id == target]
            if not any(d.ad_id == target for d in ctx.decisions):
                return {"why": f"target {target!r} is not an ad of this case"}
        res = {d.pair: holds(d) for d in pool}
        if effect == "hold_all":
            every = bool(res) and all(v is True for v in res.values())
            return {**out, "met": [p for p, v in res.items() if v is True],
                    "unknown": [p for p, v in res.items() if v is None],
                    "targets": list(res), "excluded": [], "condition_holds": every,
                    "checked_on": "every eligible pair", "hold_all": every}
        met = [p for p, v in res.items() if v is True]
        unknown = [p for p, v in res.items() if v is None]
        if effect == "require":
            excluded = [p for p, v in res.items() if v is not True]
        elif effect == "exclude_pair":
            excluded = met
        else:
            excluded = []
        return {**out, "met": met, "unknown": unknown, "targets": list(res),
                "excluded": excluded, "hold_all": False}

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


def eligible_option(d) -> bool:
    """A campaign ad in an eligible scope (qualifying or not): an option the
    question can mean by "neither" / "every option"."""
    return d.metrics.eligible and "not_campaign_ad" not in d.reasons


_AD_ID = re.compile(r"\bad_\d+\b")
_DOLLARS = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)")


def span_dollar_amounts(span: str | None) -> list[float]:
    """The distinct dollar amounts of a span, in order ("$125" -> [125.0])."""
    out: list[float] = []
    for m in _DOLLARS.finditer(span or ""):
        v = float(m.group(1).replace(",", ""))
        if v not in out:
            out.append(v)
    return out


def _blocks(ctx: CaseAllocation, args: Mapping[str, Any], span: str | None
            ) -> tuple[dict[tuple, tuple[float, dict]], str | None]:
    """({pair: (block_usd, source)}, note) for qualifying pairs. A selected limit
    row's ``block_quote_usd`` wins; a pair without one takes the span's dollar
    amount when the span holds exactly one, if the pair's ad is named in the
    question (or the question names no ad of a qualifying pair)."""
    pool = [d for d in ctx.order
            if (not args.get("ad_id") or d.ad_id == args["ad_id"])
            and (not args.get("scope_id") or d.scope_id == args["scope_id"])]
    out: dict[tuple, tuple[float, dict]] = {}
    for d in pool:
        lim = d.limit
        block = lim.block_quote_usd if (lim is not None and lim.selected) else None
        if isinstance(block, (int, float)) and block > 0:
            out[d.pair] = (block, {"limit_id": lim.limit_id})
    amounts = span_dollar_amounts(span)
    if len(amounts) != 1:
        return out, (f"the rule's span holds {len(amounts)} dollar amounts, not one"
                     if amounts else "the rule's span states no dollar amount")
    named = set(_AD_ID.findall(getattr(ctx.request, "question", "") or "")) \
        & {d.ad_id for d in ctx.order}
    for d in pool:
        if d.pair not in out and (not named or d.ad_id in named) and amounts[0] > 0:
            out[d.pair] = (money(amounts[0]),
                           {"source": "rule span",
                            "for": "ads named in the question" if named
                            else "every qualifying pair (no ad named)"})
    return out, None if out else "no qualifying pair for the span's amount"


def projected_objective(objective: str, d, block: float | int) -> float | int | None:
    """What one whole block projects for the objective, from the pair's history:
    floor(block / spend x qualifying outcomes) for outcome objectives, block /
    spend x net for ``net_value`` (rounded to cents). None if the inputs are."""
    m = d.metrics
    if not m.spend_usd:
        return None
    share = Fraction(str(block)) / Fraction(str(m.spend_usd))
    if objective in ("max_confirmed_outcomes", "cost_per_outcome"):
        q = pair_fact(d, "qualifying_outcomes")
        return None if q is None else math.floor(share * q)
    if objective == "net_value":
        if m.primary.value is None:
            return None
        return money(round(float(share * Fraction(str(m.primary.value))), 2))
    return None


def _choose_blocks(ctx: CaseAllocation, open_pairs: list, n: int, fixed: Mapping,
                   holds: Mapping, exclusions: set) -> dict[str, Any]:
    """max_options among fixed blocks: the subset of at most n blocks that the
    fill books in full and that maximizes the projected objective total; ties go
    to rank order. ``kept`` is None when a projection is unknown (rank order)."""
    objective = ctx.request.objective
    proj = {}
    for p in open_pairs:
        d = ctx.decision(*p)
        proj[p] = {"pair": list(p), "block_usd": money(fixed[p]), "spend_usd": d.metrics.spend_usd,
                   "qualifying_outcomes": pair_fact(d, "qualifying_outcomes"),
                   "primary_value": d.metrics.primary.value,
                   "projected": projected_objective(objective, d, fixed[p])}
    record: dict[str, Any] = {"objective": objective,
                              "projection": ("floor(block / spend x qualifying_outcomes)"
                                             if objective != "net_value"
                                             else "block / spend x net"),
                              "blocks": list(proj.values()), "candidates": []}
    if any(v["projected"] is None for v in proj.values()):
        record["note"] = "a projection is unknown: rank order kept"
        return {"kept": None, "record": record}
    best = None
    for k in range(1, n + 1):
        for subset in itertools.combinations(open_pairs, k):      # rank order kept
            others = set(open_pairs) - set(subset)
            f = ctx.fill(order=list(subset), exclusions=set(exclusions) | others,
                         holds=holds, fixed=fixed)
            booked = {(a["ad_id"], a["scope_id"]) for a in f.allocations}
            fits = booked == set(subset)
            total = money(sum(proj[p]["projected"] for p in subset))
            record["candidates"].append({"pairs": [list(p) for p in subset], "fits": fits,
                                         "projected_total": total})
            if not fits:
                continue
            key = (total, [-open_pairs.index(p) for p in subset])
            if best is None or (key[0] > best[0][0]) or (
                    key[0] == best[0][0]
                    and sorted(open_pairs.index(p) for p in subset)
                    < sorted(open_pairs.index(p) for p in best[1])):
                best = (key, subset)
    if best is None:
        record["note"] = "no subset of blocks fits: rank order kept"
        return {"kept": None, "record": record}
    record["chosen"] = [list(p) for p in best[1]]
    record["chosen_total"] = best[0][0]
    return {"kept": list(best[1]), "record": record}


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
