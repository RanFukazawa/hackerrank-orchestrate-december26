# Interpretation conflicts: review decisions

Read by `agent/readings.py` (`--interpret llm`, architecture §2.6.1). A validated LLM reading of a limit reason, measurement definition or audit text is used by the core only when it agrees with the regex reading on the fields the core uses, or when its conflict is listed here. An unlisted conflict keeps the regex reading, and the case trace says so (`readings.lookups[].why`).

Conflicts to review are listed in `code/evaluation/interpret_conflicts.md` (written by every `--llm interpret` run).

Rules for a row:

- `item_id` is the text's ID from the conflicts report (`l_…` limit, `d_…` definition, `a_…` audit). A decision applies to that text wherever it appears, never to one case; a row that names a case ID is rejected.
- `decision` is one of:
  - `prompt fixed`: the prompt was corrected (and its `PROMPT_VERSION` bumped), and the new cached reading is right;
  - `regex error`: the LLM reading is right and the regex baseline is wrong.
- A conflict where the regex is right is not listed: fix the prompt and re-read the text, or leave it unlisted so the regex reading stays.

| item_id | kind | decision | note |
|---|---|---|---|
