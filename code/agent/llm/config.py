"""Model configuration and free-tier limits (architecture §3.1, R45). No secrets.

Free tier for ``gemini-3.8-flash`` on this project: 5 RPM, 250,000 TPM,
20 RPD. The daily counter stops at ``DAILY_CAP`` (18), keeping 2 calls spare
for a manual check or a retry the next morning. RPD resets at midnight
America/Los_Angeles.
"""
from __future__ import annotations

import json
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parents[2]
REPO_ROOT = CODE_DIR.parent
RUNS_DIR = CODE_DIR / "runs"

# -- models -----------------------------------------------------------------
MODEL_ID = "gemini-3.8-flash"            # pinned; never a -latest or -preview alias
# The second model (comparison runs of stages 1-2 and the judge). It has its own
# free-tier quota. Set after listing the models available to the key.
COMPARISON_MODEL_ID: str | None = None
API_BASE = "https://generativelanguage.googleapis.com/v1beta"
TEMPERATURE = 0
THINKING_LEVEL = "low"
MAX_OUTPUT_TOKENS = 32_768
MEDIA_RESOLUTION = "MEDIA_RESOLUTION_LOW"
HTTP_TIMEOUT_S = 300

# -- free-tier limits ---------------------------------------------------------
RPM = 5
TPM = 250_000
RPD = 20
DAILY_CAP = 18                            # real calls per model per day (2 spare)
REQUEUE_RESERVE = 2                       # of the 18: planned stages use <= 16, 2 carry requeued items
QUOTA_TZ = "America/Los_Angeles"
BACKOFF_429_S = 30                        # one backoff, then give up (a retry still counts)

# -- files (all under code/runs/, git-ignored) ----------------------------------
QUOTA_FILE = RUNS_DIR / "llm_quota.json"
CACHE_DIR = RUNS_DIR / "llm_cache"
LEDGER_FILE = RUNS_DIR / "llm_usage.jsonl"
QUEUE_FILE = RUNS_DIR / "llm_queue.json"          # items waiting after a failed validation
MEASURED_FILE = RUNS_DIR / "llm_measured.json"    # tokens per image / per video second

# -- batching -------------------------------------------------------------------
BATCH_INPUT_TOKENS = 60_000               # packer target per call (estimated input)
BATCH_OUTPUT_TOKENS = 16_000              # packer target per call (estimated output; half the 32,768 cap, thinking included)
BATCH_MEDIA_BYTES = 14_000_000            # raw media per call (inline, base64 adds 1/3)
MAX_ATTEMPTS = 2                          # first try + one try in a later batch

# -- token estimates (dry run, packer) ----------------------------------------------
CHARS_PER_TOKEN = 4
# Planning values until the first real VLM batch measures them (MEASURED_FILE).
IMAGE_TOKENS_EST = 1_100
VIDEO_TOKENS_PER_S_EST = 300


def media_token_estimates(path: Path = MEASURED_FILE) -> dict[str, float]:
    """Tokens per image and per video second: measured if a real VLM batch ran,
    otherwise the planning values above."""
    est = {"image_tokens": float(IMAGE_TOKENS_EST),
           "video_tokens_per_s": float(VIDEO_TOKENS_PER_S_EST), "measured": False}
    if path.exists():
        m = json.loads(path.read_text(encoding="utf-8"))
        for k in ("image_tokens", "video_tokens_per_s"):
            if m.get(k):
                est[k] = float(m[k])
                est["measured"] = True
    return est


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // CHARS_PER_TOKEN + 1)
