"""Creative requirements and the verdict interface (architecture §2.6.2, R26, R32).

A pair (scope, ad) has a creative requirement when

- its selected ``ad_limits`` row states one (``limits.parse_reason``), or
- the request names one for every candidate ad ("... requires the shipped
  creative to use X", read by ``extract.extract_creative_requirements``).

A :class:`CreativeVerdictProvider` answers, per (ad, requirement), whether the
shipped creative meets it: ``yes``, ``no`` or ``unclear``. Only ``yes`` lets a
pair with a requirement qualify. The provider for ``--llm off`` is
:class:`agent.creative_baseline.BaselineCreativeProvider` (catalog checks
only); the phase-5 VLM provider implements the same interface.

This module never sees the question type (it must not import ``rules``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, Sequence

from .extract import extract_creative_requirements
from .limits import LimitSelection

Row = dict[str, Any]

YES, NO, UNCLEAR = "yes", "no", "unclear"
VERDICTS: tuple[str, ...] = (YES, NO, UNCLEAR)


@dataclass(frozen=True)
class Requirement:
    source: str                  # "ad_limits" | "question"
    source_id: str               # limit_id, or the request's case_id
    text: str
    sentences: tuple[str, ...]
    # Slot length from the regex-extracted requirement ("maximum 4-second ...").
    # Not part of the requirement's text hash, so the VLM cache key is unchanged.
    max_video_seconds: int | None = None

    def as_json(self) -> dict[str, Any]:
        out = {"source": self.source, "source_id": self.source_id, "text": self.text}
        if self.max_video_seconds is not None:
            out["max_video_seconds"] = self.max_video_seconds
        return out


@dataclass
class CreativeVerdict:
    ad_id: str
    requirement: Requirement
    present: str                                              # yes | no | unclear
    checks: list[dict[str, Any]] = field(default_factory=list)   # {check, clause, result, detail}
    pending: list[dict[str, str]] = field(default_factory=list)  # {clause, kind: visual|text}
    provider: str = ""
    reason: str = ""

    def as_json(self) -> dict[str, Any]:
        return {"ad_id": self.ad_id, "requirement": self.requirement.as_json(),
                "present": self.present, "checks": self.checks, "pending": self.pending,
                "provider": self.provider, "reason": self.reason}


class CreativeVerdictProvider(Protocol):
    """Answers whether an ad's shipped creative meets one requirement."""

    name: str

    def verdict(self, ad: Row, requirement: Requirement) -> CreativeVerdict: ...


def pair_requirements(case_id: str, question: str, sel: LimitSelection | None
                      ) -> list[Requirement]:
    """Every creative requirement that applies to one eligible pair."""
    out: list[Requirement] = []
    cr = sel.creative_requirement if (sel is not None and sel.selected) else None
    if cr:
        out.append(Requirement("ad_limits", sel.limit_id, cr["text"], tuple(cr["sentences"]),
                               cr.get("max_video_seconds")))
    for sentence in extract_creative_requirements(question):
        out.append(Requirement("question", case_id, sentence, (sentence,)))
    return out


def combine(verdicts: Sequence[CreativeVerdict]) -> str | None:
    """Pair-level verdict: None without requirements; no > unclear > yes."""
    if not verdicts:
        return None
    states = {v.present for v in verdicts}
    if NO in states:
        return NO
    if UNCLEAR in states:
        return UNCLEAR
    return YES
