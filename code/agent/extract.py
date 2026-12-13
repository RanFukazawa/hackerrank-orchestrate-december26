"""Question-text extraction: facts read from the request wording itself.

Type-agnostic: nothing here imports ``rules`` or needs the question type, so
the core can call it for every request (the sample questions classify to
type None). Later phases add minimum-outcome rules, block quotes and test
prices here.
"""
from __future__ import annotations

import re

_DELIVERY_ID = re.compile(r"\bdelivery_\d+\b")


def extract_reference_delivery_ids(question: str) -> list[str]:
    """Delivery IDs named in the question text, in order, deduplicated.

    In the scored set only benchmark_validity questions name one (57/57, one
    ID each: "Use delivery_1963 as the reference extract"). Usable for any
    type, so the core never needs the question type to find them.
    """
    return list(dict.fromkeys(_DELIVERY_ID.findall(question)))


# "$22 per qualifying unit for ad_09 and $25 for ad_11" (net_value questions
# whose CSV value column is empty). "Signed reservation" questions carry no
# dollar figure in the text; their terms are the selected ad_limits row's
# contribution (metrics.value_terms). Case lists: docs/architecture.md.
_PER_UNIT = re.compile(
    r"\$(?P<v>\d+(?:\.\d+)?) per qualifying unit for (?P<ad>ad_\d+)"
    r"(?P<rest>(?:,? (?:and )?\$\d+(?:\.\d+)? for ad_\d+)*)")
_REST = re.compile(r"\$(?P<v>\d+(?:\.\d+)?) for (?P<ad>ad_\d+)")


def _number(s: str) -> float | int:
    v = float(s)
    return int(v) if v.is_integer() else v


def extract_per_ad_values(question: str) -> dict[str, float | int]:
    """Per-ad value per qualifying unit stated in the question, e.g.
    "... $22 per qualifying unit for ad_09 and $25 for ad_11" -> {"ad_09": 22,
    "ad_11": 25}. Empty when the format is absent."""
    out: dict[str, float | int] = {}
    for m in _PER_UNIT.finditer(question):
        out[m.group("ad")] = _number(m.group("v"))
        for r in _REST.finditer(m.group("rest")):
            out[r.group("ad")] = _number(r.group("v"))
    return out


# "Placement approval requires the shipped creative to use <X>." A request-level
# creative requirement that applies to every candidate ad of the request.
_SHIPPED_CREATIVE = re.compile(
    r"[^.?!]*\brequires the shipped creative to use [^.?!]+[.?!]?")


def extract_creative_requirements(question: str) -> list[str]:
    """Sentences of the question that set a creative requirement for the
    shipped ad, in order, whitespace-normalized."""
    q = " ".join(question.split())
    return list(dict.fromkeys(m.group(0).strip() for m in _SHIPPED_CREATIVE.finditer(q)))
