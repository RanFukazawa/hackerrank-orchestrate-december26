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
| "Buy each option at most once." / "cannot be prorated" / "must run in full" | 3 / 5 | `block_quote` only. "Each option at most once" limits repeats of one option, not the number of options; both of its cases fund 2 options of their own. No `max_options` |
| "The audited rate must be at least N%." / "Require zero live-mode misroutes ..." / "... apply separately." | 10 / 14 | audit gate (`interpret_audit`, `audit.py`), not a question rule |

### Which D sentences need max_options (v4 check, `--llm off` fills)

- **"Book at most one complete block at its signed amount."** (10 cases, objective `max_confirmed_outcomes`, 2 qualifying pairs each). Today's reference fill funds **both** pairs (e.g. $71 + $89 of a $160 budget, where the second pair's signed block is $150). `block_quote` alone fixes each pair to its whole block. In all 10 cases the second block then no longer fits, so the result is already one block. `max_options` n = 1 states the cap explicitly and guards cases where both blocks fit.
- **Open finding (not changed):** in all 10 cases, rank order (outcomes per dollar) puts the *smaller* block first, while the *larger* block projects more whole outcomes. The question's own formula is block ÷ historical spend × qualifying outcomes, rounded down: e.g. $71 → 7 vs $150 → 11, $62 → 9 vs $131 → 15, $69 → 20 vs $142 → 32. The question asks which booking "supports more retained orders", so "first n in rank order" keeps the wrong block in all 10. A fix would have `max_options` choose among fixed blocks by projected whole outcomes when the objective is `max_confirmed_outcomes`. Awaiting a decision.
- "Use at most one" (A1, 10 cases, `net_value`): the reference already funds one ad (the budget binds), so `max_options` n = 1 changes nothing.

## Result for the redesign

- Effects: `require` ("only if X", "leave open if none meets X"; never negated), `exclude_pair` ("unless X", "not if X"), `hold_all`.
- Args: `subject_ad_id` (whose facts the condition reads) and `target` (ad ID or `"all"`), both defaulting to each pair itself.
- In the scored data only **A1** is a funding condition the verifier can check, and it restates the core. No scored funding sentence has a subject that differs from its target. B1 names an ad but conditions a recommendation: `recommend_if` (v4).
- Shapes that stay **kind `other`**: A3 (gate checks), A4 (audit status), A5 (selection preference). v4 adds `max_options` (the "at most one" caps) and `recommend_if` (B1).
