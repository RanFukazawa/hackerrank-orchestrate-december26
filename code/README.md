# Campaign budget agent

The deterministic core plus a batched Gemini layer that reads the questions, limit reasons, outcome definitions, audit texts and creatives. The design is in `docs/architecture.md`. This README covers setup and how to run it; the explanation of the evaluator, comparison use and costs comes with phase 7.

## Setup

1. Extract `code.zip` into a folder named `code/` at the repository root, next to the kickoff `dataset/`:

   ```text
   <repo>/
   ├── dataset/        # kickoff inputs, unchanged
   └── code/           # the contents of code.zip
   ```

   The files sit at the root of `code.zip`, without a `code/` prefix. The agent finds `dataset/` and writes `output.csv` relative to the parent of `code/`.
2. Python 3.11 or newer. Standard library only (`requirements.txt` lists nothing to install).
3. Model stages only: set `GEMINI_API_KEY` in the environment or in a repo-root `.env` (see `.env.example`). `--llm off` needs no key.

## Run

From the repository root:

```bash
python3 code/main.py --llm off          # deterministic run: output.csv at the repo root, no model calls
python3 code/main.py --llm interpret    # scored path: cached readings + VLM verdicts (fills caches first)
python3 code/main.py --dry-run          # planned model calls per stage and day; makes no call
python3 -m unittest discover -s code/tests -t code
python3 code/evaluation/regression.py   # 37-sample regression
```

Model caches live in `code/runs/`, which is not shipped in `code.zip`. A fresh `--llm interpret` run therefore makes the model calls again, within the free-tier daily cap (`--resume` continues the next day). Per-case traces of the scored run are in `traces/`.
