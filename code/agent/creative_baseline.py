"""Catalog-only creative verdicts for ``--llm off`` (architecture §2.6.2, R32).

Ported from the generic parts of ``scripts/twin_ties.py``. Only three kinds
of check, each against the ``ads`` row, never the media itself:

1. **CTA**: a CTA named in a clause (any CTA string the ad catalog uses), unless
   negated just before it ("not ... Learn More", "instead of Book Now"), must
   equal ``ads.cta``.
2. **Media kind and count** from ``media_path``: none / one image / a gallery
   (several images) / video. Only the file count and extension are read; file
   names are never evidence.
3. **Quoted phrases**: a phrase in quotes that a clause requires must appear in
   ``ads.ad_copy``. A clause that places the phrase in the copy / caption /
   wording fails when it is absent; otherwise the absence only leaves the
   clause for a visual check.

Verdict per (ad, requirement):

- ``no``      at least one check failed (the eliminated twin of a tie, R32);
- ``yes``     every clause is settled by a passing check, or is a permission
              ("may carry", "is fine");
- ``unclear`` otherwise. Each unsettled clause is listed in ``pending`` with
              kind ``visual`` (it names something to see in the image or video)
              or ``text`` (it needs the interpretation layer). The pair stays
              unfunded and the reason says which check is pending (R32 B-case
              policy: a catalog survivor waits for the visual check).

Wording-specific checks from the phase-1 report (e.g. whether a caption asks a
particular question) are deliberately not ported; they belong to the model.
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any, Iterable

from .creative import NO, UNCLEAR, YES, CreativeVerdict, Requirement

Row = dict[str, Any]

NAME = "catalog_baseline"

_NEGATION_BEFORE = re.compile(r"\b(not|no|cannot|instead of|outside|rather than)\b[^.]{0,40}$", re.I)
_PERMISSION = re.compile(r"\b(may carry|is fine|are fine|is allowed|may use)\b", re.I)
_QUOTED = re.compile(r"[“\"]([^”\"]{2,80})[”\"]")
_NEGATED_QUOTE = re.compile(r"\b(no|without|not)\s+(?:the\s+)?$", re.I)
_COPY_LOCUS = re.compile(r"\b(in (?:the )?(?:body )?copy|caption|wording|headline text|body copy)\b", re.I)

# Media structure clauses.
_NO_MEDIA = re.compile(r"\b(caption-only|text-only|text placement|no attached image or video|"
                       r"send no attached)\b", re.I)
_ONE_IMAGE = re.compile(r"\bexactly one image\b", re.I)
_GALLERY = re.compile(r"\b(full [\w\s-]*gallery|stand-alone tile cannot)\b", re.I)
_VIDEO_KIND = re.compile(r"\b(video|footage|clip|playback|played portion)\b", re.I)
# "still" as a noun only ("the still must", "... earbuds still."), never the
# adverb ("renewal is still pending").
_IMAGE_KIND = re.compile(r"\b(?:the|a|an|one|single) still\b|\bstill image\b|\bstill(?=\s*[.!?]?\s*$)|"
                         r"\bphoto\b", re.I)
_TEXT_KIND = re.compile(r"\btext proof\b", re.I)

# Words that name something to be seen in the media. A clause that still has
# one of these after its checks needs a visual check.
_VISUAL = re.compile(
    r"\b(show|shows|showing|shown|visible|visibly|see|legible|readable|on screen|artwork|art|"
    r"image|picture|photo|still|render|footage|frame|shot|cut|card|cover|tile|opening|"
    r"first second|close-up|hero|visual|creative|storefront|scene|title card)\b", re.I)


_SHOW_ONLY = re.compile(r"\b(show|shows|showing|shown)\b", re.I)


def _pending_kind(clause: str) -> str:
    """'visual' when the clause names something to see in the media, 'text'
    when it is about the copy ("Show the X in copy") or names nothing visual."""
    strong = _VISUAL.sub(lambda m: "" if _SHOW_ONLY.fullmatch(m.group(0)) else "@", clause)
    if "@" in strong:
        return "visual"
    if _COPY_LOCUS.search(clause):
        return "text"
    return "visual" if _SHOW_ONLY.search(clause) else "text"


def media_info(ad: Row) -> dict[str, Any]:
    """File count and kind from ``media_path`` (extensions only)."""
    paths = [p.strip() for p in (ad.get("media_path") or "").splitlines() if p.strip()]
    exts = {PurePosixPath(p).suffix.lower() for p in paths}
    if not paths:
        kind = "none"
    elif ".mp4" in exts:
        kind = "video"
    elif len(paths) == 1:
        kind = "image"
    else:
        kind = "gallery"
    return {"n": len(paths), "kind": kind}


class BaselineCreativeProvider:
    """``CreativeVerdictProvider`` over the ads catalog (no model, no media)."""

    name = NAME

    def __init__(self, cta_vocabulary: Iterable[str]):
        ctas = sorted({c.strip() for c in cta_vocabulary if c and c.strip()}, key=len, reverse=True)
        self._cta_rx = (re.compile(r"\b(" + "|".join(re.escape(c) for c in ctas) + r")\b", re.I)
                        if ctas else None)

    @classmethod
    def from_dataset(cls, ds) -> "BaselineCreativeProvider":
        rows = ds.query("ads", "SELECT DISTINCT cta FROM ads WHERE cta IS NOT NULL AND cta != ''")
        return cls(r["cta"] for r in rows)

    # ------------------------------------------------------------ checks
    def _cta_checks(self, clause: str, ad: Row) -> list[dict[str, Any]]:
        out = []
        if self._cta_rx is None:
            return out
        for m in self._cta_rx.finditer(clause):
            if _NEGATION_BEFORE.search(clause[:m.start()]):
                continue
            want, have = m.group(1), (ad.get("cta") or "").strip()
            out.append({"check": "cta", "clause": clause,
                        "result": "pass" if have.lower() == want.lower() else "fail",
                        "detail": f"CTA must be {want!r}; ad has {have or None!r}"})
        return out

    @staticmethod
    def _media_checks(clause: str, mi: dict[str, Any]) -> list[dict[str, Any]]:
        def chk(name: str, ok: bool, want: str) -> dict[str, Any]:
            return {"check": name, "clause": clause, "result": "pass" if ok else "fail",
                    "detail": f"needs {want}; ad has {mi['kind']} ({mi['n']} file(s))"}

        if _NO_MEDIA.search(clause):
            return [chk("media_kind", mi["n"] == 0, "no attached media")]
        if _TEXT_KIND.search(clause):
            return [chk("media_kind", mi["n"] == 0, "a text-only creative")]
        out = []
        if _ONE_IMAGE.search(clause):
            out.append(chk("media_count", mi["kind"] == "image", "exactly one image"))
        if _GALLERY.search(clause):
            out.append(chk("media_count", mi["kind"] == "gallery", "a multi-image gallery"))
        if not out:
            video, image = bool(_VIDEO_KIND.search(clause)), bool(_IMAGE_KIND.search(clause))
            if video and not image:
                out.append(chk("media_kind", mi["kind"] == "video", "a video"))
            elif image and not video:
                out.append(chk("media_kind", mi["kind"] in ("image", "gallery"), "an image"))
        return out

    @staticmethod
    def _quote_checks(clause: str, ad: Row) -> tuple[list[dict[str, Any]], bool]:
        """(checks, all_required_quotes_in_copy)."""
        copy = (ad.get("ad_copy") or "").lower()
        out, all_found = [], True
        for m in _QUOTED.finditer(clause):
            if _NEGATED_QUOTE.search(clause[:m.start()]):
                continue
            phrase = m.group(1).strip()
            found = phrase.lower() in copy
            all_found &= found
            if found or _COPY_LOCUS.search(clause):
                out.append({"check": "quoted_phrase", "clause": clause,
                            "result": "pass" if found else "fail",
                            "detail": f"copy {'contains' if found else 'lacks'} {phrase!r}"})
        return out, all_found

    # ----------------------------------------------------------- verdict
    def verdict(self, ad: Row, requirement: Requirement) -> CreativeVerdict:
        mi = media_info(ad)
        checks: list[dict[str, Any]] = []
        pending: list[dict[str, str]] = []
        for clause in requirement.sentences:
            if _PERMISSION.search(clause):
                continue
            cl_checks = self._cta_checks(clause, ad) + self._media_checks(clause, mi)
            q_checks, quotes_ok = self._quote_checks(clause, ad)
            cl_checks += q_checks
            checks += cl_checks
            if any(c["result"] == "fail" for c in cl_checks):
                continue
            # What the checks did not cover: strip the matched CTA / media
            # words, then see whether anything visual is still demanded.
            rest = _QUOTED.sub(" ", clause)
            if self._cta_rx is not None:
                rest = self._cta_rx.sub(" ", rest)
            if any(c["check"] in ("media_kind", "media_count") for c in cl_checks):
                for rx in (_NO_MEDIA, _TEXT_KIND, _ONE_IMAGE, _GALLERY):
                    rest = rx.sub(" ", rest)
                rest = _VIDEO_KIND.sub(" ", _IMAGE_KIND.sub(" ", rest))
                rest = re.sub(r"\b(image|images|tile|gallery)\b", " ", rest, flags=re.I)
            quote_passed = any(c["check"] == "quoted_phrase" for c in cl_checks)
            settled = (bool(cl_checks) and quotes_ok and not _VISUAL.search(rest)
                       and not (_COPY_LOCUS.search(rest) and not quote_passed))
            if settled:
                continue
            pending.append({"clause": clause, "kind": _pending_kind(clause)})

        failed = [c for c in checks if c["result"] == "fail"]
        if failed:
            present = NO
            reason = "catalog check failed: " + "; ".join(
                dict.fromkeys(c["detail"] for c in failed))
        elif pending:
            present = UNCLEAR
            kinds = sorted({p["kind"] for p in pending})
            what = " and ".join({"visual": "visual check", "text": "copy interpretation"}[k]
                                for k in kinds)
            reason = f"{what} pending: " + " | ".join(p["clause"] for p in pending)
        else:
            present = YES
            reason = "every clause verified from the ad catalog: " + "; ".join(
                dict.fromkeys(c["detail"] for c in checks))
        return CreativeVerdict(ad["ad_id"], requirement, present, checks, pending, NAME, reason)
