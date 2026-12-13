"""Day-by-day call plan under the daily cap (architecture §6.1, R45).

Stages run in order per model; a stage may span days. Each model has its own
daily cap (free-tier RPD is per model). ``not_before`` holds a stage until a
stage of another model has finished (the judge waits for the writer).
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from . import config


@dataclass
class PlannedStage:
    model: str
    stage: str
    calls: int
    status: str = "built"           # built | planned (phase 6-7) | optional
    after: str | None = None        # stage name that must finish first (any model)


def sample_stage_calls(n_samples: int, per_call: int = 5, tools_turns: int = 3,
                       revision_rate: float = 0.3, scored: int = 500,
                       scored_per_call: int = 25) -> dict[str, int]:
    """Planned calls of the sample-only stages (phases 6-7)."""
    batches = math.ceil(n_samples / per_call)
    return {"planner_oneshot": batches,
            "planner_revision": math.ceil(math.ceil(n_samples * revision_rate) / per_call),
            "writer_samples": batches,
            "planner_tools": batches * tools_turns,
            "judge_samples": batches,
            "writer_scored": math.ceil(scored / scored_per_call)}


def day_plan(stages: list[PlannedStage], cap: int = config.DAILY_CAP,
             used_today: dict[str, int] | None = None,
             reserve: int = config.REQUEUE_RESERVE) -> list[dict[str, dict[str, int]]]:
    """Returns ``days[i] = {model: {stage: calls}}``; day 0 is today. At most
    ``cap - reserve`` calls are planned a day; the reserve is for batches that
    carry re-queued items (the RPD's own spare is outside ``cap``)."""
    used_today = used_today or {}
    days: list[dict[str, dict[str, int]]] = []
    left: dict[tuple[str, int], int] = {}
    finished: dict[str, int] = {}          # stage -> day it finished
    pos = {m: 0 for m in dict.fromkeys(s.model for s in stages)}
    for s in stages:
        start = 0
        if s.after is not None:
            start = finished.get(s.after, 0) + 1 if s.after in finished else 0
        day = max(pos[s.model], start)
        todo = s.calls
        while todo > 0:
            while len(days) <= day:
                days.append({})
            room = left.setdefault((s.model, day), cap - reserve - (
                used_today.get(s.model, 0) if day == 0 else 0))
            take = min(room, todo)
            if take > 0:
                days[day].setdefault(s.model, {})[s.stage] = \
                    days[day].get(s.model, {}).get(s.stage, 0) + take
                left[(s.model, day)] -= take
                todo -= take
            if todo > 0:
                day += 1
        pos[s.model] = day
        finished[s.stage] = day
    return days
