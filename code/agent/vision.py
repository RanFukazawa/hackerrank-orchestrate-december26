"""VLM creative check: media files x requirements -> verdicts (§2.6.2, R38, R45).

**Items.** One item per *creative*: an ad's media file(s) plus its copy and
CTA. Every requirement that applies to that creative in any request (scored or
sample) is grouped under it, each with a requirement ID. A creative is shown
to the model under an opaque label (``creative_<hash>``), never its file name,
because file names are not evidence (R32). One call carries several
creatives, packed under the token target and an inline media byte target.

**Cache unit** = (creative content hash, requirement hash): the creative hash
covers the SHA-256 of each media file, the copy and the CTA. Each verdict is
cached on its own, so re-batching never re-spends a call, and a new
requirement on a known creative sends only that requirement.

**Validation.** Each verdict must name its creative label and requirement IDs.
A verdict that names a label not in the call, or a requirement ID that belongs
to another creative, is rejected (never cached). A requirement left without a
valid verdict goes back to the queue for the next batch with the errors.

**Which pairs go to the model.** Only (ad, requirement) pairs that the catalog
baseline leaves ``unclear``. A ``no`` from the baseline is a failed exact
check on the ``ads`` row (CTA string, media kind or count, quoted copy), so no
model reading can release it.

**Baseline-vs-VLM rule** (:class:`VisionCreativeProvider`):

- baseline ``no`` -> ``no`` (the model is not asked);
- baseline ``unclear`` + VLM verdict -> the VLM verdict, unless the VLM
  answers ``no`` from a source (CTA or copy) whose catalog check the baseline
  *passed*: that is a ``conflict``, the pair stays ``unclear`` (unfunded) and
  the conflict is listed for review;
- baseline ``unclear`` + no cached verdict -> ``unclear`` (R32 B-case policy).

**Token measurement.** The first real VLM batch writes tokens per image and
per video second (from the response's per-modality token counts) to
``code/runs/llm_measured.json``; the dry run and the packer use them from then on.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import struct
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable

from .allocator import allocate_case
from .creative import NO, UNCLEAR, VERDICTS, YES, CreativeVerdict, Requirement
from .creative_baseline import BaselineCreativeProvider
from .llm import config
from .llm.batching import Item, Outcome, StageSpec
from .llm.cache import ItemCache, stable_hash
from .llm.prompting import load_prompt
from .loader import Dataset

Row = dict[str, Any]

STAGE = "vision"
SCHEMA_VERSION = "1"
SOURCES = ("media", "copy", "cta")
EST_OUT_PER_REQ = 120
MAX_CREATIVES_PER_CALL = 10
_TS = re.compile(r"^\d{1,2}:\d{2}\s*[-–]\s*\d{1,2}:\d{2}$")
SLOT_NOT_CONFIRMED = "slot window not confirmed"


def timestamp_end_s(ts: str | None) -> int | None:
    """End second of a "mm:ss-mm:ss" timestamp; None if absent or malformed."""
    if not ts or not _TS.match(str(ts).strip()):
        return None
    end = re.split(r"\s*[-–]\s*", str(ts).strip())[1]
    mm, ss = end.split(":")
    return int(mm) * 60 + int(ss)
MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
        ".mp4": "video/mp4", ".mov": "video/quicktime"}

# baseline check name -> the VLM source it corresponds to (for the conflict rule)
_CHECK_SOURCE = {"cta": "cta", "quoted_phrase": "copy"}


def file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def mp4_duration_s(path: Path) -> float | None:
    """Duration from the ``mvhd`` box (no external tools)."""
    b = path.read_bytes()
    i = b.find(b"mvhd")
    if i < 0:
        return None
    v = b[i + 4]
    if v == 1:
        ts, d = struct.unpack(">IQ", b[i + 24:i + 36])
    else:
        ts, d = struct.unpack(">II", b[i + 16:i + 24])
    return d / ts if ts else None


def media_files(ds: Dataset, ad: Row) -> list[Path]:
    paths = [p.strip() for p in (ad.get("media_path") or "").splitlines() if p.strip()]
    return [ds.media_path(p) for p in paths]


@dataclass
class Creative:
    hash: str
    label: str
    files: list[Path]
    copy: str
    cta: str
    segments: list[str]
    ad_ids: list[str] = field(default_factory=list)
    reqs: dict[str, dict[str, str]] = field(default_factory=dict)   # req id -> {text, unit}

    @property
    def kinds(self) -> list[str]:
        return ["video" if f.suffix.lower() in (".mp4", ".mov") else "image" for f in self.files]

    def video_seconds(self) -> float:
        return sum((mp4_duration_s(f) or 0.0) for f, k in zip(self.files, self.kinds)
                   if k == "video")


def requirement_hash(req: Requirement) -> str:
    return stable_hash(" ".join(req.text.split()))


def unit_hash(creative_hash: str, req_hash: str) -> str:
    return stable_hash(f"{creative_hash}\x1f{req_hash}")


class _Recorder:
    """Wraps the baseline provider and records every (ad, requirement) the
    allocator asks about, with the baseline verdict."""

    def __init__(self, base: BaselineCreativeProvider):
        self.base, self.name = base, base.name
        self.asked: list[tuple[Row, Requirement, CreativeVerdict]] = []

    def verdict(self, ad: Row, requirement: Requirement) -> CreativeVerdict:
        v = self.base.verdict(ad, requirement)
        self.asked.append((ad, requirement, v))
        return v


class CreativeIndex:
    """Creative content hashes (file SHA-256 cached per path)."""

    def __init__(self, ds: Dataset):
        self.ds = ds
        self._sha: dict[Path, str] = {}

    def creative_hash(self, ad: Row) -> str:
        shas = []
        for f in media_files(self.ds, ad):
            if f not in self._sha:
                self._sha[f] = file_sha(f) if f.exists() else "missing:" + f.name
            shas.append(self._sha[f])
        return stable_hash({"files": shas, "copy": " ".join((ad.get("ad_copy") or "").split()),
                            "cta": (ad.get("cta") or "").strip()})

    def unit(self, ad: Row, req: Requirement) -> str:
        return unit_hash(self.creative_hash(ad), requirement_hash(req))


def _segments(ds: Dataset, ad_id: str) -> list[str]:
    dels = [r["delivery_id"] for r in ds.query(
        "delivery_report", "SELECT delivery_id FROM delivery_report WHERE ad_id = ?", [ad_id])]
    if not dels:
        return []
    q = ",".join("?" * len(dels))
    rows = ds.query("video_segment_metrics",
                    f"SELECT DISTINCT segment_start_ms s, segment_end_ms e FROM "
                    f"video_segment_metrics WHERE delivery_id IN ({q}) ORDER BY s, e", dels)
    return [f"{r['s'] / 1000:g}s-{r['e'] / 1000:g}s" for r in rows]


def collect_creatives(ds: Dataset, requests: Iterable | None = None,
                      base: BaselineCreativeProvider | None = None) -> list[Creative]:
    """Every creative with at least one requirement the baseline leaves unclear."""
    rec = _Recorder(base or BaselineCreativeProvider.from_dataset(ds))
    for req in (requests if requests is not None else ds.requests + ds.sample_requests):
        allocate_case(ds, req, rec)
    idx = CreativeIndex(ds)
    out: dict[str, Creative] = {}
    for ad, req, v in rec.asked:
        if v.present != UNCLEAR:
            continue
        ch = idx.creative_hash(ad)
        c = out.get(ch)
        if c is None:
            c = out[ch] = Creative(ch, f"creative_{ch[:8]}", media_files(ds, ad),
                                   " ".join((ad.get("ad_copy") or "").split()),
                                   (ad.get("cta") or "").strip(), _segments(ds, ad["ad_id"]))
        if ad["ad_id"] not in c.ad_ids:
            c.ad_ids.append(ad["ad_id"])
        rh = requirement_hash(req)
        c.reqs.setdefault(f"r_{rh[:8]}", {"text": " ".join(req.text.split()),
                                          "unit": unit_hash(ch, rh)})
    return list(out.values())


# --------------------------------------------------------------------- stage
def prompt_version() -> str:
    return f"{load_prompt('vision', common=False)[0]}|schema/{SCHEMA_VERSION}"


def response_schema() -> dict:
    return {"type": "OBJECT", "required": ["verdicts"], "properties": {"verdicts": {
        "type": "ARRAY", "items": {"type": "OBJECT",
                                   "required": ["file", "requirement_ids", "present", "evidence",
                                                "timestamp", "source"],
                                   "properties": {
                                       "file": {"type": "STRING"},
                                       "requirement_ids": {"type": "ARRAY",
                                                           "items": {"type": "STRING"}},
                                       "present": {"type": "STRING", "enum": list(VERDICTS)},
                                       "evidence": {"type": "STRING"},
                                       "timestamp": {"type": "STRING", "nullable": True},
                                       "source": {"type": "STRING", "enum": list(SOURCES)}}}}}}


def make_items(creatives: list[Creative], est: dict[str, float] | None = None) -> list[Item]:
    est = est or config.media_token_estimates()
    items = []
    for c in creatives:
        n_img = sum(1 for k in c.kinds if k == "image")
        text = c.copy + c.cta + " ".join(r["text"] for r in c.reqs.values())
        est_in = int(n_img * est["image_tokens"] + c.video_seconds() * est["video_tokens_per_s"]
                     + config.estimate_tokens(text) + 60)
        items.append(Item(id=c.label, hash=c.hash, payload=c, est_in=est_in,
                          est_out=EST_OUT_PER_REQ * len(c.reqs),
                          est_bytes=sum(f.stat().st_size for f in c.files if f.exists()),
                          units=tuple(r["unit"] for r in c.reqs.values())))
    return items


def narrow(item: Item, units: tuple[str, ...]) -> Item:
    c: Creative = item.payload
    keep = {k: v for k, v in c.reqs.items() if v["unit"] in units}
    c2 = replace(c, reqs=keep)
    return replace(item, payload=c2, units=tuple(v["unit"] for v in keep.values()),
                   est_out=EST_OUT_PER_REQ * len(keep))


def build_parts(batch: list[Item]) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = [{"text": f"{len(batch)} creatives follow. Return one verdict "
                                            "per requirement ID of each creative."}]
    for it in batch:
        c: Creative = it.payload
        kinds = ", ".join(c.kinds) or "no media file"
        parts.append({"text": f"CREATIVE {c.label} ({len(c.files)} file(s): {kinds})"})
        for f in c.files:
            parts.append({"inlineData": {"mimeType": MIME.get(f.suffix.lower(),
                                                               "application/octet-stream"),
                                         "data": base64.b64encode(f.read_bytes()).decode()}})
        info = {"creative": c.label, "ad_copy": c.copy, "cta": c.cta,
                "video_segment_windows": c.segments or None,
                "requirements": [{"id": k, "text": v["text"]} for k, v in c.reqs.items()]}
        if it.errors:
            info["previous_errors"] = it.errors
        parts.append({"text": json.dumps(info, ensure_ascii=False)})
    return parts


def parse(data: Any, batch: list[Item]) -> dict[str, Outcome]:
    out = {b.id: Outcome() for b in batch}
    by_label = {b.id: b.payload for b in batch}
    owner = {rid: b.id for b in batch for rid in b.payload.reqs}
    rows = data.get("verdicts") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        for o in out.values():
            o.errors.append("response has no verdicts list")
        return out
    got: dict[tuple[str, str], dict] = {}
    bad: set[tuple[str, str]] = set()
    for v in rows:
        v = v or {}
        label, rids = v.get("file"), v.get("requirement_ids") or []
        if label not in by_label:
            for rid in rids:
                if rid in owner:
                    out[owner[rid]].errors.append(
                        f"verdict for {rid} named file {label!r}, which is not its creative "
                        f"({owner[rid]}); rejected")
            continue
        if v.get("present") not in VERDICTS or v.get("source") not in SOURCES:
            out[label].errors.append(f"verdict for {rids} has an invalid present/source")
            continue
        ts = v.get("timestamp")
        if ts and not _TS.match(str(ts).strip()):
            out[label].errors.append(f"timestamp {ts!r} is not mm:ss-mm:ss")
            continue
        for rid in rids:
            if rid not in by_label[label].reqs:
                where = f" (it belongs to {owner[rid]})" if rid in owner else ""
                out[label].errors.append(
                    f"verdict names {label} with requirement {rid!r}, which is not one of its "
                    f"requirements{where}; rejected")
                if rid in owner:
                    out[owner[rid]].errors.append(
                        f"requirement {rid} was answered under the wrong file {label}; rejected")
                continue
            key = (label, rid)
            rec = {"file": label, "requirement_id": rid, "present": v["present"],
                   "evidence": (v.get("evidence") or "").strip(), "timestamp": ts or None,
                   "source": v["source"]}
            if key in got and (got[key]["present"], got[key]["source"]) != (rec["present"],
                                                                          rec["source"]):
                bad.add(key)
                out[label].errors.append(f"requirement {rid} got two different verdicts")
            got.setdefault(key, rec)
    for (label, rid), rec in got.items():
        if (label, rid) in bad:
            continue
        out[label].values[by_label[label].reqs[rid]["unit"]] = rec
    for b in batch:
        for rid in b.payload.reqs:
            if (b.id, rid) not in got:
                out[b.id].errors.append(f"no verdict for requirement {rid}")
    return out


def measure_tokens(resp_usage: dict[str, Any], batch: list[Item],
                   path: Path = config.MEASURED_FILE) -> dict[str, Any] | None:
    """Tokens per image and per video second from one real batch (first batch
    with that media kind wins; later batches do not overwrite it)."""
    mod = resp_usage.get("by_modality") or {}
    n_img = sum(k == "image" for it in batch for k in it.payload.kinds)
    vid_s = sum(it.payload.video_seconds() for it in batch)
    cur = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    changed = False
    if n_img and mod.get("IMAGE") and not cur.get("image_tokens"):
        cur["image_tokens"] = round(mod["IMAGE"] / n_img, 1)
        cur["image_basis"] = {"images": n_img, "IMAGE_tokens": mod["IMAGE"]}
        changed = True
    if vid_s and (mod.get("VIDEO") or mod.get("AUDIO")) and not cur.get("video_tokens_per_s"):
        cur["video_tokens_per_s"] = round((mod.get("VIDEO", 0) + mod.get("AUDIO", 0)) / vid_s, 1)
        cur["video_basis"] = {"seconds": round(vid_s, 1), "VIDEO_tokens": mod.get("VIDEO", 0),
                              "AUDIO_tokens": mod.get("AUDIO", 0)}
        changed = True
    if changed:
        cur["media_resolution"] = config.MEDIA_RESOLUTION
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cur, indent=1) + "\n", encoding="utf-8")
        return cur
    return None


def stage_spec(measured_file: Path = config.MEASURED_FILE) -> StageSpec:
    _, system = load_prompt("vision", common=False)
    return StageSpec(
        name=STAGE, prompt_version=prompt_version(), system=system,
        response_schema=response_schema(), build_parts=build_parts, parse=parse,
        max_items=MAX_CREATIVES_PER_CALL, byte_target=config.BATCH_MEDIA_BYTES,
        overhead_tokens=config.estimate_tokens(system) + 400, media=True, narrow=narrow,
        on_response=lambda usage, batch: measure_tokens(usage, batch, measured_file))


# --------------------------------------------------------------------- provider
class VisionCreativeProvider:
    """Catalog baseline first; the cached VLM verdict decides what it leaves unclear."""

    name = "vlm+catalog"

    def __init__(self, ds: Dataset, base: BaselineCreativeProvider | None = None,
                 cache: ItemCache | None = None, model: str = config.MODEL_ID,
                 lookup: Callable[[str], dict | None] | None = None):
        self.base = base or BaselineCreativeProvider.from_dataset(ds)
        self.index = CreativeIndex(ds)
        cache = cache or ItemCache()
        version = prompt_version()
        self.lookup = lookup or (lambda u: (lambda h: h["value"] if h else None)(
            cache.get(STAGE, model, version, u)))
        self.conflicts: list[dict[str, Any]] = []

    def verdict(self, ad: Row, requirement: Requirement) -> CreativeVerdict:
        b = self.base.verdict(ad, requirement)
        if b.present != UNCLEAR:
            return b
        v = self.lookup(self.index.unit(ad, requirement))
        if v is None:
            b.reason = (b.reason + "; " if b.reason else "") + "VLM verdict not cached"
            return b
        vlm_check = {"check": "vlm", "result": v["present"], "source": v["source"],
                     "detail": v["evidence"], "timestamp": v.get("timestamp")}
        passed_sources = {_CHECK_SOURCE.get(c.get("check")) for c in b.checks
                          if c.get("result") == "pass"}
        if v["present"] == NO and v["source"] in passed_sources:
            c = {"ad_id": ad.get("ad_id"), "requirement": requirement.text,
                 "vlm": v, "baseline_passed": v["source"]}
            self.conflicts.append(c)
            return CreativeVerdict(ad.get("ad_id"), requirement, UNCLEAR, b.checks + [vlm_check],
                                   b.pending, self.name,
                                   f"conflict: VLM says no from {v['source']}, the catalog "
                                   f"check on {v['source']} passed; left unclear for review")
        slot = requirement.max_video_seconds
        if v["present"] == YES and slot is not None:
            end = timestamp_end_s(v.get("timestamp"))
            vlm_check["slot_max_s"], vlm_check["timestamp_end_s"] = slot, end
            if end is None or end > slot:
                why = ("no timestamp" if end is None
                       else f"the timestamp ends at {end}s, after the {slot}s slot")
                return CreativeVerdict(ad.get("ad_id"), requirement, UNCLEAR,
                                       b.checks + [vlm_check], b.pending, self.name,
                                       f"{SLOT_NOT_CONFIRMED}: VLM yes but {why}")
        return CreativeVerdict(ad.get("ad_id"), requirement, v["present"],
                               b.checks + [vlm_check], [] if v["present"] != UNCLEAR else b.pending,
                               self.name, f"VLM: {v['evidence']}"[:300])
