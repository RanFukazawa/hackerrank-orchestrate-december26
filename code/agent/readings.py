"""Which reading of a static text the core uses (``--interpret regex|llm``, §2.6.1).

The core reads three kinds of static text through this module:

=============  =========================================  ===============================
kind           core use                                   fields taken from the reading
=============  =========================================  ===============================
``limit``      ``LimitSelection.reading``                 ``no_capacity`` (limit gate),
                                                          ``contribution_usd`` (value
                                                          terms), ``block_quote_usd``,
                                                          ``cap_in_text_usd``,
                                                          ``test_terms`` numbers
``definition`` measurement gate (``gate_outcome_row``)    ``effect``
``audit``      ``audit.row_flags`` / ``comparison_flags``  ``flags``
=============  =========================================  ===============================

The creative requirement of a limit row is **never** taken from an LLM
reading: it stays the regex-extracted text, because it is the VLM's input and
the key of its cache (§2.6.2, item 4 of the v7 fixes).

:class:`RegexReadings` (the default, and ``--interpret regex``) calls the
phase 1-3 readers. :class:`TableReadings` (``--interpret llm``) uses the
validated LLM reading of a text when

- it **agrees** with the regex on the fields the core uses (no ``conflict``), or
- its conflict has been **reviewed**: its item ID is listed in
  ``code/docs/interpret_review.md`` with the decision ``prompt fixed`` or
  ``regex error`` (never a per-case decision).

Otherwise (no cached reading, a validation fallback, or an unreviewed
conflict) it keeps the regex reading. Every lookup is logged as ``{kind,
item_id, used, why}``, and the pipeline copies the log of each case into its
trace (``trace["readings"]``).

The active source is a context variable, so the core modules need no new
parameters: ``with readings.use(source): ...``.
"""
from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterator

Row = dict[str, Any]

REVIEW_FILE = Path(__file__).resolve().parents[1] / "docs" / "interpret_review.md"
REVIEW_DECISIONS: tuple[str, ...] = ("prompt fixed", "regex error")
# Limit-reading fields the core takes from the used reading (the rest of the
# regex parse, e.g. slots and dates of test terms, is kept as is).
LIMIT_FIELDS: tuple[str, ...] = ("contribution_usd", "block_quote_usd", "cap_in_text_usd")
TEST_TERM_FIELDS: tuple[str, ...] = ("per_arm_usd", "setup_usd", "required_per_arm",
                                     "available_per_arm", "daily_per_arm", "review_days")


# --------------------------------------------------------------------- review file
def parse_review(text: str) -> dict[str, dict[str, str]]:
    """``{item_id: {kind, decision, note}}`` from the review table.

    Rows: ``| item_id | kind | decision | note |``. A decision outside
    :data:`REVIEW_DECISIONS`, or a row that names a case ID, is an error: the
    review fixes a prompt or records a regex error, never one case."""
    out: dict[str, dict[str, str]] = {}
    for n, line in enumerate(text.splitlines(), 1):
        cells = [c.strip().strip("`") for c in line.strip().strip("|").split("|")]
        if not line.strip().startswith("|") or len(cells) < 3:
            continue
        if cells[0] in ("item_id", "") or set(cells[0]) <= set("-: "):
            continue
        item, kind, decision = cells[0], cells[1], cells[2].lower()
        note = cells[3] if len(cells) > 3 else ""
        if re.search(r"\bcase_\d+\b", line):
            raise ValueError(f"interpret_review.md line {n}: names a case ID; a review "
                             "decision applies to a text, never to one case")
        if decision not in REVIEW_DECISIONS:
            raise ValueError(f"interpret_review.md line {n}: decision {decision!r} is not one "
                             f"of {REVIEW_DECISIONS}")
        out[item] = {"kind": kind, "decision": decision, "note": note}
    return out


def load_review(path: Path = REVIEW_FILE) -> dict[str, dict[str, str]]:
    return parse_review(path.read_text(encoding="utf-8")) if path.exists() else {}


# --------------------------------------------------------------------- sources
class RegexReadings:
    """Phase 1-3 readers (``--interpret regex`` and the default outside a run)."""

    name = "regex"

    def __init__(self, logging: bool = True) -> None:
        self.logging = logging
        self.log: list[dict[str, Any]] = []
        self._seen: set[tuple[str, str]] = set()
        self._ids: dict[tuple[str, str], str] = {}

    def item_id(self, kind: str, text: str) -> str:
        k = (kind, text)
        if k not in self._ids:
            from .interpret.layer import Text
            self._ids[k] = Text(kind, text).item_id
        return self._ids[k]

    # -- log ----------------------------------------------------------------
    def _record(self, kind: str, text: str, used: str, why: str) -> None:
        if not self.logging:
            return
        iid = self.item_id(kind, text)
        if (kind, iid) not in self._seen:
            self._seen.add((kind, iid))
            self.log.append({"kind": kind, "item_id": iid, "used": used, "why": why})

    def take_log(self) -> list[dict[str, Any]]:
        out, self.log, self._seen = self.log, [], set()
        return out

    # -- regex readers -------------------------------------------------------
    @staticmethod
    def regex_limit(text: str) -> dict[str, Any]:
        from .limits import parse_reason
        return parse_reason(text)

    @staticmethod
    def regex_definition(text: str | None):
        from .measurement import classify_definition
        return classify_definition(text)

    @staticmethod
    def regex_audit(row: Row) -> frozenset[str]:
        from .audit import AUDIT_COLUMNS, text_flags
        out: set[str] = set()
        for col in AUDIT_COLUMNS:
            out |= text_flags(row.get(col))
        return frozenset(out)

    # -- core lookups ---------------------------------------------------------
    def limit(self, text: str, regex: dict[str, Any] | None = None) -> dict[str, Any]:
        """``regex``: the row's ``parse_reason`` if the caller already has it."""
        self._record("limit", text, "regex", "--interpret regex")
        return self.regex_limit(text) if regex is None else regex

    def definition(self, text: str | None):
        """A ``measurement.PhraseRule`` (key, effect, note)."""
        if text and " ".join(text.split()):
            self._record("definition", text, "regex", "--interpret regex")
        return self.regex_definition(text)

    def audit_flags(self, row: Row) -> frozenset[str]:
        from .interpret.layer import audit_text
        self._record("audit", audit_text(row), "regex", "--interpret regex")
        return self.regex_audit(row)


class TableReadings(RegexReadings):
    """Validated LLM readings from an :class:`InterpretationTable`, used where
    they agree with the regex or where the conflict was reviewed."""

    name = "llm"

    def __init__(self, table, review: dict[str, dict[str, str]] | None = None) -> None:
        super().__init__()
        self.table = table
        self._entries: dict[tuple[str, str], dict[str, Any] | None] = {}
        self.review = load_review() if review is None else review

    def pick(self, kind: str, text: str) -> tuple[dict[str, Any] | None, str]:
        """(LLM reading or None, why). None means: use the regex reading."""
        k = (kind, text)
        if k not in self._entries:
            self._entries[k] = self.table.entry(kind, text)
        e = self._entries[k]
        if e is None or e.get("llm") is None:
            why = "no LLM reading" + (f" ({e['fallback_reason']})" if e and
                                      e.get("fallback_reason") else "")
            self._record(kind, text, "regex", why)
            return None, why
        if e.get("conflict"):
            r = self.review.get(e["item_id"])
            fields = ", ".join(d["field"] for d in e.get("diffs") or [] if d.get("conflict"))
            if r is None:
                why = f"unreviewed conflict on {fields}; regex kept"
                self._record(kind, text, "regex", why)
                return None, why
            why = f"conflict on {fields} reviewed: {r['decision']}"
        else:
            why = "agrees with the regex on the fields the core uses"
        self._record(kind, text, "llm", why)
        return e["llm"], why

    def limit(self, text: str, regex: dict[str, Any] | None = None) -> dict[str, Any]:
        regex = self.regex_limit(text) if regex is None else regex
        llm, _ = self.pick("limit", text)
        return regex if llm is None else merge_limit(regex, llm)

    def definition(self, text: str | None):
        rule = self.regex_definition(text)
        if not (text and " ".join(text.split())):
            return rule
        llm, why = self.pick("definition", text)
        if llm is None or llm.get("effect") == rule.effect:
            return rule
        from .measurement import PhraseRule
        span = llm.get("reason_span") or ""
        return PhraseRule("llm_reading", llm["effect"], "",
                          f"LLM reading ({why})" + (f": {span}" if span else ""))

    def audit_flags(self, row: Row) -> frozenset[str]:
        from .interpret.layer import audit_text
        llm, _ = self.pick("audit", audit_text(row))
        return self.regex_audit(row) if llm is None else frozenset(llm.get("flags") or [])


def merge_limit(regex: dict[str, Any], llm: dict[str, Any]) -> dict[str, Any]:
    """The regex parse with the core's fields replaced by the LLM reading's.
    ``creative_requirement`` always stays the regex one (VLM input, frozen)."""
    out = dict(regex)
    for f in LIMIT_FIELDS:
        if llm.get(f) is None:
            out.pop(f, None)
        else:
            out[f] = llm[f]
    out["no_capacity"] = bool(llm.get("no_capacity"))
    tt = dict(regex.get("test_terms") or {})
    for f in TEST_TERM_FIELDS:
        v = (llm.get("test_terms") or {}).get(f)
        if v is None:
            tt.pop(f, None)
        else:
            tt[f] = v
    out["test_terms"] = tt or None
    return out


# --------------------------------------------------------------------- active source
_DEFAULT = RegexReadings(logging=False)
_ACTIVE: ContextVar[RegexReadings | None] = ContextVar("readings", default=None)


def current() -> RegexReadings:
    return _ACTIVE.get() or _DEFAULT


@contextmanager
def use(source: RegexReadings | None) -> Iterator[RegexReadings]:
    token = _ACTIVE.set(source)
    try:
        yield current()
    finally:
        _ACTIVE.reset(token)
