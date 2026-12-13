"""Entry point: ``python3 code/main.py --llm off|interpret``.

Writes
- ``output.csv`` at the repository root (the 500 scored requests),
- ``code/runs/sample_output.csv`` (the 37 worked samples, for the regression),
  (with ``--cases``, both go to ``code/runs/subset_*.csv`` instead),
- one trace per case: ``code/traces/<case_id>.json`` (scored) and
  ``code/runs/traces/<case_id>.json`` (samples).

Modes:
- ``--llm off``: reference fill, catalog-only creative check, template text.
- ``--llm interpret`` (R45): fills the static model caches (interpretation
  layer, then the VLM check), only for items still uncached, and stops cleanly
  at the daily cap. Once every stage is complete it writes the outputs from
  the cached readings and verdicts: the fill with validated extra rules, the
  VLM-backed creative check, template text. ``--resume`` the next day continues
  the queue (items that failed validation keep their attempts and errors).
- ``--interpret llm|regex`` (default ``llm`` with ``--llm interpret``, ``regex``
  with ``--llm off``): which reading of each limit reason, measurement
  definition and audit text the core uses. ``llm`` takes the cached, validated
  LLM reading where it agrees with the regex or its conflict is listed in
  ``code/docs/interpret_review.md``; otherwise the regex reading. ``--llm off
  --interpret llm`` reads the caches only (no call): the reference fill on the
  LLM readings. Each trace records which reading was used (``readings``).
- ``--list-models`` prints the models the key can use (a metadata request, not
  a generation call; it does not use the daily counter).
- ``--dry-run`` prints the planned batches, estimated tokens per batch, the
  calls per stage and the day-by-day plan, and makes no call.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(CODE_DIR))

from agent.creative_baseline import BaselineCreativeProvider  # noqa: E402
from agent.loader import REPO_ROOT, Dataset  # noqa: E402
from agent.pipeline import MODE_INTERPRET, MODE_OFF, run_case  # noqa: E402
from agent.writer import write_csv, write_json  # noqa: E402

STAGE_CHOICES = ("question", "limit", "definition", "audit", "vision")
INTERPRET_REPORT = CODE_DIR / "evaluation" / "interpret_conflicts.md"
APPLIED_RULES_REPORT = CODE_DIR / "evaluation" / "applied_rules.md"


def write_applied_rules(ds: Dataset, outputs) -> None:
    """evaluation/applied_rules.md: each question rule the verifier applied or
    refused, with its allocation change vs the reference fill and vs --llm off
    (the listed cases re-run with the catalog check and regex readings)."""
    from agent import readings
    from evaluation.applied_rules import report_md
    base = BaselineCreativeProvider.from_dataset(ds)
    off = {}
    for o in outputs:
        if o.verified.rules_applied or o.verified.rules_refused:
            r = run_case(ds, o.allocation.request, base, mode=MODE_OFF,
                         readings_source=readings.RegexReadings())
            off[o.row["case_id"]] = {(a["ad_id"], a["scope_id"]): a["amount"]
                                     for a in r.verified.allocations}
    APPLIED_RULES_REPORT.write_text(report_md(outputs, off), encoding="utf-8")


def run(ds: Dataset, requests, out_csv: Path, trace_dir: Path | None, run_id: str,
        provider=None, mode: str = MODE_OFF, table=None, readings_source=None) -> list:
    provider = provider or BaselineCreativeProvider.from_dataset(ds)
    outputs = []
    for req in requests:
        rules, interp = None, None
        if table is not None:
            rules = table.extra_rules_for(req.question)
            e = table.entry("question", req.question)
            interp = None if e is None else {"question": {
                k: e[k] for k in ("item_id", "used", "agree", "conflict", "diffs",
                                  "fallback_reason")}, "extra_rules": rules}
        outputs.append(run_case(ds, req, provider, run_id=run_id, mode=mode,
                                extra_rules=rules, interpretation=interp,
                                readings_source=readings_source))
    write_csv(out_csv, [o.row for o in outputs])
    if trace_dir is not None:
        for o in outputs:
            write_json(trace_dir / f"{o.row['case_id']}.json", o.trace)
    return outputs


# --------------------------------------------------------------------- model stages
def build_stages(ds: Dataset, which=STAGE_CHOICES):
    """[(spec, items)] for the static stages, in run order."""
    from agent import vision
    from agent.interpret import layer
    out = []
    texts = layer.collect_texts(ds) if set(which) - {"vision"} else {}
    for kind in ("question", "limit", "definition", "audit"):
        if kind in which:
            out.append((layer.stage_spec(kind), layer.make_items(texts[kind])))
    if "vision" in which:
        out.append((vision.stage_spec(), vision.make_items(vision.collect_creatives(ds))))
    return out


def dry_run(ds: Dataset, args) -> int:
    from agent.llm import config
    from agent.llm.batching import pack
    from agent.llm.cache import ItemCache
    from agent.llm.plan import PlannedStage, day_plan, sample_stage_calls
    from agent.llm.quota import DailyQuota

    cache = ItemCache()
    model, model_b = args.model, config.COMPARISON_MODEL_ID or "model-B (not set yet)"
    est = config.media_token_estimates()
    print(f"DRY RUN: no model calls. model={model}, daily cap={args.daily_cap} "
          f"(free tier: {config.RPM} RPM, {config.TPM:,} TPM, {config.RPD} RPD), "
          f"targets: {config.BATCH_INPUT_TOKENS:,} input / {config.BATCH_OUTPUT_TOKENS:,} output "
          f"tokens, {config.BATCH_MEDIA_BYTES / 1e6:.0f} MB media per call")
    print(f"media token estimates ({'measured' if est['measured'] else 'planning values'}): "
          f"{est['image_tokens']:.0f} per image, {est['video_tokens_per_s']:.0f} per video second")
    from agent.llm.batching import plan_stage
    planned, total_calls = [], 0
    for spec, items in build_stages(ds, args.stage or STAGE_CHOICES):
        p = plan_stage(spec, items, cache, model)
        total_calls += p["calls"]
        planned.append(PlannedStage(model, spec.name, p["calls"]))
        print(f"\n[{spec.name}] prompt {p['prompt_version']}: {p['items']} items, "
              f"{p['units']} units, {p['cached_units']} cached -> {p['calls']} call(s)")
        for i, b in enumerate(p["batches"], 1):
            mb = f", {b['media_bytes'] / 1e6:.1f} MB media" if b["media_bytes"] else ""
            print(f"  batch {i}: {b['items']} items / {b['units']} units, "
                  f"~{b['est_input_tokens']:,} in + ~{b['est_output_tokens']:,} out tokens{mb}")
    print(f"\nstatic stages on {model}: {total_calls} call(s); items that fail validation "
          f"ride in later batches, and {config.REQUEUE_RESERVE} of the {args.daily_cap} daily "
          "calls are kept for batches that carry them")

    # Sample-only stages (phases 6-7): 5 cases per call, no two cases of one campaign.
    from agent.llm.batching import Item, StageSpec
    probe = StageSpec("probe", "", "", {}, lambda b: [], lambda d, b: {}, max_items=5,
                      input_target=10**9, output_target=10**9)
    sample_batches = pack([Item(r.case_id, r.case_id, None, 1, 1, group=r.campaign_id)
                           for r in ds.sample_requests], probe)
    sc = sample_stage_calls(len(ds.sample_requests))
    sc["planner_oneshot"] = sc["writer_samples"] = sc["judge_samples"] = len(sample_batches)
    sc["planner_tools"] = 3 * len(sample_batches)
    print(f"\nsample-only stages (phases 6-7, not built yet): {len(ds.sample_requests)} samples "
          f"-> {len(sample_batches)} batches of <= 5 cases, no two cases of one campaign")
    for k, v in sc.items():
        print(f"  {k}: {v} call(s)")
    if args.stage is None:
        static_names = [p.stage for p in planned]
        planned += [PlannedStage(model, "planner_oneshot", sc["planner_oneshot"], "planned"),
                    PlannedStage(model, "planner_revision", sc["planner_revision"], "planned"),
                    PlannedStage(model, "writer_samples", sc["writer_samples"], "planned"),
                    PlannedStage(model, "planner_tools", sc["planner_tools"], "planned"),
                    PlannedStage(model, "writer_scored", sc["writer_scored"], "optional")]
        planned += [PlannedStage(model_b, f"{n} (comparison)", p.calls, "planned")
                    for n, p in zip(static_names, planned)]
        planned.append(PlannedStage(model_b, "judge_samples", sc["judge_samples"], "planned",
                                    after="writer_samples"))
    q = DailyQuota(cap=args.daily_cap)
    used = {m: q.used(m) for m in {p.model for p in planned}}
    days = day_plan(planned, args.daily_cap, used)
    print(f"\nday-by-day plan (cap {args.daily_cap}/model/day; used today: "
          + ", ".join(f"{m}={u}" for m, u in used.items()) + "):")
    for i, d in enumerate(days, 1):
        cells = []
        for m, st in d.items():
            cells.append(f"{m}: " + ", ".join(f"{s} {n}" for s, n in st.items())
                         + f" (= {sum(st.values())})")
        print(f"  day {i}: " + " | ".join(cells))
    return 0


def run_model_stages(ds: Dataset, args) -> tuple[bool, dict]:
    """Fill the caches. Returns (complete, {stage: summary})."""
    from agent.llm import config
    from agent.llm.batching import run_stage
    from agent.llm.cache import ItemCache
    from agent.llm.client import GeminiClient, load_api_key
    from agent.llm.ledger import UsageLedger
    from agent.llm.quota import DailyQuota

    client = GeminiClient(load_api_key(), model=args.model, quota=DailyQuota(cap=args.daily_cap))
    cache, ledger = ItemCache(), UsageLedger(run_id=args.run_id)
    budget = args.max_calls
    results, complete, fallback = {}, True, {}
    print(f"{args.model}: {client.quota.used(args.model)}/{args.daily_cap} calls used today "
          f"({config.QUOTA_TZ})")
    for spec, items in build_stages(ds, args.stage or STAGE_CHOICES):
        if budget is not None and budget <= 0:
            complete = False
            results[spec.name] = {"stopped": "max_calls", "pending": "not started"}
            continue
        res = run_stage(spec, items, client, cache, ledger, max_calls=budget,
                        resume=args.resume, log=print)
        fallback.update(res.fallback)
        if budget is not None:
            budget -= res.calls
        results[spec.name] = res.summary()
        print(f"[{spec.name}] {res.cached_units} cached + {res.fresh_units} new units, "
              f"{res.calls} call(s), {len(res.fallback)} fallback, {len(res.pending)} pending"
              + (f"; stopped: {res.stopped} ({res.stop_detail})" if res.stopped else ""))
        if not res.complete:
            complete = False
        if res.stopped in ("daily_cap", "rate_limited", "error"):
            break
    print("usage by stage: " + json.dumps(ledger.summary()))
    # Outputs need every stage's cache, not only the stages run now (no call here).
    from agent.llm.batching import pending_items
    rest = [x for x in STAGE_CHOICES if x not in (args.stage or STAGE_CHOICES)]
    for spec, items in build_stages(ds, rest):
        left = pending_items(spec, items, cache, args.model)
        if left:
            complete = False
            results[spec.name] = {"stopped": "not selected", "pending": len(left)}
            print(f"[{spec.name}] not selected: {len(left)} item(s) still uncached")
    return complete, {"results": results, "fallback": fallback}


def main(argv=None) -> int:
    from agent.llm import config
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--llm", choices=["off", "interpret", "full"], default="off")
    ap.add_argument("--cases", nargs="*", help="only these case IDs (scored or sample)")
    ap.add_argument("--no-traces", action="store_true")
    ap.add_argument("--dataset", type=Path, default=REPO_ROOT / "dataset")
    ap.add_argument("--dry-run", action="store_true",
                    help="print planned batches, tokens and calls; make no call")
    ap.add_argument("--resume", action="store_true",
                    help="continue the saved queue (attempts and validation errors)")
    ap.add_argument("--stage", nargs="*", choices=STAGE_CHOICES,
                    help="only these static stages (default: all, in order)")
    ap.add_argument("--max-calls", type=int, default=None,
                    help="stop after this many real calls (e.g. 1 for an approved batch)")
    ap.add_argument("--daily-cap", type=int, default=config.DAILY_CAP)
    ap.add_argument("--model", default=config.MODEL_ID)
    ap.add_argument("--interpret", choices=["llm", "regex"], default=None,
                    help="readings the core uses (default: llm with --llm interpret, "
                         "regex with --llm off)")
    ap.add_argument("--list-models", action="store_true",
                    help="list the models the key can use and exit (no generation call)")
    args = ap.parse_args(argv)
    if args.list_models:
        from agent.llm.client import list_models, load_api_key
        key = load_api_key()
        if not key:
            print("no GEMINI_API_KEY in the environment or .env")
            return 2
        for m in list_models(key):
            print(f"{m['name']}\t{m['display_name']}\tin={m['input_token_limit']}"
                  f"\tout={m['output_token_limit']}")
        return 0
    if args.interpret is None:
        args.interpret = "llm" if args.llm == "interpret" else "regex"
    if args.llm == "full":
        ap.error("--llm full (planner and writer) is phase 6-7; use --llm off or interpret")

    args.run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + f"-llm-{args.llm}"
    t0 = time.time()
    with Dataset(args.dataset) as ds:
        if args.dry_run:
            return dry_run(ds, args)
        from agent import readings
        provider, table, mode = None, None, MODE_OFF
        source = readings.RegexReadings()
        if args.llm == "off" and args.interpret == "llm":
            from agent.interpret.layer import InterpretationTable
            source = readings.TableReadings(InterpretationTable.build(ds, model=args.model))
        if args.llm == "interpret":
            from agent.interpret.layer import InterpretationTable
            from agent.llm.client import LLMError
            from agent.vision import VisionCreativeProvider
            try:
                complete, info = run_model_stages(ds, args)
            except LLMError as e:          # e.g. no key
                print(f"stopped: {e}")
                return 2
            table = InterpretationTable.build(ds, model=args.model, fallback=info["fallback"],
                                              use_llm=args.interpret == "llm")
            table.save(CODE_DIR / "runs" / "interpretation.json")
            INTERPRET_REPORT.write_text(table.report_md(), encoding="utf-8")
            print("interpretation: " + json.dumps(table.stats()))
            if not complete:
                print("caches not complete: outputs not written. Rerun with --resume "
                      "(after midnight America/Los_Angeles if the daily cap was reached).")
                return 0
            provider, mode = VisionCreativeProvider(ds, model=args.model), MODE_INTERPRET
            source = (readings.TableReadings(table) if args.interpret == "llm"
                      else readings.RegexReadings())

        scored, samples = ds.requests, ds.sample_requests
        if args.cases:
            want = set(args.cases)
            scored = [r for r in scored if r.case_id in want]
            samples = [r for r in samples if r.case_id in want]
        traces = not args.no_traces
        # A subset run never overwrites the submission file or the full sample run.
        scored_csv = (CODE_DIR / "runs" / "subset_output.csv") if args.cases \
            else REPO_ROOT / "output.csv"
        sample_csv = CODE_DIR / "runs" / ("subset_sample_output.csv" if args.cases
                                          else "sample_output.csv")
        out = run(ds, scored, scored_csv, CODE_DIR / "traces" if traces else None,
                  args.run_id, provider, mode, table, source)
        smp = run(ds, samples, sample_csv, CODE_DIR / "runs" / "traces" if traces else None,
                  args.run_id, provider, mode, table, source)
        if mode == MODE_INTERPRET and not args.cases:
            write_applied_rules(ds, out)
    print(f"readings: --interpret {args.interpret} ({source.name})")
    print(f"run {args.run_id}: {len(out)} scored rows -> {scored_csv}; "
          f"{len(smp)} sample rows -> {sample_csv}; {time.time() - t0:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
