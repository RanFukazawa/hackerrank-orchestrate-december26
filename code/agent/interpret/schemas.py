"""Reading schemas of the interpretation layer and their validators (§2.6.1).

Four kinds of static text, each read into one schema:

=============  ==========================  =====================================
kind           input                       reading
=============  ==========================  =====================================
``question``   request question            RequestSpec
``limit``      ``ad_limits.reason``        LimitReading
``definition`` ``measurement_definition``  DefinitionEffect
``audit``      A/B arm audit text          AuditReading
=============  ==========================  =====================================

Response schemas use the Gemini ``responseSchema`` subset (OpenAPI types,
``nullable``, ``enum``); enums come from the code's vocabularies, so the model
cannot invent a category.

**Spans, not numbers.** Every number, ID or phrase the model extracts carries a
verbatim span of its source text. ``validate_*`` checks that each span is in
the source (whitespace and quote style normalized) and that each value parses
from its span; any failure rejects the reading with a list of errors, which
go back to the model with the item in a later batch.
"""
from __future__ import annotations

import re
from typing import Any

from ..audit import AUDIT_FLAGS, is_clean
from ..limits import LIMIT_STATUS_TAGS
from ..measurement import EFFECTS
from ..measurement import STATUSES
from ..rules import TYPES
from ..verifier import (CONDITION_OPS, FACT_FIELDS, LEAVE_OPEN_EFFECTS, STATUS_FIELDS,
                        TARGET_ALL)

KINDS: tuple[str, ...] = ("question", "limit", "definition", "audit")

RULE_KINDS: tuple[str, ...] = ("min_outcomes", "reference_delivery", "block_quote", "per_ad_value",
                               "test_price", "result_date", "hold_for_test", "leave_open_if",
                               "max_options", "recommend_if", "creative_requirement", "other")
ANSWER_KINDS: tuple[str, ...] = ("allocation", "comparison", "creative", "count", "yes_no",
                                 "explanation")
MEDIA_KINDS: tuple[str, ...] = ("text_only", "image", "gallery", "video")
TEST_TERM_FIELDS: tuple[str, ...] = ("per_arm_usd", "setup_usd", "required_per_arm",
                                     "available_per_arm", "daily_per_arm", "review_days")
LIMIT_NUMBER_FIELDS: tuple[str, ...] = ("contribution_usd", "block_quote_usd", "cap_in_text_usd")
RULE_NUMBER_ARGS: tuple[str, ...] = ("min_outcomes", "amount_usd", "value_usd")
# test_price numbers, each checked against its own span (args.<name>_span), else the rule span
TEST_PRICE_ARGS: tuple[str, ...] = ("per_arm_usd", "arms", "fees_usd")
RULE_ID_ARGS: tuple[str, ...] = ("ad_id", "scope_id", "delivery_id")

S, N, I, B, O, A = "STRING", "NUMBER", "INTEGER", "BOOLEAN", "OBJECT", "ARRAY"


def _nullable(t: str, **kw: Any) -> dict:
    return {"type": t, "nullable": True, **kw}


def _obj(props: dict, required: list[str] | None = None, nullable: bool = False) -> dict:
    o: dict[str, Any] = {"type": O, "properties": props,
                         "required": list(props) if required is None else required}
    if nullable:
        o["nullable"] = True
    return o


_SPANS = {"type": A, "items": _obj({"field": {"type": S}, "span": {"type": S}})}

READING_SCHEMAS: dict[str, dict] = {
    "question": _obj({
        "type": {"type": S, "enum": list(TYPES) + ["none"]},
        "facets": {"type": A, "items": {"type": S, "enum": list(TYPES)}},
        "sub_questions": {"type": A, "items": _obj({
            "id": {"type": S}, "text": {"type": S},
            "answer_kind": {"type": S, "enum": list(ANSWER_KINDS)}})},
        "extra_rules": {"type": A, "items": _obj({
            "kind": {"type": S, "enum": list(RULE_KINDS)},
            "span": {"type": S},
            "args": _obj({
                "min_outcomes": _nullable(I), "amount_usd": _nullable(N),
                "value_usd": _nullable(N),
                "ad_id": _nullable(S), "scope_id": _nullable(S), "delivery_id": _nullable(S),
                "date": _nullable(S), "condition": _nullable(S), "element": _nullable(S),
                # leave_open_if: a structured condition on one pair fact
                "field": _nullable(S, enum=list(FACT_FIELDS)),
                "op": _nullable(S, enum=list(CONDITION_OPS)),
                "value": _nullable(S),
                "effect": _nullable(S, enum=list(LEAVE_OPEN_EFFECTS)),
                "span": _nullable(S),
                "subject_ad_id": _nullable(S), "target": _nullable(S),
                # recommend_if: the ad the recommendation is about
                "target_ad_id": _nullable(S),
                # max_options: at most n options funded
                "n": _nullable(I),
                # test_price: per-arm media price, number of arms, one-time fees
                "per_arm_usd": _nullable(N), "arms": _nullable(I), "fees_usd": _nullable(N),
                "per_arm_usd_span": _nullable(S), "arms_span": _nullable(S),
                "fees_usd_span": _nullable(S)},
                required=[])})},
        "ids_mentioned": {"type": A, "items": {"type": S}},
    }),
    "limit": _obj({
        "status_tags": {"type": A, "items": {"type": S, "enum": list(LIMIT_STATUS_TAGS)}},
        "creative_requirement": _obj({
            "text_span": {"type": S},
            "elements": {"type": A, "items": {"type": S}},
            "media_kind": _nullable(S, enum=list(MEDIA_KINDS)),
            "max_video_seconds": _nullable(I)}, required=["text_span", "elements"],
            nullable=True),
        "test_terms": _obj({f: _nullable(N) for f in TEST_TERM_FIELDS}, required=[],
                           nullable=True),
        **{f: _nullable(N) for f in LIMIT_NUMBER_FIELDS},
        "no_capacity": {"type": B},
        "spans": _SPANS,
        "notes": {"type": A, "items": {"type": S}},
    }, required=["status_tags", "creative_requirement", "test_terms", *LIMIT_NUMBER_FIELDS,
                 "no_capacity", "spans"]),
    "definition": _obj({
        "effect": {"type": S, "enum": list(EFFECTS)},
        "reason_span": _nullable(S),
    }),
    "audit": _obj({
        "flags": {"type": A, "items": {"type": S, "enum": list(AUDIT_FLAGS)}},
        "clean": {"type": B},
        "changed_element": _nullable(S),
        "evidence_spans": {"type": A, "items": _obj({"flag": {"type": S, "enum": list(AUDIT_FLAGS)},
                                                    "span": {"type": S}})},
    }),
}


def batch_schema(kind: str) -> dict:
    """One call answers a batch: ``{"items": [{"item_id": ..., "reading": {...}}]}``."""
    return _obj({"items": {"type": A, "items": _obj({
        "item_id": {"type": S}, "reading": READING_SCHEMAS[kind]})}})


# --------------------------------------------------------------------- spans
_QUOTES = str.maketrans({"“": '"', "”": '"', "‘": "'", "’": "'", "–": "-", "—": "-"})
_WORDS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
    "fifteen sixteen seventeen eighteen nineteen twenty".split())}
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?|\b(?:" + "|".join(_WORDS) + r")\b", re.I)
_ID = re.compile(r"\b(?:ad|scope|delivery|campaign|ad-limit|ab-test|arm|case)_\d+\b")


def norm(text: str | None) -> str:
    return " ".join((text or "").translate(_QUOTES).split())


def in_source(span: str | None, source: str) -> bool:
    s = norm(span)
    return bool(s) and s.lower() in norm(source).lower()


def numbers_in(span: str) -> list[float]:
    out = []
    for m in _NUMBER.finditer(norm(span)):
        tok = m.group(0)
        out.append(float(_WORDS[tok.lower()]) if tok.lower() in _WORDS
                   else float(tok.replace(",", "")))
    return out


def ids_in(text: str) -> set[str]:
    return set(_ID.findall(norm(text)))


def check_number(errors: list[str], field: str, value: Any, span: str | None, source: str) -> None:
    if value is None:
        return
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        errors.append(f"{field}: {value!r} is not a number")
        return
    if not span:
        errors.append(f"{field}={value}: no span given")
    elif not in_source(span, source):
        errors.append(f"{field}: span {span!r} is not verbatim in the source")
    elif not any(abs(v - float(value)) < 0.005 for v in numbers_in(span)):
        errors.append(f"{field}={value}: the value does not appear in its span {span!r}")


def check_id(errors: list[str], field: str, value: Any, span: str, source: str) -> None:
    if value in (None, ""):
        return
    if value not in ids_in(span) or value not in ids_in(source):
        errors.append(f"{field}={value!r}: the ID is not in its span / the source")


def check_span(errors: list[str], field: str, span: str | None, source: str,
               required: bool = True) -> None:
    if not span:
        if required:
            errors.append(f"{field}: missing span")
        return
    if not in_source(span, source):
        errors.append(f"{field}: {span!r} is not verbatim in the source")


# --------------------------------------------------------------------- validators
def _require_keys(errors: list[str], r: Any, keys: list[str]) -> bool:
    if not isinstance(r, dict):
        errors.append("reading is not an object")
        return False
    for k in keys:
        if k not in r:
            errors.append(f"missing key {k!r}")
    return not errors


def validate_question(r: Any, text: str) -> list[str]:
    e: list[str] = []
    if not _require_keys(e, r, ["type", "facets", "sub_questions", "extra_rules", "ids_mentioned"]):
        return e
    if r["type"] not in TYPES and r["type"] != "none":
        e.append(f"type {r['type']!r} not in the vocabulary")
    for f in r.get("facets") or []:
        if f not in TYPES:
            e.append(f"facet {f!r} not in the vocabulary")
    for i, sq in enumerate(r.get("sub_questions") or []):
        if sq.get("answer_kind") not in ANSWER_KINDS:
            e.append(f"sub_questions[{i}].answer_kind {sq.get('answer_kind')!r}")
        check_span(e, f"sub_questions[{i}].text", sq.get("text"), text)
    for i, rule in enumerate(r.get("extra_rules") or []):
        kind, span, args = rule.get("kind"), rule.get("span") or "", rule.get("args") or {}
        if kind not in RULE_KINDS:
            e.append(f"extra_rules[{i}].kind {kind!r} not in the vocabulary")
        check_span(e, f"extra_rules[{i}].span", span, text)
        for a in RULE_NUMBER_ARGS:
            check_number(e, f"extra_rules[{i}].args.{a}", args.get(a), span, text)
        for a in RULE_ID_ARGS:
            check_id(e, f"extra_rules[{i}].args.{a}", args.get(a), span, text)
        if args.get("date") and norm(args["date"]) not in norm(span):
            e.append(f"extra_rules[{i}].args.date {args['date']!r} not in its span")
        if kind == "min_outcomes" and args.get("min_outcomes") is None:
            e.append(f"extra_rules[{i}]: min_outcomes rule without args.min_outcomes")
        if kind == "hold_for_test" and args.get("amount_usd") is None:
            e.append(f"extra_rules[{i}]: hold_for_test rule without args.amount_usd")
        if kind == "leave_open_if":
            check_condition(e, f"extra_rules[{i}].args", args, text)
            check_id(e, f"extra_rules[{i}].args.subject_ad_id", args.get("subject_ad_id"),
                     span, text)
            tgt = args.get("target")
            if tgt not in (None, "", TARGET_ALL):
                check_id(e, f"extra_rules[{i}].args.target", tgt, span, text)
            if args.get("effect") == "hold_all" and tgt not in (None, "", TARGET_ALL):
                e.append(f"extra_rules[{i}].args.target: hold_all takes no target ad")
        if kind == "test_price":
            check_test_price(e, f"extra_rules[{i}].args", args, span, text)
        if kind == "max_options":
            n = args.get("n")
            if n is None:
                e.append(f"extra_rules[{i}]: max_options rule without args.n")
            elif not isinstance(n, int) or isinstance(n, bool) or n < 1:
                e.append(f"extra_rules[{i}].args.n {n!r} is not a whole number >= 1")
            else:
                check_number(e, f"extra_rules[{i}].args.n", n, span, text)
        if kind == "recommend_if":
            check_condition(e, f"extra_rules[{i}].args", args, text, need_effect=False)
            if not args.get("target_ad_id"):
                e.append(f"extra_rules[{i}]: recommend_if rule without args.target_ad_id")
            for a in ("target_ad_id", "subject_ad_id"):
                check_id(e, f"extra_rules[{i}].args.{a}", args.get(a), span, text)
    for x in r.get("ids_mentioned") or []:
        if x not in ids_in(text):
            e.append(f"ids_mentioned {x!r} is not in the question")
    return e


_STATUS_WORDS = {"partial_window": "partial"}
# a sign word reads as a comparison with 0 ("positive net value" -> > 0)
_ZERO_WORDS = ("positive", "negative")


def check_condition(errors: list[str], where: str, args: dict, text: str,
                    need_effect: bool = True) -> None:
    """leave_open_if / recommend_if: field / op (/ effect for leave_open_if) from
    the vocabularies; the value parses from args.span, verbatim in the question."""
    f, op, eff, span = args.get("field"), args.get("op"), args.get("effect"), args.get("span")
    if f not in FACT_FIELDS:
        errors.append(f"{where}.field {f!r} is not one of {list(FACT_FIELDS)}")
    if op not in CONDITION_OPS:
        errors.append(f"{where}.op {op!r} is not one of {list(CONDITION_OPS)}")
    if need_effect and eff not in LEAVE_OPEN_EFFECTS:
        errors.append(f"{where}.effect {eff!r} is not one of {list(LEAVE_OPEN_EFFECTS)}")
    check_span(errors, f"{where}.span", span, text)
    if not span:
        return
    value = args.get("value")
    if value in (None, ""):
        errors.append(f"{where}.value is missing")
        return
    if f in STATUS_FIELDS:
        v = str(value).strip().lower()
        if v not in STATUSES:
            errors.append(f"{where}.value {value!r} is not a status {list(STATUSES)}")
        elif _STATUS_WORDS.get(v, v) not in norm(span).lower():
            errors.append(f"{where}.value {value!r} does not appear in its span {span!r}")
        if op not in ("==", "!="):
            errors.append(f"{where}.op {op!r}: a status field takes == or !=")
    elif f in FACT_FIELDS:
        try:
            x = float(str(value).replace(",", "").replace("$", ""))
        except ValueError:
            errors.append(f"{where}.value {value!r} is not a number")
            return
        signed = abs(x) < 0.005 and any(w in norm(span).lower() for w in _ZERO_WORDS)
        if span and not signed and not any(abs(v - x) < 0.005 for v in numbers_in(span)):
            errors.append(f"{where}.value={value} does not appear in its span {span!r}")


def check_test_price(errors: list[str], where: str, args: dict, rule_span: str,
                     text: str) -> None:
    """test_price: per_arm_usd required; arms and fees_usd optional; each number
    parses from its own span (args.<name>_span) or else the rule span."""
    if args.get("per_arm_usd") is None:
        errors.append(f"{where}: test_price rule without per_arm_usd")
    for a in TEST_PRICE_ARGS:
        own = args.get(f"{a}_span")
        if own:
            check_span(errors, f"{where}.{a}_span", own, text)
        check_number(errors, f"{where}.{a}", args.get(a), own or rule_span, text)
    if args.get("arms") is not None and (not isinstance(args["arms"], int) or args["arms"] < 1):
        errors.append(f"{where}.arms {args['arms']!r} is not a whole number >= 1")


def _span_map(r: dict) -> dict[str, str]:
    return {s.get("field", ""): s.get("span", "") for s in (r.get("spans") or [])
            if isinstance(s, dict)}


def validate_limit(r: Any, text: str) -> list[str]:
    e: list[str] = []
    if not _require_keys(e, r, ["status_tags", "creative_requirement", "test_terms",
                                *LIMIT_NUMBER_FIELDS, "no_capacity", "spans"]):
        return e
    spans = _span_map(r)
    for t in r.get("status_tags") or []:
        if t not in LIMIT_STATUS_TAGS:
            e.append(f"status tag {t!r} not in the vocabulary")
    for f in LIMIT_NUMBER_FIELDS:
        check_number(e, f, r.get(f), spans.get(f), text)
    tt = r.get("test_terms")
    if tt:
        for f in TEST_TERM_FIELDS:
            check_number(e, f"test_terms.{f}", tt.get(f),
                         spans.get(f"test_terms.{f}") or spans.get(f), text)
    cr = r.get("creative_requirement")
    if cr:
        check_span(e, "creative_requirement.text_span", cr.get("text_span"), text)
        for j, el in enumerate(cr.get("elements") or []):
            check_span(e, f"creative_requirement.elements[{j}]", el, text)
        if cr.get("media_kind") not in (None, *MEDIA_KINDS):
            e.append(f"creative_requirement.media_kind {cr.get('media_kind')!r}")
        check_number(e, "creative_requirement.max_video_seconds", cr.get("max_video_seconds"),
                     spans.get("creative_requirement.max_video_seconds")
                     or spans.get("max_video_seconds"), text)
    if not isinstance(r.get("no_capacity"), bool):
        e.append("no_capacity must be true or false")
    return e


def validate_definition(r: Any, text: str) -> list[str]:
    e: list[str] = []
    if not _require_keys(e, r, ["effect", "reason_span"]):
        return e
    if r["effect"] not in EFFECTS:
        e.append(f"effect {r['effect']!r} not in the vocabulary")
    check_span(e, "reason_span", r.get("reason_span"), text, required=r["effect"] != "usable")
    return e


def validate_audit(r: Any, text: str) -> list[str]:
    e: list[str] = []
    if not _require_keys(e, r, ["flags", "clean", "changed_element", "evidence_spans"]):
        return e
    flags = r.get("flags") or []
    for f in flags:
        if f not in AUDIT_FLAGS:
            e.append(f"flag {f!r} not in the vocabulary")
    if not e and bool(r.get("clean")) != is_clean(frozenset(flags)):
        e.append(f"clean={r.get('clean')} contradicts flags {sorted(flags)} "
                 "(clean only with clean_assignment and no other flag)")
    have = {s.get("flag") for s in r.get("evidence_spans") or [] if isinstance(s, dict)}
    for f in flags:
        if f not in have:
            e.append(f"flag {f!r} has no evidence span")
    for j, s in enumerate(r.get("evidence_spans") or []):
        check_span(e, f"evidence_spans[{j}]", (s or {}).get("span"), text)
    check_span(e, "changed_element", r.get("changed_element"), text, required=False)
    return e


VALIDATORS = {"question": validate_question, "limit": validate_limit,
              "definition": validate_definition, "audit": validate_audit}


def validate(kind: str, reading: Any, text: str) -> list[str]:
    return VALIDATORS[kind](reading, text)
