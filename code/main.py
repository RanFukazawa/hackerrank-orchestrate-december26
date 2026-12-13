"""Entry point: ``python3 code/main.py --llm off``.

Writes
- ``output.csv`` at the repository root (the 500 scored requests),
- ``code/runs/sample_output.csv`` (the 37 worked samples, for the regression),
  (with ``--cases``, both go to ``code/runs/subset_*.csv`` instead),
- one trace per case: ``code/traces/<case_id>.json`` (scored) and
  ``code/runs/traces/<case_id>.json`` (samples).

Only ``--llm off`` exists so far (phase 4): reference fill, catalog-only
creative check, template text. The model modes arrive in phases 5–6.
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(CODE_DIR))

from agent.creative_baseline import BaselineCreativeProvider  # noqa: E402
from agent.loader import REPO_ROOT, Dataset  # noqa: E402
from agent.pipeline import run_case  # noqa: E402
from agent.writer import write_csv, write_json  # noqa: E402


def run(ds: Dataset, requests, out_csv: Path, trace_dir: Path | None, run_id: str) -> list:
    provider = BaselineCreativeProvider.from_dataset(ds)
    outputs = [run_case(ds, req, provider, run_id=run_id) for req in requests]
    write_csv(out_csv, [o.row for o in outputs])
    if trace_dir is not None:
        for o in outputs:
            write_json(trace_dir / f"{o.row['case_id']}.json", o.trace)
    return outputs


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--llm", choices=["off", "interpret", "full"], default="off")
    ap.add_argument("--cases", nargs="*", help="only these case IDs (scored or sample)")
    ap.add_argument("--no-traces", action="store_true")
    ap.add_argument("--dataset", type=Path, default=REPO_ROOT / "dataset")
    args = ap.parse_args(argv)
    if args.llm != "off":
        ap.error(f"--llm {args.llm} is not built yet (phases 5-6); use --llm off")

    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + f"-llm-{args.llm}"
    t0 = time.time()
    with Dataset(args.dataset) as ds:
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
        out = run(ds, scored, scored_csv, CODE_DIR / "traces" if traces else None, run_id)
        smp = run(ds, samples, sample_csv, CODE_DIR / "runs" / "traces" if traces else None,
                  run_id)
    print(f"run {run_id}: {len(out)} scored rows -> {scored_csv}; "
          f"{len(smp)} sample rows -> {sample_csv}; {time.time() - t0:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
