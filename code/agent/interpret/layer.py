"""LLM interpretation layer: static texts, batched, cached per text (§2.6.1, R45).

1. ``collect_texts(ds)`` gathers each distinct static text once: request
   questions (scored and sample), ``ad_limits.reason``, non-null
   ``measurement_definition`` and A/B arm audit text. None depends on
   ``as_of``, so batching them leaks no evidence across cases (R43).
2. ``stage_spec(kind)`` packs them into calls (``llm.batching``), validates
   each reading against its schema and spans, and caches each text's reading
   separately under (model, prompt version, text hash).
3. ``InterpretationTable.build`` joins, per text, the validated LLM reading
   (if cached) and the regex baseline reading: ``{llm, regex, used, agree,
   conflict, diffs, fallback_reason}``. A disagreement on a numeric field or a
   gate effect is a ``conflict``; conflicts are listed in the report and are
   reviewed by hand before a run uses the readings (a review fixes the prompt
   or records a regex error, never a per-case override).

The verifier's extra rules (``extra_rules_for``) come only from validated
LLM readings, and only for the kinds the verifier can check.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..llm import config
from ..llm.batching import Item, Outcome, StageSpec
from ..llm.cache import ItemCache, stable_hash
from ..llm.prompting import load_prompt
from ..loader import Dataset
from ..verifier import CHECKABLE_KINDS
from . import baseline
from .schemas import (KINDS, LIMIT_NUMBER_FIELDS, TEST_TERM_FIELDS, batch_schema, norm,
                      validate)

SCHEMA_VERSION = "1"
STAGE_PREFIX = "interpret_"
AUDIT_COLUMNS = ("assignment_method", "changed_element", "held_fixed")

# Per-kind packing: max items per call and estimated output tokens per item.
PACKING: dict[str, dict[str, int]] = {
    "question": {"max_items": 80, "est_out": 350},
    "limit": {"max_items": 100, "est_out": 250},
    "definition": {"max_items": 100, "est_out": 60},
    "audit": {"max_items": 80, "est_out": 150},
}
VERIFIER_RULE_KINDS = CHECKABLE_KINDS     # min_outcomes, hold_for_test, block_quote,
#                                          leave_open_if, test_price


@dataclass(frozen=True)
class Text:
    kind: str
    text: str

    @property
    def hash(self) -> str:
        return stable_hash(f"{self.kind}\x1f{norm(self.text)}")

    @property
    def item_id(self) -> str:
        return f"{self.kind[0]}_{self.hash[:10]}"


def audit_text(row: dict[str, Any]) -> str:
    return "\n".join(f"{c}: {' '.join((row.get(c) or '').split())}" for c in AUDIT_COLUMNS)


def collect_texts(ds: Dataset) -> dict[str, list[Text]]:
    def uniq(kind: str, texts) -> list[Text]:
        seen: dict[str, Text] = {}
        for t in texts:
            if t and norm(t):
                x = Text(kind, t)
                seen.setdefault(x.hash, x)
        return list(seen.values())

    return {
        "question": uniq("question", [r.question for r in ds.requests + ds.sample_requests]),
        "limit": uniq("limit", [r["reason"] for r in ds.query(
            "ad_limits", "SELECT reason FROM ad_limits ORDER BY limit_id")]),
        "definition": uniq("definition", [r["measurement_definition"] for r in ds.query(
            "outcome_reports", "SELECT measurement_definition FROM outcome_reports "
            "WHERE measurement_definition IS NOT NULL ORDER BY report_id")]),
        "audit": uniq("audit", [audit_text(r) for r in ds.query(
            "ab_tests", "SELECT * FROM ab_tests ORDER BY comparison_id, arm_id")]),
    }


# --------------------------------------------------------------------- stages
def prompt_version(kind: str) -> str:
    return f"{load_prompt('interpret_' + kind)[0]}|schema/{SCHEMA_VERSION}"


def make_items(texts: list[Text]) -> list[Item]:
    out = []
    for t in texts:
        k = t.kind
        out.append(Item(id=t.item_id, hash=t.hash, payload=t,
                        est_in=config.estimate_tokens(t.text) + 25,
                        est_out=PACKING[k]["est_out"]))
    return out


def _build_parts(kind: str):
    def build(batch: list[Item]) -> list[dict[str, Any]]:
        items = []
        for it in batch:
            x: dict[str, Any] = {"item_id": it.id, "text": it.payload.text}
            if it.errors:
                x["previous_errors"] = it.errors
            items.append(x)
        return [{"text": f"{len(items)} items ({kind}). Return one reading per item.\n"
                         + json.dumps({"items": items}, ensure_ascii=False, indent=1)}]
    return build


def _parse(kind: str):
    def parse(data: Any, batch: list[Item]) -> dict[str, Outcome]:
        by_id = {b.id: b for b in batch}
        out: dict[str, Outcome] = {b.id: Outcome() for b in batch}
        rows = data.get("items") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            for o in out.values():
                o.errors.append("response has no items list")
            return out
        seen: set[str] = set()
        for row in rows:
            iid = (row or {}).get("item_id")
            if iid not in by_id:
                continue                       # unknown ID: ignored, never cached
            if iid in seen:
                out[iid].errors.append("item answered twice")
                out[iid].values.clear()
                continue
            seen.add(iid)
            errs = validate(kind, row.get("reading"), by_id[iid].payload.text)
            if errs:
                out[iid].errors.extend(errs)
            else:
                out[iid].values[by_id[iid].hash] = row["reading"]
        return out
    return parse


def stage_spec(kind: str) -> StageSpec:
    version, system = load_prompt("interpret_" + kind)
    return StageSpec(
        name=STAGE_PREFIX + kind, prompt_version=prompt_version(kind), system=system,
        response_schema=batch_schema(kind), build_parts=_build_parts(kind),
        parse=_parse(kind), max_items=PACKING[kind]["max_items"],
        overhead_tokens=config.estimate_tokens(system) + 600)


# --------------------------------------------------------------------- agreement
def _num(x: Any) -> float | None:
    return None if x is None else float(x)


def compare(kind: str, llm: dict, regex: dict) -> list[dict[str, Any]]:
    """Field-level differences. ``conflict`` marks numeric and gate-effect
    disagreements; ``llm_only`` marks rules the regex has no reader for."""
    d: list[dict[str, Any]] = []

    def diff(fieldname: str, a: Any, b: Any, conflict: bool) -> None:
        if a != b:
            d.append({"field": fieldname, "llm": a, "regex": b, "conflict": conflict})

    if kind == "question":
        diff("type", llm.get("type"), regex.get("type"), False)
        def rule_set(r: dict, kinds=None) -> set:
            out = set()
            for x in r.get("extra_rules") or []:
                if kinds and x.get("kind") not in kinds:
                    continue
                a = x.get("args") or {}
                out.add((x.get("kind"), a.get("delivery_id"), a.get("ad_id"),
                         _num(a.get("value_usd"))))
            return out
        regex_kinds = {"reference_delivery", "per_ad_value"}
        diff("extra_rules[reference_delivery, per_ad_value]",
             sorted(map(str, rule_set(llm, regex_kinds))),
             sorted(map(str, rule_set(regex, regex_kinds))), True)
        diff("creative_requirement present",
             any(x.get("kind") == "creative_requirement" for x in llm.get("extra_rules") or []),
             any(x.get("kind") == "creative_requirement" for x in regex.get("extra_rules") or []),
             False)
        only = sorted({x.get("kind") for x in llm.get("extra_rules") or []}
                      - regex_kinds - {"creative_requirement"})
        if only:
            d.append({"field": "llm_only rule kinds", "llm": only, "regex": None,
                      "conflict": False, "llm_only": True})
    elif kind == "limit":
        for f in LIMIT_NUMBER_FIELDS:
            diff(f, _num(llm.get(f)), _num(regex.get(f)), True)
        lt, rt = llm.get("test_terms") or {}, regex.get("test_terms") or {}
        for f in TEST_TERM_FIELDS:
            diff(f"test_terms.{f}", _num(lt.get(f)), _num(rt.get(f)), True)
        diff("no_capacity", bool(llm.get("no_capacity")), bool(regex.get("no_capacity")), True)
        lc, rc = llm.get("creative_requirement"), regex.get("creative_requirement")
        diff("creative_requirement present", lc is not None, rc is not None, False)
        diff("creative_requirement.max_video_seconds", _num((lc or {}).get("max_video_seconds")),
             _num((rc or {}).get("max_video_seconds")), True)
        diff("status_tags", sorted(llm.get("status_tags") or []),
             sorted(regex.get("status_tags") or []), False)
    elif kind == "definition":
        diff("effect", llm.get("effect"), regex.get("effect"), True)
    elif kind == "audit":
        diff("flags", sorted(llm.get("flags") or []), sorted(regex.get("flags") or []), False)
        diff("clean", llm.get("clean"), regex.get("clean"), True)      # the A/B gate
    return d


# --------------------------------------------------------------------- table
@dataclass
class InterpretationTable:
    model: str
    entries: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)  # kind -> hash -> e

    @classmethod
    def build(cls, ds: Dataset, cache: ItemCache | None = None, model: str = config.MODEL_ID,
              use_llm: bool = True, fallback: dict[str, str] | None = None
              ) -> "InterpretationTable":
        cache = cache or ItemCache()
        fallback = fallback or {}
        table = cls(model)
        for kind, texts in collect_texts(ds).items():
            spec_name, version = STAGE_PREFIX + kind, prompt_version(kind)
            rows = table.entries.setdefault(kind, {})
            for t in texts:
                regex = baseline.read(kind, t.text)
                hit = cache.get(spec_name, model, version, t.hash) if use_llm else None
                llm = hit["value"] if hit else None
                diffs = compare(kind, llm, regex) if llm is not None else []
                rows[t.hash] = {
                    "item_id": t.item_id, "text": t.text, "llm": llm, "regex": regex,
                    "used": "llm" if llm is not None else "regex",
                    "agree": (not [x for x in diffs if not x.get("llm_only")]) if llm is not None
                    else None,
                    "conflict": any(x["conflict"] for x in diffs),
                    "diffs": diffs,
                    "fallback_reason": None if llm is not None else (
                        fallback.get(t.item_id) or ("llm off" if not use_llm else "not cached")),
                }
        return table

    # -- lookups ---------------------------------------------------------
    def entry(self, kind: str, text: str) -> dict[str, Any] | None:
        return self.entries.get(kind, {}).get(Text(kind, text).hash)

    def reading(self, kind: str, text: str) -> dict[str, Any] | None:
        e = self.entry(kind, text)
        return None if e is None else (e["llm"] if e["used"] == "llm" else e["regex"])

    def extra_rules_for(self, question: str) -> list[dict[str, Any]]:
        """Verifier rules ``{id, kind, args, span, source}`` from the validated LLM
        reading of a question (none from the regex baseline)."""
        e = self.entry("question", question)
        if not e or e["used"] != "llm":
            return []
        out = []
        for n, r in enumerate(e["llm"].get("extra_rules") or [], 1):
            if r.get("kind") not in VERIFIER_RULE_KINDS:
                continue
            args = {k: v for k, v in (r.get("args") or {}).items() if v is not None}
            out.append({"id": f"{e['item_id']}#{n}", "kind": r["kind"], "args": args,
                        "span": r.get("span"), "source": "interpretation:llm"})
        return out

    # -- reports ---------------------------------------------------------
    def stats(self) -> dict[str, dict[str, int]]:
        out = {}
        for kind in KINDS:
            rows = self.entries.get(kind, {}).values()
            out[kind] = {"texts": len(rows),
                         "llm": sum(1 for r in rows if r["used"] == "llm"),
                         "regex_fallback": sum(1 for r in rows if r["used"] == "regex"),
                         "agree": sum(1 for r in rows if r["agree"] is True),
                         "disagree": sum(1 for r in rows if r["agree"] is False),
                         "conflicts": sum(1 for r in rows if r["conflict"])}
        return out

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"model": self.model, "stats": self.stats(),
                                    "entries": self.entries}, ensure_ascii=False, indent=1)
                        + "\n", encoding="utf-8")

    def report_md(self) -> str:
        st = self.stats()
        lines = ["# Interpretation layer: regex vs LLM", "",
                 f"Model `{self.model}`. A conflict is a disagreement on a numeric field or a "
                 "gate effect. With `--interpret llm` the core keeps the regex reading of a "
                 "conflicting text until its item ID is listed in `code/docs/interpret_review.md` "
                 "(`prompt fixed` or `regex error`, never a per-case override); agreeing "
                 "readings are used as they are. Reviewer findings on these conflicts: "
                 "`code/evaluation/interpret_notes.md`.",
                 "", "| kind | texts | LLM readings | regex fallback | agree | disagree | conflicts |",
                 "|---|---|---|---|---|---|---|"]
        for k, s in st.items():
            lines.append(f"| {k} | {s['texts']} | {s['llm']} | {s['regex_fallback']} | "
                         f"{s['agree']} | {s['disagree']} | {s['conflicts']} |")
        for k in KINDS:
            bad = [r for r in self.entries.get(k, {}).values() if r["conflict"]]
            other = [r for r in self.entries.get(k, {}).values()
                     if r["agree"] is False and not r["conflict"]]
            if not bad and not other:
                continue
            lines += ["", f"## {k}: {len(bad)} conflicts, {len(other)} other disagreements", ""]
            for r in bad + other:
                tag = "CONFLICT" if r["conflict"] else "differs"
                lines.append(f"- **{tag}** `{r['item_id']}`: " + "; ".join(
                    f"{x['field']}: llm={x['llm']!r} regex={x['regex']!r}" for x in r["diffs"]))
                lines.append(f"  - text: {norm(r['text'])[:240]}")
        fb = [r for k in KINDS for r in self.entries.get(k, {}).values()
              if r["used"] == "regex" and r["fallback_reason"] not in ("not cached", "llm off")]
        if fb:
            lines += ["", "## Validation fallbacks", ""]
            lines += [f"- `{r['item_id']}`: {r['fallback_reason']}" for r in fb]
        return "\n".join(lines) + "\n"
