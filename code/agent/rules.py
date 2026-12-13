"""Question taxonomy (architecture §2.5): a two-pass regex classifier.

Pass 1 matches the fixed template wording of a scored question: either its
opening phrase or a template sentence that only that question family uses
(e.g. "Book at most one complete block"). Pass 2 matches keywords in the
free-form questions that no pass-1 template covers.

Every pattern of both passes is evaluated for every question
(:func:`match_all`). A question that matches more than one type, in the same
pass or across passes, must be resolved by an explicit entry in
:data:`PRECEDENCE` (keyed by the full set of matched types), or
:func:`classify` raises. The losing types stay on the result as facets
(``Classification.facets``) so handlers can still use them.

Extra-rule extraction (minimum outcomes, block quotes, test prices, ...) is
a later phase; this module only assigns the type.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# (type, pattern). Patterns are searched (not matched) unless anchored with ^.
PASS1: list[tuple[str, str]] = [
    ("benchmark_validity", r"^A past campaign report looks stronger\b"),
    ("benchmark_validity", r"^Can we use .{2,40}? to set\b"),
    ("next_spend_breakdown", r"^Where would the next spend be backed\b"),
    ("commit_today", r"^Can we commit the last \$\d+"),
    ("creative_earns", r"^Which creative earns the next \$\d+"),
    ("proxy_metric_credit", r"^The latest performance deck credits one creative\b"),
    ("usable_spend_timing", r"^Which additional spend can we actually use\b"),
    ("single_edit_credit", r"^The account team credits a single\b"),
    ("ab_readout", r"^Review the A/B report\b"),
    ("revise_creative", r"^The client asks whether to revise\b"),
    ("placement_review", r"^Which existing ad can we fund\b"),
    ("max_outcomes_count", r"^The client has \$\d+ left\. How many\b"),
    ("net_value_lead", r"^We can run one more \$\d+ block\b"),
    ("net_value_lead", r"The reservations are full-budget alternatives\. Use at most one\b"),
    ("split_markets", r"^How should we split \$\d+ across\b"),
    ("test_pricing", r"A useful comparison requires at least \$\d+ of media per arm\b"),
    ("block_quote", r"Book at most one complete block at its signed amount\b"),
    ("block_quote", r"The signed media plan offers \w+ fixed booking options\b"),
    ("funnel_disagreement", r"^The client asks why\b"),
]

PASS2: list[tuple[str, str]] = [
    # Audit floor must pass before ranking (R33).
    ("audit_gate", r"The audited rate must be at least \d+%"),
    # Language arms: copy language and audience language setting.
    ("language_ab", r"\b(Telugu|Spanish) (version|arms?|delivery)\b|English and Spanish arms"),
    # Test priced from a signed quote / production note / slot timeline.
    ("test_pricing", r"\b(signed (New York )?placement quote|signed quote|signed production note|"
                     r"signed timeline|signed test inventory|approved slot quotes)\b"),
    # Free-form experiment readouts.
    ("ab_readout_freeform", r"\b(assignment audit|assigned-arm readout|reconstruct the [\w-]+ experiment|"
                            r"two delivery blocks behind|eligibility audit to specify any rerun|"
                            r"completed comparison and the latest returns review|"
                            r"signed seven-day reconciliation)\b"),
    # Creative vs a signed note, handoff, clearance, sign-off or placement note.
    ("creative_compliance", r"\b((?<!audit )handoff|clearance|sign-?off|signed render|signed placement note|"
                            r"placement note|inventory note|availability note|placement approval|"
                            r"inventory requirement|production rule|signed creative|"
                            r"destination conditions|signed conditions|inventory-approved|"
                            r"Ford Pro UK’s creative|actual (image|clips?|footage|art)|"
                            r"Decide what can go live today)\b"),
]

# Explicit precedence for multi-matches: frozenset(all matched types) ->
# (winner, why). Add an entry only after reading the overlapping questions;
# the taxonomy test fails on any multi-match not listed here.
PRECEDENCE: dict[frozenset[str], tuple[str, str]] = {
    frozenset({"placement_review", "creative_compliance"}): (
        "placement_review",
        "pass-1 template 'Which existing ad can we fund'; its handler runs the creative check "
        "(20 cases, all placement_review)"),
    frozenset({"ab_readout_freeform", "creative_compliance"}): (
        "creative_compliance",
        "funding is gated by the signed artwork clearance; the assignment-audit readout is "
        "explanatory (case_52, case_457)"),
    frozenset({"creative_compliance", "test_pricing"}): (
        "test_pricing",
        "asks whether a test result arrives by a review date; footage is supporting evidence "
        "(case_426)"),
}

_P1 = [(t, re.compile(p)) for t, p in PASS1]
_P2 = [(t, re.compile(p, re.I)) for t, p in PASS2]

TYPES: tuple[str, ...] = tuple(dict.fromkeys(t for t, _ in PASS1 + PASS2))


class TaxonomyError(ValueError):
    pass


@dataclass(frozen=True)
class Classification:
    type: str | None
    pass_no: int | None           # 1, 2 or None if unclassified
    pass1: tuple[str, ...]        # all pass-1 types matched
    pass2: tuple[str, ...]        # all pass-2 types matched
    resolved_by: str | None = None  # 'single' or 'precedence: <why>'
    evidence: tuple[str, ...] = field(default=())  # matched snippets

    @property
    def facets(self) -> tuple[str, ...]:
        """Matched types other than the winner (e.g. an A/B readout inside a
        creative-compliance question)."""
        return tuple(t for t in dict.fromkeys(self.pass1 + self.pass2) if t != self.type)


def _matches(question: str, patterns) -> tuple[tuple[str, ...], tuple[str, ...]]:
    types, ev = [], []
    for t, rx in patterns:
        m = rx.search(question)
        if m:
            if t not in types:
                types.append(t)
            ev.append(f"{t}: {m.group(0)!r}")
    return tuple(types), tuple(ev)


def match_all(question: str) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """(pass-1 types, pass-2 types, evidence) for every pattern that matches."""
    q = " ".join(question.split())
    p1, e1 = _matches(q, _P1)
    p2, e2 = _matches(q, _P2)
    return p1, p2, e1 + e2


def _resolve(types: tuple[str, ...]) -> tuple[str, str]:
    if len(types) == 1:
        return types[0], "single"
    key = frozenset(types)
    if key in PRECEDENCE:
        winner, why = PRECEDENCE[key]
        return winner, f"precedence: {why}"
    raise TaxonomyError(f"multi-match without precedence entry: {sorted(types)}")


_DELIVERY_ID = re.compile(r"\bdelivery_\d+\b")


def extract_reference_delivery_ids(question: str) -> list[str]:
    """Delivery IDs named in the question text, in order, deduplicated.

    In the scored set only benchmark_validity questions name one (57/57, one
    ID each: "Use delivery_1963 as the reference extract"). Usable for any
    type, so the core never needs the question type to find them.
    """
    return list(dict.fromkeys(_DELIVERY_ID.findall(question)))


# Handler dispatch key. Only type-specific calculators, answer templates and
# the creative check look at this; metrics, limits, allocation and builders
# never branch on question type. Unclassified questions (36 of the 37 sample
# questions) use DEFAULT_HANDLER: plain allocation, no type calculators.
DEFAULT_HANDLER = "default"
HANDLER_KEYS: tuple[str, ...] = TYPES + (DEFAULT_HANDLER,)


def handler_key(c: "Classification") -> str:
    return c.type or DEFAULT_HANDLER


def classify(question: str, strict: bool = True) -> Classification:
    """Assign one question type. With ``strict``, an unresolved multi-match
    raises :class:`TaxonomyError`; otherwise it returns type None."""
    p1, p2, ev = match_all(question)
    every = tuple(dict.fromkeys(p1 + p2))
    if not every:
        return Classification(None, None, p1, p2, None, ev)
    try:
        t, how = _resolve(every)
    except TaxonomyError:
        if strict:
            raise
        return Classification(None, None, p1, p2, None, ev)
    return Classification(t, 1 if t in p1 else 2, p1, p2, how, ev)
