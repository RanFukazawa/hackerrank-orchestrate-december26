"""Question-text extraction: facts read from the request wording itself.

Type-agnostic: nothing here imports ``rules`` or needs the question type, so
the core can call it for every request (the sample questions classify to
type None). Later phases add minimum-outcome rules, block quotes and test
prices here.
"""
from __future__ import annotations

import re

_DELIVERY_ID = re.compile(r"\bdelivery_\d+\b")


def extract_reference_delivery_ids(question: str) -> list[str]:
    """Delivery IDs named in the question text, in order, deduplicated.

    In the scored set only benchmark_validity questions name one (57/57, one
    ID each: "Use delivery_1963 as the reference extract"). Usable for any
    type, so the core never needs the question type to find them.
    """
    return list(dict.fromkeys(_DELIVERY_ID.findall(question)))
