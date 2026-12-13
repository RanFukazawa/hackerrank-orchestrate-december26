"""Versioned prompt files in ``agent/llm/prompts/`` (§2.6). The first line of
each file is ``PROMPT_VERSION: <name>/<n>``; the version, not the text, goes
into cache keys, so a prompt edit re-spends calls only when the version is
bumped on purpose."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

PROMPT_DIR = Path(__file__).resolve().parent / "prompts"


@lru_cache(maxsize=None)
def load_prompt(name: str, common: bool = True) -> tuple[str, str]:
    """(version, system text) for ``prompts/<name>.md``."""
    lines = (PROMPT_DIR / f"{name}.md").read_text(encoding="utf-8").splitlines()
    if not lines or not lines[0].startswith("PROMPT_VERSION:"):
        raise ValueError(f"{name}.md must start with 'PROMPT_VERSION: ...'")
    version = lines[0].split(":", 1)[1].strip()
    body = "\n".join(lines[1:]).strip()
    if common:
        body += "\n\n" + (PROMPT_DIR / "_common.md").read_text(encoding="utf-8").strip()
    return version, body
