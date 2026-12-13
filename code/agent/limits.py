"""Ad-limit selection, dollar caps and reason-text parsing.

Runs BEFORE qualification: the selected row supplies the cap, the $0 /
capacity-0 "do not fund" block, the creative requirement the creative check
tests, and any test terms (architecture R31, R33, R34).

Selection rule for one (scope, ad):
    keep rows with reported_on <= as_of and effective_on <= decision_deadline;
    the latest reported_on wins (no two applicable rows share a reported_on,
    checked in tests). No applicable row -> no ad-specific cap.

Cap rule: the cap is always ``max_spend_usd`` (all 792 rows carry it).
Verified: where a selected row's reason also states a cap ("cleared up to
$X", "supports only $X", "can support $X" -> ``cap_in_text_usd``), it equals
``max_spend_usd`` for every selection over all 537 requests (4 rows, 0
mismatches; test_limits.CapTextTest), so the column alone is used.
``remaining_capacity == 0`` or ``max_spend_usd == 0`` means do not fund.
"""
from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any, Sequence

from . import readings
from .loader import Dataset, Request
from .retrieval import Result, get_ad_limit_rows, get_case_scopes

log = logging.getLogger(__name__)

Row = dict[str, Any]

# ----------------------------------------------------------------- reason text
_WORD_NUM = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
             "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}
_N = r"(\d+|zero|one|two|three|four|five|six|seven|eight|nine|ten)"
_MONEY = r"\$(\d+(?:\.\d+)?)"

_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z“\"$])")

# Sentences that only describe the row's status / provenance.
_STATUS_PATTERNS: list[tuple[str, re.Pattern]] = [(k, re.compile(p, re.I)) for k, p in [
    ("signed_handoff", r"^Signed trafficking handoff\b"),
    ("signed_clearance", r"^(Signed placement clearance|Current signed spend clearance|Signed [A-Z][a-z]+ rollout clearance)\b"),
    ("approval", r"^(Placement approval for this variant|Current approved ceiling)\b"),
    ("backup", r"^Approved local backup capacity"),
    ("ops_update", r"^Updated operations approval\b"),
    ("next_release", r"^Next release for\b"),
    ("next_window", r"^(Next allocation window|The next (week|review|placement|flight|pickup window)\b|Next booking proposal|Different slot requirements after this report)"),
    ("provisional", r"^(Earlier provisional|Provisional (clearance|allocation|accelerated quote)|Preliminary|The (preliminary|first|initial|unsigned|provisional) |The mock-up|The working draft|The earlier pickup brief)"),
    ("revised", r"^Revised placement clearance"),
    ("superseded_note", r"superseded by the signed|The signed quote supersedes it"),
    ("cross_check", r"^Cross-check this unit against"),
    ("not_current", r"Not approved for the current booking|too late to use as an approved quote"),
]]

# Every status tag parse_reason can emit (vocabulary for the interpretation
# layer's LimitReading schema).
LIMIT_STATUS_TAGS: tuple[str, ...] = tuple(k for k, _ in _STATUS_PATTERNS) + (
    "signed_block", "finance_terms", "ops_cap")

# Boilerplate that carries no requirement of its own.
_BOILERPLATE = re.compile(
    r"^(The approved package uses the delivered ad|Apply the limit to the footage|"
    r"Check the media as served|A preview master is available|"
    r"Availability is local and cannot be transferred|"
    r"Compute the result date by adding|The start date is day zero|"
    r"This is the full block price|Capacity is already included in the quote|"
    r"No partial placement|Use these terms for)", re.I)

_TEST_HINT = re.compile(
    r"per arm|for each arm|each arm|setup|days? after delivery|test slot is|^Start |"
    r"slots are mutually exclusive|Standard costs|Accelerated costs|"
    r"clearance for the new overlay begins|unique recipients per arm", re.I)

_CREATIVE_HINT = re.compile(
    r"\b(show|shows|showing|visible|visibly|legible|readable|image|still|photo|render|"
    r"artwork|art\b|copy|caption|CTA|button|cut|footage|video|clip|opening|frame|"
    r"cover|card|tile|gallery|crop|thumbnail|title card|hero|headline|sequence|shot|"
    r"on screen|played|playback|slot|placement|language|Telugu|English|Spanish|"
    r"Book Now|Install Now|Learn More|Request a demo|sound|logo|label|edition|wording)\b",
    re.I)

# Requirement sentences that name no creative element ("The white SKU cannot
# be used in this booking.", "The creative names the other market's parlour.").
_REQUIREMENT_VERB = re.compile(
    r"\b(use|keep|cannot|excluded|outside|names|paused|only|may|fine|cleared|"
    r"remains?|must|requires?|needs?)\b", re.I)
_RESULT_RULE = re.compile(
    r"Compute the result date by adding full delivery days and then full review days", re.I)

_CTA_NAMES = re.compile(
    r"\b(Book Now|Install Now|Learn More|Request a demo|Shop Now|Order Now|"
    r"Download|Sign Up|Get Offer|Apply Now)\b", re.I)
_QUOTED = re.compile(r"[“\"]([^”\"]{2,80})[”\"]")
_LANG = re.compile(r"\b(Telugu|English|Spanish|Hindi|Marathi|Korean|French|German|Japanese)\b")
_MAX_SECONDS = re.compile(r"maximum\s+(\d+)-second", re.I)


def _int(word: str) -> int:
    return int(word) if word.isdigit() else _WORD_NUM[word.lower()]


def _money(text: str) -> float | int:
    v = float(text)
    return int(v) if v.is_integer() else v


def split_sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENT_SPLIT.split(text.strip()) if s.strip()]


def _parse_slot(segment: str) -> dict[str, Any]:
    """Per-slot terms from one 'Standard costs $28 total, needs 24 ...' sentence."""
    out: dict[str, Any] = {}
    if m := re.search(_MONEY + r" total", segment):
        out["total_usd"] = _money(m.group(1))
    if m := re.search(r"needs " + _N + r"(?: assigned users)? per arm", segment):
        out["required_per_arm"] = _int(m.group(1))
    if m := re.search(_N + r"(?: approved unique users)? (?:available )?per arm in total", segment):
        out["available_per_arm"] = _int(m.group(1))
    if m := re.search(r"deliver(?:s)? " + _N + r" per arm per day", segment):
        out["daily_per_arm"] = _int(m.group(1))
    return out


def parse_test_terms(sentences: Sequence[str]) -> dict[str, Any] | None:
    """Test prices, sample sizes and timing found in limit reason sentences (R34)."""
    text = " ".join(sentences)
    t: dict[str, Any] = {}
    if m := re.search(_MONEY + r" (?:for each arm|per arm)", text):
        t["per_arm_usd"] = _money(m.group(1))
    if m := re.search(r"setup is " + _MONEY + r" once|" + _MONEY + r" once", text):
        t["setup_usd"] = _money(m.group(1) or m.group(2))
    elif re.search(r"no setup charge", text, re.I):
        t["setup_usd"] = 0
    if m := re.search(r"must book " + _N + r" distinct|takes " + _N + r" unique eligible people per arm", text):
        t["required_per_arm"] = _int(m.group(1) or m.group(2))
    if m := re.search(_N + r" available per arm", text):
        t["available_per_arm"] = _int(m.group(1))
    if m := re.search(_N + r" assigned per arm per day|assign " + _N + r" per arm each day", text):
        t["daily_per_arm"] = _int(m.group(1) or m.group(2))
    if m := re.search(r"[Aa]llow " + _N + r" (?:more )?days? after delivery", text):
        t["review_days"] = _int(m.group(1))
    if m := re.search(r"test slot is ([A-Z][a-z]+ \d{1,2})|^Start ([A-Z][a-z]+ \d{1,2})|Start ([A-Z][a-z]+ \d{1,2})", text):
        t["start_date_text"] = next(g for g in m.groups() if g)
    if m := re.search(r"clearance for the new overlay begins (\d{4}-\d{2}-\d{2})", text):
        t["clearance_begins"] = m.group(1)
    slots = {}
    for s in sentences:
        if m := re.match(r"(Standard|Accelerated) costs", s):
            slots[m.group(1).lower()] = _parse_slot(s)
        elif m := re.match(r"Provisional (accelerated|standard) quote: " + _MONEY + r" and " + _N + r" available per arm", s):
            slots[m.group(1).lower()] = {"total_usd": _money(m.group(2)),
                                         "available_per_arm": _int(m.group(3)),
                                         "provisional": True}
    if slots:
        t["slots"] = slots
        if re.search(r"mutually exclusive", text, re.I):
            t["mutually_exclusive"] = True
        t.pop("available_per_arm", None)  # belongs to the slots
    if m := re.search(r"adds " + _N + r" unique recipients per arm", text):
        t["future_roster_add_per_arm"] = _int(m.group(1))
    return t or None


def parse_creative_requirement(sentences: Sequence[str]) -> dict[str, Any] | None:
    if not sentences:
        return None
    text = " ".join(sentences)
    req: dict[str, Any] = {"text": text, "sentences": list(sentences)}
    excl = [s for s in sentences if re.search(
        r"\b(excluded|cannot|can not|not approved|outside (its|the|this)|not in this|"
        r"does not (satisfy|count|establish)|do not|insufficient|is not|no attached|"
        r"withdrawn|instead of)\b", s, re.I)]
    if excl:
        req["exclusions"] = excl
    if ctas := _CTA_NAMES.findall(text):
        req["cta_terms"] = list(dict.fromkeys(c.title() if c.lower() != "request a demo" else "Request a demo" for c in ctas))
    if quoted := _QUOTED.findall(text):
        req["quoted_terms"] = list(dict.fromkeys(quoted))
    if langs := _LANG.findall(text):
        req["languages"] = list(dict.fromkeys(langs))
    if m := _MAX_SECONDS.search(text):
        req["max_video_seconds"] = int(m.group(1))
    if re.search(r"caption-only|no attached image or video|text placement", text, re.I):
        req["media_kind"] = "text_only"
    elif re.search(r"\b(still|image|photo|render|artwork|card|tile|thumbnail|cover)\b", text, re.I):
        req["media_kind"] = "image"
    elif re.search(r"\b(video|footage|clip|cut|played|playback|opening second|motion)\b", text, re.I):
        req["media_kind"] = "video"
    return req


def parse_reason(text: str) -> dict[str, Any]:
    """Split a limit reason into status tags, a creative requirement, test terms
    and other structured terms. Unknown sentences are kept in ``notes``.

    Keys: status (list[str]), creative_requirement (dict|None),
    test_terms (dict|None), block_quote_usd, contribution_usd, cap_in_text_usd,
    no_capacity (bool), notes (list[str]).
    """
    sentences = split_sentences(text)
    status: list[str] = []
    creative: list[str] = []
    test: list[str] = []
    notes: list[str] = []
    out: dict[str, Any] = {"status": status, "creative_requirement": None,
                           "test_terms": None, "notes": notes}

    for s in sentences:
        tags = [k for k, p in _STATUS_PATTERNS if p.search(s)]
        # Status-only sentences are short provenance lines; a sentence that
        # also states a requirement (e.g. "Provisional ... must show X") keeps
        # going so the requirement is not lost.
        if m := re.search(r"indivisible booking for the next flight: " + _MONEY + r" total", s):
            out["block_quote_usd"] = _money(m.group(1))
            status.append("signed_block")
            continue
        if m := re.search(r"finance terms for this full " + _MONEY + r" booking", s):
            out["block_quote_usd"] = _money(m.group(1))
            status.append("finance_terms")
            continue
        if m := re.search(r"[Cc]ontribution (?:is )?" + _MONEY, s):
            out["contribution_usd"] = _money(m.group(1))
            if m2 := re.search(r"full " + _MONEY + r" booking", s):
                out["block_quote_usd"] = _money(m2.group(1))
            status.extend(tags or ["finance_terms"])
            continue
        if m := re.search(r"(?:cleared up to|supports only|can support) " + _MONEY, s):
            out["cap_in_text_usd"] = _money(m.group(1))
            status.extend(tags or ["ops_cap"])
            continue
        if re.search(r"no remaining eligible appointments", s, re.I):
            out["no_capacity"] = True
            continue
        if _BOILERPLATE.search(s):
            continue
        # Order: test terms, then provenance/status lines (kept as notes when
        # they describe an older or later spec), then creative requirements.
        if _TEST_HINT.search(s):
            status.extend(tags)
            test.append(s)
        elif tags:
            status.extend(tags)
            if _CREATIVE_HINT.search(s) and not re.match(
                    r"(Signed|Current|Placement approval|Approved|Updated|Revised|Cross-check)", s):
                notes.append(s)
        elif _CREATIVE_HINT.search(s) or _REQUIREMENT_VERB.search(s):
            creative.append(s)
        else:
            notes.append(s)

    out["status"] = list(dict.fromkeys(status))
    out["test_terms"] = parse_test_terms(test)
    if out["test_terms"] and _RESULT_RULE.search(text):
        out["test_terms"]["result_date_rule"] = (
            "start + full delivery days + full review days (start = day 0)")
    # A test sentence that parsed to nothing is more likely a requirement note.
    if test and out["test_terms"] is None:
        creative.extend(test)
    out["creative_requirement"] = parse_creative_requirement(creative)
    return out


# ------------------------------------------------------------------ selection
@dataclass
class LimitSelection:
    scope_id: str
    ad_id: str
    selected: Row | None
    excluded: list[dict[str, Any]] = field(default_factory=list)  # {limit_id, why}

    @property
    def limit_id(self) -> str | None:
        return self.selected["limit_id"] if self.selected else None

    @property
    def cap_usd(self) -> float | int | None:
        """Dollar cap from max_spend_usd; None = no ad-specific cap."""
        if not self.selected or self.selected["max_spend_usd"] is None:
            return None
        return _money(str(self.selected["max_spend_usd"]))

    @property
    def remaining_capacity(self) -> int | None:
        return self.selected["remaining_capacity"] if self.selected else None

    @cached_property
    def parsed(self) -> dict[str, Any]:
        """parse_reason of the selected row, computed once. Read it only after
        ``selected`` is final (select_limit sets it before returning)."""
        return parse_reason(self.selected["reason"]) if self.selected else {}

    @cached_property
    def reading(self) -> dict[str, Any]:
        """The reading the core uses for this row's numbers and gate
        (``readings.current()``: regex, or the accepted LLM reading). Its
        ``creative_requirement`` is always the regex one (see ``parsed``)."""
        return (readings.current().limit(self.selected["reason"], self.parsed)
                if self.selected else {})

    @property
    def fundable(self) -> bool:
        """False when the selected row blocks funding ($0 cap, capacity 0, no capacity text)."""
        if not self.selected:
            return True
        if self.cap_usd == 0 or self.remaining_capacity == 0:
            return False
        return not self.reading.get("no_capacity", False)

    @property
    def block_reason(self) -> str | None:
        if self.fundable:
            return None
        if self.remaining_capacity == 0:
            return f"{self.limit_id}: remaining_capacity 0"
        if self.cap_usd == 0:
            return f"{self.limit_id}: max_spend_usd 0"
        return f"{self.limit_id}: reason states no remaining capacity"

    @property
    def creative_requirement(self) -> dict[str, Any] | None:
        """Always the regex-extracted requirement: it is the VLM input and its
        cache key, so an LLM limit reading never changes it."""
        return self.parsed.get("creative_requirement")

    @property
    def test_terms(self) -> dict[str, Any] | None:
        return self.reading.get("test_terms")

    @property
    def block_quote_usd(self) -> float | int | None:
        """Whole-block price stated by the selected row (signed block / finance terms)."""
        return self.reading.get("block_quote_usd")

    def summary(self) -> dict[str, Any]:
        return {
            "scope_id": self.scope_id, "ad_id": self.ad_id, "limit_id": self.limit_id,
            "cap_usd": self.cap_usd, "remaining_capacity": self.remaining_capacity,
            "fundable": self.fundable, "block_reason": self.block_reason,
            "creative_requirement": (self.creative_requirement or {}).get("text"),
            "test_terms": self.test_terms, "excluded": self.excluded,
        }


def select_limit(rows: Sequence[Row], scope_id: str, ad_id: str, as_of: str,
                 decision_deadline: str) -> LimitSelection:
    """Apply the selection rule to the rows of one (scope, ad)."""
    sel = LimitSelection(scope_id, ad_id, None)
    candidates = []
    for r in rows:
        if r["scope_id"] != scope_id or r["ad_id"] != ad_id:
            continue
        if r["reported_on"] > as_of:
            sel.excluded.append({"limit_id": r["limit_id"], "why": "reported_after_as_of"})
        elif r["effective_on"] > decision_deadline:
            sel.excluded.append({"limit_id": r["limit_id"], "why": "effective_after_deadline"})
        else:
            candidates.append(r)
    if not candidates:
        return sel
    candidates.sort(key=lambda r: r["reported_on"])
    if len(candidates) > 1 and candidates[-1]["reported_on"] == candidates[-2]["reported_on"]:
        raise ValueError(f"ambiguous limit rows for {scope_id}/{ad_id}: "
                         f"{candidates[-2]['limit_id']}, {candidates[-1]['limit_id']}")
    sel.selected = candidates[-1]
    sel.excluded.extend({"limit_id": r["limit_id"], "why": "superseded"} for r in candidates[:-1])
    return sel


def select_case_limits(ds: Dataset, req: Request,
                       scope_ids: Sequence[str] | None = None) -> tuple[dict[tuple[str, str], LimitSelection], Result]:
    """Selections for every (scope, ad) with a limit row in the case's scopes.

    Rows reported after as_of are still passed to ``select_limit`` so each
    selection's ``excluded`` list is complete for the trace.
    """
    if scope_ids is None:
        scope_ids = get_case_scopes(ds, req.case_id).source_ids
    all_rows = get_ad_limit_rows(ds, scope_ids, "9999-12-31")
    pairs = list(dict.fromkeys((r["scope_id"], r["ad_id"]) for r in all_rows.rows))
    out = {p: select_limit(all_rows.rows, p[0], p[1], req.as_of, req.decision_deadline)
           for p in pairs}
    visible = get_ad_limit_rows(ds, scope_ids, req.as_of)
    return out, visible


def check_capacity_vs_cap(sel: LimitSelection, cost_per_outcome: float | None) -> str | None:
    """R31 guard: capacity x CPO should be >= the dollar cap. Returns a warning or None."""
    cap, cap_units = sel.cap_usd, sel.remaining_capacity
    if cap is None or cap_units is None or not cost_per_outcome or cap_units == 0:
        return None
    if cap_units * cost_per_outcome < cap:
        msg = (f"{sel.limit_id}: capacity {cap_units} x CPO {cost_per_outcome:.2f} = "
               f"{cap_units * cost_per_outcome:.2f} < dollar cap {cap}")
        log.warning(msg)
        return msg
    return None


def whole_dollars(x: float) -> int:
    """Floor to whole dollars (allocations are whole numbers, R17)."""
    return int(math.floor(x + 1e-9))
