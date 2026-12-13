"""Phase-1 report: can the ~30 twin-ad ties be broken without a model?

A twin tie (architecture R32) is two campaign ads in the same eligible scope
of a scored case whose pooled spend and confirmed qualifying count at
``as_of`` are identical, so the objective cannot rank them.

For each tie this script reports whether
  1. the selected ad-limit row decides it (one twin blocked or without a row),
  2. the ads catalog decides it: CTA, copy wording, or media structure
     (no media / one image / a gallery / a video) against the requirement,
and what is left for a visual check of the survivor.

Requirement sources: the selected limit row's reason (``limits.py``), or, for
placement-review questions without limit rows, the question sentence
"Placement approval requires the shipped creative to use <X>."

Metrics here are deliberately simple (pooled spend and latest confirmed
count, no measurement gate); they only locate ties.

Usage:  python3 code/scripts/twin_ties.py [--out code/docs/phase1_twin_ties.md]
"""
from __future__ import annotations

import argparse
import itertools
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.limits import LimitSelection, select_case_limits  # noqa: E402
from agent.loader import Dataset, Request, shared_dataset  # noqa: E402
from agent.retrieval import (get_ads, get_case_scopes, get_deliveries,  # noqa: E402
                             get_outcomes, get_secondary)
from agent.rules import classify  # noqa: E402

# ------------------------------------------------------------------ tie scan


def find_twin_ties(ds: Dataset, req: Request) -> list[dict]:
    scopes = get_case_scopes(ds, req.case_id, eligible_only=True)
    dl = get_deliveries(ds, scopes.source_ids, req.as_of, campaign_id=req.campaign_id)
    oc = {r["delivery_id"]: r for r in get_outcomes(
        ds, dl.source_ids, req.as_of, event=req.success_event, stage="outcome").rows}
    sc = {r["delivery_id"]: r for r in get_secondary(
        ds, dl.source_ids, req.as_of, metric=req.secondary_metric).rows}
    pool: dict = defaultdict(lambda: {"spend": 0.0, "out": 0, "pending": False,
                                      "num": 0, "den": 0, "sec_pending": False})
    for d in dl.rows:
        p = pool[(d["scope_id"], d["ad_id"])]
        p["spend"] += d["spend_usd"]
        o = oc.get(d["delivery_id"])
        if o is None or o["count"] is None:
            p["pending"] = True
        else:
            p["out"] += o["count"]
        s = sc.get(d["delivery_id"])
        if s is None or s["numerator"] is None:
            p["sec_pending"] = True
        else:
            p["num"] += s["numerator"]
            p["den"] += s["denominator"]
    by_scope = defaultdict(list)
    for (sid, ad), p in pool.items():
        by_scope[sid].append((ad, p))
    ties = []
    for sid, ads in by_scope.items():
        for (a1, p1), (a2, p2) in itertools.combinations(sorted(ads, key=lambda x: _ad_num(x[0])), 2):
            if (not p1["pending"] and not p2["pending"]
                    and abs(p1["spend"] - p2["spend"]) < 1e-9 and p1["out"] == p2["out"]):
                ties.append({"scope_id": sid, "ads": (a1, a2), "metrics": {a1: p1, a2: p2}})
    return ties


def _ad_num(ad_id: str) -> int:
    return int(ad_id.split("_")[1])


# ------------------------------------------------------- requirement checks
GENERIC = {"creative", "copy", "wording", "message", "explainer", "use", "and",
           "with", "or", "the", "a", "of", "to", "up", "focused", "guide", "without", "no"}
MEDIA_WORDS = {"video": "video", "still": "image", "image": "image", "text": "none"}
CTA_RX = re.compile(r"\b(Book Now|Install Now|Learn More|Request a demo|Shop Now|Download)\b", re.I)


def stem(word: str) -> str:
    w = word.lower()
    for suf in ("ing", "ed", "es", "s"):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            w = w[: -len(suf)]
            break
    if len(w) >= 2 and w[-1] == w[-2] and w[-1] not in "aeiou":
        w = w[:-1]
    if w.endswith("e") and len(w) > 3:
        w = w[:-1]
    return w[:5]


def tokens(text: str) -> set[str]:
    return {stem(t) for t in re.findall(r"[A-Za-z0-9]+", text or "") if t.lower() not in GENERIC}


def media_info(ad: dict) -> dict:
    paths = [p for p in (ad.get("media_path") or "").splitlines() if p.strip()]
    kinds = {"video" if p.lower().endswith(".mp4") else "image" for p in paths}
    kind = "none" if not paths else ("video" if "video" in kinds else "image")
    return {"n": len(paths), "kind": kind, "slug": " ".join(Path(p).stem for p in paths)}


def question_requirement(question: str) -> str | None:
    m = re.search(r"Placement approval requires the shipped creative to use (.+?)\.(?:\s|$)",
                  " ".join(question.split()))
    return m.group(1) if m else None


def check_question_requirement(req_text: str, ad: dict) -> dict:
    """Lexical check of 'shipped creative uses <X>' against copy + CTA (+ media type)."""
    forbidden = {stem(w) for w in re.findall(r"(?<![-\w])(?:with no|without|no)\s+([A-Za-z]+)", req_text)}
    words = tokens(req_text) - forbidden
    media_req = {MEDIA_WORDS[w] for w in re.findall(r"[a-z]+", req_text.lower()) if w in MEDIA_WORDS}
    content = words - {stem(w) for w in MEDIA_WORDS}
    text_toks = tokens(f"{ad['ad_copy']} {ad['cta'] or ''}")
    mi = media_info(ad)
    slug_toks = tokens(mi["slug"].replace("-", " "))
    return {
        "terms": sorted(content),
        "copy_hits": sorted(content & text_toks),
        "slug_hits": sorted(content & slug_toks),
        "forbidden_hits": sorted(forbidden & text_toks),
        "media_required": sorted(media_req),
        "media_ok": (not media_req) or mi["kind"] in media_req,
        "media": mi,
    }


def check_limit_requirement(sel: LimitSelection, ad: dict) -> dict:
    """Structural checks of a limit-row requirement against the ads catalog.

    Returns failed / passed checks and the clauses only a visual check can
    settle (``visual_left``)."""
    req = sel.creative_requirement or {}
    mi = media_info(ad)
    failed, passed, visual_left = [], [], []
    for s in req.get("sentences", []):
        clause_checked = False
        # CTA required unless negated right before it ("not ... Learn More")
        for m in CTA_RX.finditer(s):
            cta = m.group(1)
            if re.search(r"\b(not|no|cannot|instead of|outside)\b[^.]{0,40}$", s[:m.start()], re.I):
                continue
            clause_checked = True
            ok = (ad["cta"] or "").strip().lower() == cta.lower()
            (passed if ok else failed).append(f"CTA must be {cta!r} (ad has {ad['cta']!r})")
        # media structure
        if re.search(r"accepts exactly one image", s, re.I):
            clause_checked = True
            ok = mi["n"] == 1 and mi["kind"] == "image"
            (passed if ok else failed).append(f"exactly one image (ad has {mi['n']} file(s))")
        if re.search(r"full .*gallery|stand-alone tile cannot", s, re.I):
            clause_checked = True
            ok = mi["n"] > 1
            (passed if ok else failed).append(f"full gallery, not a single tile (ad has {mi['n']} file(s))")
        if re.search(r"caption-only|no attached image or video", s, re.I):
            clause_checked = True
            ok = mi["n"] == 0
            (passed if ok else failed).append(f"no attached media (ad has {mi['kind']})")
        if re.search(r"in the video itself", s, re.I):
            clause_checked = True
            ok = mi["kind"] == "video"
            (passed if ok else failed).append(f"must be a video (ad has {mi['kind']})")
        if re.search(r"\bin copy\b", s, re.I) and (m := re.search(r"Show the (.+?) in copy", s)):
            want = tokens(m.group(1)) - {stem("promise")}
            hit = want & tokens(ad["ad_copy"])
            ok = hit == want
            (passed if ok else failed).append(f"copy shows {m.group(1)!r} (matched {sorted(hit)})")
        if re.search(r"caption to ask how", s, re.I):
            # "needs the caption to ask how the exact electric trim fits a route"
            ok = "?" in (ad["ad_copy"] or "") and "route" in (ad["ad_copy"] or "").lower()
            (passed if ok else failed).append("caption asks how the van fits a route")
            clause_checked = True
        if re.search(r"\b(artwork|image|picture|still|render|footage|cut|video|card|frame|"
                     r"opening|first second|visible|show)\b", s, re.I) and not (
                clause_checked and not re.search(r"\b(artwork|show|visible)\b", s, re.I)):
            # "may carry"/"is fine" are permissions; "in copy" clauses were checked on the text.
            if not re.search(r"may carry|is fine|\bin copy\b", s, re.I):
                visual_left.append(s)
    return {"failed": list(dict.fromkeys(failed)), "passed": list(dict.fromkeys(passed)),
            "visual_left": list(dict.fromkeys(visual_left)),
            "media": mi}


# ------------------------------------------------------------------ verdicts
def assess(ds: Dataset, req: Request, tie: dict) -> dict:
    sid, (a1, a2) = tie["scope_id"], tie["ads"]
    sels, _ = select_case_limits(ds, req)
    ads = {a["ad_id"]: a for a in get_ads(ds, [a1, a2]).rows}
    res: dict = {"case_id": req.case_id, "type": classify(req.question).type, "scope_id": sid,
                 "ads": (a1, a2), "spend": round(tie["metrics"][a1]["spend"], 2),
                 "outcomes": tie["metrics"][a1]["out"], "per_ad": {}}

    # 1. limit row
    lim = {a: sels.get((sid, a)) for a in (a1, a2)}
    has_row = {a: bool(lim[a] and lim[a].selected) for a in (a1, a2)}
    fundable = {a: (lim[a].fundable if has_row[a] else None) for a in (a1, a2)}
    if has_row[a1] != has_row[a2]:
        res["limit_decides"] = "one twin has no applicable limit row"
    elif has_row[a1] and fundable[a1] != fundable[a2]:
        res["limit_decides"] = "one twin blocked ($0 / capacity 0)"
    else:
        res["limit_decides"] = None
    same_text = has_row[a1] and has_row[a2] and (
        lim[a1].creative_requirement or {}).get("text") == (lim[a2].creative_requirement or {}).get("text")
    res["limit_rows"] = {a: (lim[a].limit_id if has_row[a] else None) for a in (a1, a2)}
    res["caps"] = {a: (lim[a].cap_usd if has_row[a] else None) for a in (a1, a2)}
    res["same_requirement_text"] = same_text

    # secondary limit (informational: does the guardrail already remove a twin?)
    sec = {}
    for a in (a1, a2):
        m = tie["metrics"][a]
        if m["sec_pending"] or not m["den"]:
            sec[a] = None
        else:
            rate = 100 * m["num"] / m["den"]
            ok = rate <= req.secondary_limit_pct if req.secondary_operator == "<=" else rate >= req.secondary_limit_pct
            sec[a] = (round(rate, 2), ok)
    res["secondary"] = sec
    res["secondary_decides"] = (None not in sec.values()
                                and sec[a1][1] != sec[a2][1])

    # 2. catalog checks
    qreq = question_requirement(req.question)
    if has_row[a1] and has_row[a2]:
        res["requirement_source"] = f"ad_limits.reason ({res['limit_rows'][a1]}, {res['limit_rows'][a2]})"
        res["requirement"] = (lim[a1].creative_requirement or {}).get("text")
        for a in (a1, a2):
            res["per_ad"][a] = check_limit_requirement(lim[a], ads[a])
        fails = {a: bool(res["per_ad"][a]["failed"]) for a in (a1, a2)}
        survivors = [a for a in (a1, a2) if not fails[a]]
        if len(survivors) == 1:
            s = survivors[0]
            left = res["per_ad"][s]["visual_left"]
            res["catalog_decides"] = True
            res["survivor"] = s
            res["verdict"] = "A: decided, survivor fully text-verified" if not left else \
                "B: tie broken by catalog; survivor still needs a visual check"
        elif not survivors:
            res["catalog_decides"] = True
            res["survivor"] = None
            res["verdict"] = "A: decided, neither twin complies"
        else:
            res["catalog_decides"] = False
            res["survivor"] = None
            res["verdict"] = "C: not decidable from limit row or catalog (media inspection needed)"
    elif qreq:
        res["requirement_source"] = "question text (no ad_limits rows for either twin)"
        res["requirement"] = qreq
        for a in (a1, a2):
            res["per_ad"][a] = check_question_requirement(qreq, ads[a])
        score = {a: (len(res["per_ad"][a]["copy_hits"]) if res["per_ad"][a]["media_ok"]
                     and not res["per_ad"][a]["forbidden_hits"] else -1) for a in (a1, a2)}
        only = {a: set(res["per_ad"][a]["copy_hits"]) - set(res["per_ad"][b]["copy_hits"])
                for a, b in ((a1, a2), (a2, a1))}
        winners = [a for a in (a1, a2) if score[a] >= 0 and (only[a] or score[a] > score[_other(a, a1, a2)])
                   and not (only[_other(a, a1, a2)] and score[_other(a, a1, a2)] >= 0)]
        if len(winners) == 1:
            s = winners[0]
            pa = res["per_ad"][s]
            missing = set(pa["terms"]) - set(pa["copy_hits"])
            res["catalog_decides"] = True
            res["survivor"] = s
            res["missing_from_copy"] = sorted(missing)
            res["slug_covers_rest"] = missing <= set(pa["slug_hits"])
            slug_pick = {a: len(res["per_ad"][a]["slug_hits"]) for a in (a1, a2)}
            res["slug_agrees"] = slug_pick[s] >= slug_pick[_other(s, a1, a2)]
            res["verdict"] = ("A: decided, survivor fully text-verified" if not missing else
                              "B: tie broken by copy/CTA; survivor still needs a visual check")
        else:
            res["catalog_decides"] = False
            res["survivor"] = None
            slug = {a: len(res["per_ad"][a]["slug_hits"]) for a in (a1, a2)}
            if slug[a1] != slug[a2]:
                res["slug_pick"] = a1 if slug[a1] > slug[a2] else a2
            res["verdict"] = "C: not decidable from limit row or catalog (media inspection needed)"
    else:
        res["requirement_source"] = None
        res["requirement"] = None
        res["catalog_decides"] = False
        res["survivor"] = None
        res["verdict"] = "C: no requirement found"
    return res


def _other(a: str, a1: str, a2: str) -> str:
    return a2 if a == a1 else a1


# -------------------------------------------------------------------- report
def run(ds: Dataset) -> list[dict]:
    rows = []
    for req in ds.requests:
        for tie in find_twin_ties(ds, req):
            rows.append(assess(ds, req, tie))
    return rows


def render(rows: list[dict]) -> str:
    v = Counter(r["verdict"][0] for r in rows)
    lim = sum(1 for r in rows if r["limit_decides"])
    cat = sum(1 for r in rows if r["catalog_decides"])
    sec = sum(1 for r in rows if r["secondary_decides"])
    src = Counter("limit rows" if (r["requirement_source"] or "").startswith("ad_limits") else
                  "question" if r["requirement_source"] else "none" for r in rows)
    L = []
    L.append("# Phase 1: twin-ad ties without a model\n")
    L.append("Generated by `code/scripts/twin_ties.py` (read-only over `dataset/`). "
             "A twin tie is two campaign ads in one eligible scope with identical pooled spend "
             "and confirmed qualifying count at `as_of` (simple pooling, no measurement gate).\n")
    L.append("## Summary\n")
    L.append(f"- Ties found: **{len(rows)}** in {len({r['case_id'] for r in rows})} scored cases "
             f"({dict(Counter(r['type'] for r in rows))}).")
    L.append(f"- Requirement source: {dict(src)}.")
    L.append(f"- **Selected limit row decides the tie: {lim} of {len(rows)}.** Where limit rows exist, "
             "both twins get a row with the same requirement text and both are fundable, so the row "
             "supplies the requirement but never picks the twin by itself.")
    L.append(f"- **Ads catalog (CTA, copy, media structure) breaks the tie: {cat} of {len(rows)}.**")
    L.append(f"  - A (decided and survivor fully verified from text/structure): {v['A']}")
    L.append(f"  - B (tie broken, survivor still needs a visual check of an image/video detail): {v['B']}")
    L.append(f"  - C (needs media inspection to break the tie): {v['C']}")
    L.append(f"- Secondary limit alone already separates the twins in {sec} case(s) "
             "(informational; the tie scan ranks on the primary only).\n")
    L.append("Reading: under the v5 rule \"unclear → not funded\", a no-key run can fund the A cases "
             "now, should drop the eliminated twin in B cases (and fund the survivor only once a "
             "visual check or an explicit policy allows it), and leaves C cases to the model.\n")
    L.append("## Per case\n")
    L.append("| case | type | scope | twins | limit rows (cap) | requirement source | limit decides | catalog decides | survivor | verdict |")
    L.append("|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        a1, a2 = r["ads"]
        lr = ", ".join(f"{a}: {r['limit_rows'][a] or '—'}" + (f" (${r['caps'][a]})" if r["caps"][a] is not None else "")
                       for a in (a1, a2))
        src_short = "limit reason" if (r["requirement_source"] or "").startswith("ad_limits") else "question"
        L.append(f"| {r['case_id']} | {r['type']} | {r['scope_id']} | {a1} / {a2} | {lr} | {src_short} | "
                 f"{r['limit_decides'] or 'no'} | {'yes' if r['catalog_decides'] else 'no'} | "
                 f"{r['survivor'] or '—'} | {r['verdict'][0]} |")
    L.append("\n## Evidence per case\n")
    for r in rows:
        a1, a2 = r["ads"]
        L.append(f"### {r['case_id']} ({r['type']}, {r['scope_id']}): {a1} vs {a2}\n")
        L.append(f"- Tie: spend ${r['spend']}, {r['outcomes']} confirmed outcomes each. "
                 f"Secondary: {a1} {r['secondary'][a1]}, {a2} {r['secondary'][a2]}.")
        L.append(f"- Requirement ({r['requirement_source']}): \"{r['requirement']}\"")
        for a in (a1, a2):
            pa = r["per_ad"].get(a, {})
            if "failed" in pa:
                L.append(f"- {a}: fails {pa['failed'] or 'nothing'}; passes {pa['passed'] or 'nothing'}"
                         + (f"; visual clauses left: {pa['visual_left']}" if pa["visual_left"] else ""))
            elif "terms" in pa:
                L.append(f"- {a}: copy/CTA terms {pa['copy_hits']} of {pa['terms']}; media file name "
                         f"terms {pa['slug_hits']}; media {pa['media']['kind']}"
                         + (f"; forbidden terms present {pa['forbidden_hits']}" if pa["forbidden_hits"] else "")
                         + ("" if pa["media_ok"] else f"; media type fails (needs {pa['media_required']})"))
        if r.get("missing_from_copy"):
            L.append(f"- Survivor's requirement terms not in copy/CTA: {r['missing_from_copy']}"
                     f" (media file name covers them: {'yes' if r['slug_covers_rest'] else 'no'}).")
        if r.get("slug_pick"):
            L.append(f"- Copy/CTA is ambiguous (each twin carries part of the requirement); "
                     f"the media file name alone points to {r['slug_pick']}.")
        if "slug_agrees" in r:
            L.append(f"- Media file name points to the same twin: {'yes' if r['slug_agrees'] else 'no'}.")
        L.append(f"- Verdict: **{r['verdict']}**\n")
    return "\n".join(L) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=Path(__file__).resolve().parents[1] / "docs" / "phase1_twin_ties.md")
    args = ap.parse_args()
    rows = run(shared_dataset())
    args.out.write_text(render(rows), encoding="utf-8")
    v = Counter(r["verdict"][0] for r in rows)
    print(f"ties={len(rows)} limit_decides={sum(1 for r in rows if r['limit_decides'])} "
          f"catalog_decides={sum(1 for r in rows if r['catalog_decides'])} A={v['A']} B={v['B']} C={v['C']}")
    for r in rows:
        print(f"  {r['case_id']:9} {r['type']:20} {r['ads'][0]:>6}/{r['ads'][1]:<6} survivor={r['survivor'] or '-':6} {r['verdict']}")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
