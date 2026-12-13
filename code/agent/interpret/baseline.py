"""Regex baseline adapters: the phase 1–3 readers behind the interpretation
layer's schemas (§2.6.1). Used as the fallback (no key, no quota, a reading
that failed validation twice) and as the comparison baseline.

Only the readers that already exist are wrapped (``rules.classify``,
``extract.*``, ``limits.parse_reason``, the gate phrase map, ``audit``). No new
phrase lists are added here: a rule the regex cannot read stays absent, and
the comparison report lists it as ``llm_only``.
"""
from __future__ import annotations

from typing import Any

from ..audit import _RULES as _AUDIT_RULES
from ..audit import is_clean, text_flags
from ..extract import (extract_creative_requirements, extract_per_ad_values,
                       extract_reference_delivery_ids)
from ..limits import parse_reason
from ..measurement import classify_definition
from ..rules import classify
from .schemas import LIMIT_NUMBER_FIELDS, TEST_TERM_FIELDS, norm


def read_question(text: str) -> dict[str, Any]:
    c = classify(text, strict=False)
    q = norm(text)
    rules: list[dict[str, Any]] = []
    for d in extract_reference_delivery_ids(q):
        rules.append({"kind": "reference_delivery", "span": d, "args": {"delivery_id": d}})
    for ad, v in extract_per_ad_values(q).items():
        rules.append({"kind": "per_ad_value", "span": "", "args": {"ad_id": ad, "value_usd": v}})
    for s in extract_creative_requirements(q):
        rules.append({"kind": "creative_requirement", "span": s, "args": {"element": s}})
    return {"type": c.type or "none", "facets": list(c.facets), "sub_questions": [],
            "extra_rules": rules, "ids_mentioned": []}


def read_limit(text: str) -> dict[str, Any]:
    p = parse_reason(text)
    cr = p.get("creative_requirement")
    tt = p.get("test_terms")
    return {
        "status_tags": list(p.get("status") or []),
        "creative_requirement": None if not cr else {
            "text_span": cr["text"],
            "elements": list(cr.get("quoted_terms", [])) + list(cr.get("cta_terms", [])),
            "media_kind": cr.get("media_kind"),
            "max_video_seconds": cr.get("max_video_seconds")},
        "test_terms": None if not tt else {f: tt.get(f) for f in TEST_TERM_FIELDS},
        **{f: p.get(f) for f in LIMIT_NUMBER_FIELDS},
        "no_capacity": bool(p.get("no_capacity")),
        "spans": [],
        "notes": list(p.get("notes") or []),
    }


def read_definition(text: str) -> dict[str, Any]:
    rule = classify_definition(text)
    m = rule.rx.search(norm(text)) if text else None
    return {"effect": rule.effect, "reason_span": m.group(0) if (m and rule.key not in
                                                                 ("plain_definition",)) else None,
            "phrase_rule": rule.key}


def read_audit(text: str) -> dict[str, Any]:
    flags = text_flags(text)
    t = norm(text)
    spans = []
    for f, rx in _AUDIT_RULES:
        if f in flags and (m := rx.search(t)):
            spans.append({"flag": f, "span": m.group(0)})
    return {"flags": sorted(flags), "clean": is_clean(flags), "changed_element": None,
            "evidence_spans": spans}


READERS = {"question": read_question, "limit": read_limit, "definition": read_definition,
           "audit": read_audit}


def read(kind: str, text: str) -> dict[str, Any]:
    return READERS[kind](text)
