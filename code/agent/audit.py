"""A/B audit text -> flags (architecture R33). Text only: no allocation logic.

Reads ``ab_tests.assignment_method``, ``changed_element`` and ``held_fixed``
and returns a set of flags per arm row and per comparison. The audit_gate
handler (later phase) decides what the flags mean for funding.

Flags:

- ``clean_assignment``   eligibility fixed before randomization, mutually
                         exclusive / disjoint arms, deduplicated roster, or a
                         plain randomized split.
- ``contaminated``       audience expansion refilled an arm, a refill block ran
                         under the treatment label, exposed households got a
                         second assignment, or keys cannot be joined back.
- ``cross_listed``       a batch invited from an open list; counts reconcile
                         within each delivery only, no cross-list key signed.
- ``repeat_panel``       repeat shoppers / returning workspaces / already
                         exposed households in the assigned panel.
- ``eligibility_after_randomization``  the arm was filtered or paced after
                         assignment, or does not share the eligibility check.
- ``cta_difference_reported``  a handoff reports a CTA difference that the
                         planned change does not declare. A declared CTA test
                         ("The CTA changed from X to Y", 32 rows) is the
                         treatment, not a flag.
- ``audit_open``         a check on the assigned batches is still open at the
                         booking cutoff (ab-test_58: publisher check).
- ``key_mapping_mismatch``  a block was keyed through a different subject
                         mapping (ab-test_596: legacy CRM household mapping).
- ``session_keyed_measure``  the outcome dashboard keys rows to browser
                         sessions, not to assigned subjects (ab-test_58).
- ``post_hoc_adjustment``  counts were edited after the test for one block
                         only (ab-test_161: returns added to one treatment block).

The last four were added in phase 3: phase 2 left these sentences unflagged,
and two comparisons (ab-test_58, ab-test_161) were judged clean because of it.

Patterns are phrases (lower-cased search). Sentences that set no flag are
listed in ``docs/phase2_audit_text.md`` (e.g. a different PDF edition, two
caption languages, an open publisher check).
"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Any, Iterable

Row = dict[str, Any]

AUDIT_COLUMNS: tuple[str, ...] = ("assignment_method", "changed_element", "held_fixed")
AUDIT_FLAGS: tuple[str, ...] = ("clean_assignment", "contaminated", "cross_listed",
                                "repeat_panel", "eligibility_after_randomization",
                                "cta_difference_reported", "audit_open",
                                "key_mapping_mismatch", "session_keyed_measure",
                                "post_hoc_adjustment")

# (flag, phrase pattern). Several flags may fire on one row.
AUDIT_RULES: tuple[tuple[str, str], ...] = (
    ("clean_assignment", r"eligibility was established before randomization"),
    ("clean_assignment", r"mutually exclusive (?:arms|assignment roster)"),
    ("clean_assignment", r"one eligible assignment per subject across both arms"),
    ("clean_assignment", r"with disjoint subjects"),
    ("clean_assignment", r"assignment roster passed deduplication"),
    ("clean_assignment", r"drew its control group at random from|received a randomized share of"),
    ("clean_assignment", r"same eligible randomized audience"),
    ("contaminated", r"automatic audience expansion replenished"),
    ("contaminated", r"never used the [\w-]+ assignment roster"),
    ("contaminated", r"refill delivery under the treatment label"),
    ("contaminated", r"already exposed households received an additional"),
    ("contaminated", r"cannot clear household overlap"),
    ("contaminated", r"cannot be joined back to the original subject keys"),
    ("cross_listed", r"invited from the open [\w -]+ list"),
    ("cross_listed", r"no cross-list (?:receipt|key)"),
    ("cross_listed", r"reconcile within each delivery only"),
    ("repeat_panel", r"repeat shoppers from the assigned panel"),
    ("repeat_panel", r"roster of returning [\w ]+"),
    ("repeat_panel", r"already exposed households"),
    ("eligibility_after_randomization", r"\bafter assignment\b|\bafter randomization\b"),
    ("eligibility_after_randomization", r"only households that responded to"),
    ("eligibility_after_randomization", r"do not share the [\w-]+ eligibility check"),
    ("cta_difference_reported", r"also reports a cta difference"),
    ("audit_open", r"\bpublisher check\b[^.]*\bstill open\b"),
    ("key_mapping_mismatch", r"legacy crm household mapping"),
    ("session_keyed_measure", r"keys completion rows to browser sessions"),
    ("post_hoc_adjustment", r"returns team added \w+ returns"),
)
_RULES = [(f, re.compile(p, re.I)) for f, p in AUDIT_RULES]


def text_flags(text: str | None) -> frozenset[str]:
    t = " ".join((text or "").split())
    return frozenset(f for f, rx in _RULES if rx.search(t))


def row_flags(row: Row) -> frozenset[str]:
    """Flags from all three audit columns of one arm row, from the reading
    the core uses (``readings.current()``: regex, or the accepted LLM reading)."""
    from . import readings
    return readings.current().audit_flags(row)


def comparison_flags(rows: Iterable[Row]) -> dict[str, frozenset[str]]:
    """Union of row flags per ``comparison_id``."""
    acc: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        acc[r["comparison_id"]] |= row_flags(r)
    return {k: frozenset(v) for k, v in acc.items()}


def is_clean(flags: frozenset[str]) -> bool:
    """Clean only when assignment is affirmed and nothing contradicts it."""
    return "clean_assignment" in flags and not (flags - {"clean_assignment"})
