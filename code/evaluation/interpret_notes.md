# Interpretation layer: reviewer findings

Hand-written notes on `interpret_conflicts.md` (generated). These are findings,
not entries in `code/docs/interpret_review.md`: no conflict below is marked
`prompt fixed` or `regex error`, so the core keeps the regex reading for all of
them (`--interpret llm`). Item IDs are hashes of the text, not case IDs.

## interpret_limit (gemini-3.8-flash, interpret_limit/1): 5 conflicts, regex right in all five

| item | text (short) | LLM | regex | finding |
|---|---|---|---|---|
| `l_05556686e9`, `l_15d4d4a39b` | "Media is $23 per arm with no setup charge. ..." (two notes that differ only in a clearance date) | `setup_usd: null` | `setup_usd: 0` | "no setup charge" states a setup of $0. Null loses that, so a test cost would be priced without knowing whether a fee applies. Regex right |
| `l_481128572a` | "Provisional accelerated quote: $19 and 28 available per arm. The audience roster had not been deduplicated when this was quoted." | `per_arm_usd: 19`, `available_per_arm: 28` | none | A provisional quote on an undeduplicated roster is not a per-arm price or a confirmed availability. Regex right to read nothing |
| `l_139f2bf0a9`, `l_c942c5da03` | "Both slots ... Standard costs $28 total, needs 24 ... Accelerated costs $22 total, needs 16 ... has 17 (13) approved unique users per arm ..." | one slot's numbers in the flat fields: `per_arm_usd: 22` (a slot total read as per-arm), `required 16`, `available 17` / `13`, `daily 16`; `no_capacity: true` on the 13 variant | flat fields empty except `review_days: 2` | Two mutually exclusive slots don't fit `LimitReading`, which has no slots field. The LLM had to pick one slot and also turned a slot total into a per-arm price. The regex keeps the flat fields empty; the slot terms come from `limits.parse_reason` (`test_terms.slots`), which the verifier's test-price cross-check reads. Regex right |

Other limit differences (93, not conflicts) are status tags the LLM adds, such
as `approval` and `signed_clearance`, and a creative requirement the regex
reads from "The existing booth cut remains approved for rollout" in the first
two notes. None of them changes a gate or a number.

Follow-ups, not done: if the limit prompt changes (version 2), it should give
`setup_usd: 0` for "no setup charge", leave provisional or unconfirmed quotes
empty, and leave multi-slot notes to the slot parser. A schema with a slots
field would let the LLM read them.

## interpret_question (gemini-3.8-flash, interpret_question/4): A1 encoded as hold_all

"Use at most one and leave the budget unallocated if neither offers positive
net value." (and "leave the money open if neither has positive value"; 10
scored requests). The prompt asks for `require`, `primary.value > 0` (the model
never negates a condition: "leave open unless X" = require X). The model
instead flipped the condition and returned `effect: hold_all`, `field:
primary.value`, `op: <=`, `value: 0`, mostly with `target: all`. The readings
validate (the span holds "positive"; the schema cannot tell `> 0` from its
negation), so they are used as given.

The two encodings agree only if `hold_all` means "the condition holds on every
option". The verifier used to fire `hold_all` when the condition held on *any*
pair it checked, which would hold the whole budget as soon as one option had a
net value of 0 or less. It was harmless because only qualifying pairs were
checked and those all have net > 0 (`net_not_positive` already excludes the
rest). The verifier now checks `hold_all` on every eligible pair (qualifying or
not) and holds only if all of them meet the condition. On the scored run the 10
rules hold nothing (every eligible option is net-positive) and no allocation
changes. Not a prompt fix: the reading is acceptable once `hold_all` is read
as "every".
