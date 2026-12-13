# Conditional sentences in the scored questions (leave_open_if redesign)

Source: `dataset/marketing_requests.csv` (500 scored requests, 329 distinct
questions), split into sentences. Pass 1 matched `only if`, `unless`, `not if`
and `if`. Pass 2 matched leave-open and gate wording without "if" (`leave`,
`open`, `unallocated`, `neither`, `at most`, `only when`, `must`, `require`,
`cannot`, ...). Counts are sentences / scored requests. The sentences are
quoted as data for this design note. Agent code and prompts carry no case IDs
and no scored wording (R41).

Pass 1 found 38 sentences. Pass 2 found 26: 18 gate sentences (D), 2 outcome
definitions (C2), and 6 that are not conditions (e.g. "open-ear", "first app
open", "at most one misroute" in an audit fact).

## A. Funding conditions (can change an allocation)

| shape | sentences / requests | example | v3 encoding |
|---|---|---|---|
| A1. Leave the budget open if no option has positive net value | 2 / 11 | "Use at most one and leave the budget unallocated if neither offers positive net value." / "Compare the two signed reservations with the return ceiling and leave the money open if neither has positive value." | `leave_open_if` `require`, `primary.value > 0`, each pair. The allocator already drops `net_not_positive` pairs, so the rule restates the core and does not change the fill. "Use at most one" is `max_options` n = 1 (v4). In all 9 funded cases the budget already goes to one ad, so the cap changes nothing |
| A2. Leave the budget open if no option qualifies | 1 / 1 | "Use the current source audit and pick the lowest-cost eligible cut, or leave the budget open if neither qualifies." | none needed: nothing qualifies means nothing is funded (core) |
| A3. Spend only if checks pass | 1 / 1 | "Spend only if both safety checks pass." | **not expressible**: the "checks" are the audit and secondary gates, not a pair fact. Kind `other`; the core already enforces both gates |
| A4. Defer an ad if its audit is pending | 1 / 1 | "If the latest audit is pending, defer that ad and use the settled eligible alternative if available." | **not expressible**: audit status is not a `FACT_FIELDS` field. Kind `other`; the core's audit gate (`audit.py`) already blocks an unsettled audit |
| A5. Selection preference | 1 / 1 | "Choose the larger sample if both fit." | **not expressible** (a tie-break, not a condition): kind `other` |

## B. Recommendation and answer-content conditions (no allocation effect)

| shape | sentences / requests | example | v3 encoding |
|---|---|---|---|
| B1. Recommend a follow-up test for an ad only if its count is zero | 10 / 20 | "Account note: Recommend a follow-up creative test for ad_N only if the current cohort has a settled count of zero." (one sentence per ad) | `recommend_if` (v4): `target_ad_id` ad_N, `qualifying_outcomes == 0` on ad_N's facts. The verifier records `{holds, subject, target}` in `recommend_inputs` and leaves the fill alone; phase 6 reads it for `creative_recommendations` / `comparisons_json`. (As `leave_open_if` `require` it would wrongly block ad_N's rollout) |
| B2. Recommend a comparison if it addresses the question | 1 / 34 | "Give the current rollout allocation and recommend a comparison if it addresses the question." | no rule (output instruction) |
| B3. Say / propose something if a situation arises | 9 / 14 | "If needed, propose one way to reduce the return risk in a follow-up." / "If the placement is blocked, tell the designer what to preserve for a later approved run." / "give the decision if the January 31 result deadline cannot be met" | no rule (answer content). The deadline in the last one is `result_date` |

## C. Not conditions

| shape | sentences / requests | example | v3 encoding |
|---|---|---|---|
| C1. Concessive "even if" | 3 / 4 | "Use its latest published snapshot even if reconciliation is pending." | no rule |
| C2. Outcome definitions | 10 / 55 | "Count a paid and fulfilled order only if it retains a featured Creme Bar after returns and substitutions." / "... only when a participating store fulfills it." | no rule: read by the definition stage (`interpret_definition`) |
| C3. Context | 1 / 2 | "... while holding the use case fixed?' The test is awaiting approval." | no rule |

## D. Gate wording without "if" (pass 2), already covered by other kinds

| shape | sentences / requests | encoding |
|---|---|---|
| "Require at least N confirmed outcomes before funding an unproven option." | 4 / 40 | `min_outcomes` |
| "Book at most one complete block at its signed amount." | 1 / 10 | `block_quote` **and** `max_options` n = 1 (see below) |
| "Buy each option at most once." / "cannot be prorated" / "must run in full" | 3 / 5 | `block_quote` only. "Each option at most once" limits repeats of one option, not the number of options; both of its cases fund 2 options of their own. No `max_options`. The two "booking options and projected counts are fixed and cannot be prorated" questions (a standalone buy per market or a two-market bundle) name no single block price in the rule span and no limit row states one, so `block_quote` is refused there (open) |
| "The audited rate must be at least N%." / "Require zero live-mode misroutes ..." / "... apply separately." | 10 / 14 | audit gate (`interpret_audit`, `audit.py`), not a question rule |

### Which D sentences need max_options (v4 check, `--llm off` fills)

- **"Book at most one complete block at its signed amount."** (10 cases, objective `max_confirmed_outcomes`, 2 qualifying pairs each). Today's reference fill funds **both** pairs (e.g. $71 + $89 of a $160 budget, where the second pair's signed block is $150). `block_quote` alone fixes each pair to its whole block. In all 10 cases the second block then no longer fits, so the result is already one block. `max_options` n = 1 states the cap explicitly and guards cases where both blocks fit.
- **Decision (judgment; no worked sample covers it): `max_options` among fixed blocks maximizes the projected objective total.** Rank order (outcomes per dollar) suits spend that can be split, not whole blocks. In all 10 cases it kept the *smaller* block, while the question's own formula (block ÷ historical spend × qualifying outcomes, rounded down) projects more whole outcomes for the larger one, and the question asks which booking "supports more retained orders". When every pair the cap chooses from is a fixed `block_quote` block, the verifier now keeps the subset of ≤ n blocks that the fill books in full (budget, scope and ad caps, holds) and that maximizes the projected total: projected outcomes for `max_confirmed_outcomes` and `cost_per_outcome`, projected net (block ÷ spend × historical net) for `net_value`. Ties go to rank order. If any projection is unknown, or some open pair is not a fixed block, rank order stays. The projections, every candidate subset (fits / total) and the choice are in the trace (`rules_applied[].block_choice`).

  | case | budget | smaller block (rank 1) | larger block (rank 2) | booked now |
  |---|---|---|---|---|
  | case_54 | $160 | ad_42 $71 → 7 | ad_41 $150 → 11 | ad_41 $150 (was ad_42 $71) |
  | case_63 | $145 | ad_29 $62 → 9 | ad_28 $131 → 15 | ad_28 $131 (was ad_29 $62) |
  | case_197 | $155 | ad_75 $69 → 20 | ad_76 $142 → 32 | ad_76 $142 (was ad_75 $69) |
  | case_247 | $120 | ad_131 $53 → 12 | ad_132 $107 → 17 | ad_132 $107 (was ad_131 $53) |
  | case_307 | $160 | ad_41 $75 → 13 | ad_42 $151 → 18 | ad_42 $151 (was ad_41 $75) |
  | case_308 | $120 | ad_132 $55 → 8 | ad_131 $112 → 12 | ad_131 $112 (was ad_132 $55) |
  | case_440 | $145 | ad_28 $65 → 12 | ad_29 $138 → 19 | ad_29 $138 (was ad_28 $65) |
  | case_477 | $130 | ad_13 $57 → 12 | ad_12 $116 → 18 | ad_12 $116 (was ad_13 $57) |
  | case_520 | $130 | ad_12 $60 → 8 | ad_13 $123 → 13 | ad_13 $123 (was ad_12 $60) |
  | case_586 | $155 | ad_76 $73 → 19 | ad_75 $139 → 29 | ad_75 $139 (was ad_76 $73) |

  Both blocks fit alone in all 10; neither pair of blocks fits together, so the cap only decides which one is booked.
- "Use at most one" (A1, 10 cases, `net_value`): the reference already funds one ad (the budget binds), so `max_options` n = 1 changes nothing.

## Follow-up decisions (v4 results)

- **block_quote price from the span.** A pair's selected limit-row price (`block_quote_usd`) wins. A qualifying pair without one takes the rule's verified span price when that span holds exactly one dollar amount ("We can run one more $125 block for ..."): for the ads the question names, or every qualifying pair if it names none. Three scored rules now apply this way (the block equals the budget, so the first pair in rank order books it; no allocation change). The span is validated verbatim, so the amount is the client's.
- **recommend_if subject = "the current cohort".** With no `scope_id`, the subject's pair in an eligible scope of the case is read; the rule is refused only if that is not exactly one pair. A settled report of 0 (primary reason `zero outcomes`: the count is known, only the cost per outcome is undefined) is a known 0; a pending count stays unknown. Of the 20 scored rules: 10 hold (settled 0), 10 unknown (pending: "qualification review still open"), 0 refused. Each subject also has a pair in an ineligible scope with 6-12 confirmed outcomes; that is the other cohort.
- **leave_open_if `hold_all` = "neither / no option".** The budget is held only if the condition holds on every eligible pair (campaign ad, eligible scope, qualifying or not); an unknown fact on one of them is not a hold. It used to fire on any qualifying pair. The model encodes A1 as `hold_all`, `primary.value <= 0`, target `all` (see `evaluation/interpret_notes.md`); with "every" that reads correctly. All 10 A1 cases have every eligible option net-positive, so nothing is held.

## Result for the redesign

- Effects: `require` ("only if X", "leave open if none meets X"; never negated), `exclude_pair` ("unless X", "not if X"), `hold_all`.
- Args: `subject_ad_id` (whose facts the condition reads) and `target` (ad ID or `"all"`), both defaulting to each pair itself.
- In the scored data only **A1** is a funding condition the verifier can check, and it restates the core. No scored funding sentence has a subject that differs from its target. B1 names an ad but conditions a recommendation: `recommend_if` (v4).
- Shapes that stay **kind `other`**: A3 (gate checks), A4 (audit status), A5 (selection preference). v4 adds `max_options` (the "at most one" caps) and `recommend_if` (B1).
