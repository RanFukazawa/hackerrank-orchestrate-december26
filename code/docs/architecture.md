# Campaign agent: architecture design

Status: draft v7. Phases 1–4 are built. Phase 5 is built, plus the v7 follow-up fixes (checkable rule kinds, readings behind `--interpret`, frozen VLM input, slot window, exact-ratio ranking, packaging). 6 real calls so far: definition 2, audit 3, vision 1 (see the implementation notes at the end). Lives at `code/docs/architecture.md` so it ships in `code.zip`; repository paths below are relative to the repo root. v1 was written without repository access. v2 checked it against the SQLite schemas, `sample_output.csv` and `output_json.md`. v3 sets the fill, metric and builder rules from the 37 worked samples. v4 adds a question-type taxonomy built from the 500 scored requests, a creative check, and the model configuration. v5 settles the pre-implementation open questions from the data. v6 makes the model the interpreter and planner, and keeps deterministic code as the calculator and verifier. v7 fits the model calls to the 20-RPD free tier (R45). See [v6 → v7](#revision-log-v6--v7), [v5 → v6](#revision-log-v5--v6), [v4 → v5](#revision-log-v4--v5), [v3 → v4](#revision-log-v3--v4), [v2 → v3](#revision-log-v2--v3) and [v1 → v2](#revision-log-v1--v2).

Design principle (v6): **the model interprets and plans; deterministic code computes and verifies.**

- An LLM reads every free-text field: the question, `ad_limits.reason`, `measurement_definition` and the A/B audit text.
- A VLM checks the actual media files against creative requirements.
- For each case, an LLM planner decides which evidence, rules and comparisons matter. By default it is one-shot: it gets a pre-loaded case overview, returns one plan, and gets one revision call only if the verifier corrected something. Multi-turn function calling over the core (`--planner tools`) is kept for the 37-sample demo and the evaluation. *v7 (R45): the planner and writer run on the 37 samples only, 5 cases per call. Scored allocations come from the deterministic fill with verified extra rules and VLM verdicts.*
- An LLM writes the text (samples; the scored rationale stays a template unless quota is spare) and judges the reasoning.

**The model never sets a number.** Every number the model reads from text must appear verbatim in that text, and this is checked. Every amount it proposes is recomputed by the deterministic verifier. Every number in `output.csv` comes from the core's facts packet.

The regex modules from phases 1–3 stay as the **fallback** when there is no key or no quota left, and as the **baseline** the evaluator compares the model against. So `--llm off` still produces a complete, valid `output.csv`, labeled as degraded. Every model call is cached per item, counted against a persistent daily cap, rate-limited and resumable, because the free tier allows 20 requests per day (day-by-day plan in [§6.1](#61-model-call-plan-free-tier-day-by-day-v7-r45)).

---

## Revision log (v6 → v7)

Reason: the free tier for `gemini-3.8-flash` on this project is **5 RPM, 250,000 TPM and 20 RPD**. v6 budgeted ~900–1,600 calls for one uncached run (§6.1 v6), which would take 45–80 days at 20 a day.

| # | v6 said | Problem | v7 fix |
|---|---|---|---|
| R45 | Per-case planner on all 500 scored cases (one-shot, ~500–650 calls), writer 0–500 calls, judge ~100 calls, one case per prompt for the planner and writer (R19, R43) | 20 RPD. Only static inputs (texts and media with no `as_of`) can be batched densely, and only they are shared by every case | **Model calls only for static, batchable inputs on the scored run:** the interpretation layer (13 calls) and the VLM (6 calls). **Scored allocations** come from the deterministic fill with **verified extra rules** (`verifier.rules_plan`) and **cached VLM verdicts**, so the scored run makes **0 new calls** once the caches are filled. **Planner (`oneshot` and `tools`) and writer: the 37 samples only, 5 cases per call**, for the demo and the evaluation. This **relaxes R19**: each case's packet is delimited, no two cases of one campaign share a call, and the number-in-facts validator runs per case against that case's facts only (§3). **Judge:** the samples, batched, on the comparison model (model B, its own quota). **Scored rationale:** a template, unless spare quota allows a batched writer (25 cases per call). **Client:** a persistent daily counter (cap 18, reset at midnight America/Los_Angeles) that refuses call 19, one 429 backoff (a retry still counts), a per-item cache, a batch packer, a per-stage usage ledger, `--dry-run`, `--max-calls` and `--resume`. §3 and §6.1 rewritten; §6.1 is a day-by-day plan with ≤ 18 real calls a day |

What does **not** change: the interpretation schemas, span checks, `{llm, regex, used, agree}`, the conflicts report and the §2.6.1 acceptance gate; the baseline-vs-VLM rule (§2.6.2); the verifier's hard rules and checkable kinds; the `--llm off` output (byte-identical).

---

## Revision log (v5 → v6)

Reason: the challenge requires reading the local media, and says to "avoid having just deterministic or regex based code". It encourages LLMs and VLMs, structured prompting and model comparison. In v5, every language interpretation was regex (`rules.py`, `extract.py`, `limits.parse_reason`, the `measurement.py` phrase map, `audit.py`). The model only filled gaps and wrote text, and no media was read until phase 7. v6 keeps the v5 numbers and rules but changes who does the interpreting and planning.

| # | v5 said | Problem | v6 fix |
|---|---|---|---|
| R37 | Rule parser is regex. The LLM extractor sees only unmatched text (0 cases after R35) | Every free-text interpretation is a phrase list fitted to this dataset, and the model would never run on scored text | **LLM interpretation layer (§2.6.1).** The model reads every question, limit reason, measurement definition and A/B audit text into schema-validated JSON. Results are cached by text hash and batched, because these texts don't depend on `as_of`. Each number and ID in a reading must be a verbatim span of its source. The regex modules become `interpret/baseline` (fallback and comparison baseline) |
| R38 | Creative check: copy regex, then the cached media *description*, then a verdict. Media is read in phase 7 | A text description of a video loses the timing and the visual details the requirement names | **VLM creative check (§2.6.2)** on the actual image or video, with each requirement given in the prompt. Structured verdict `{ad_id, requirement, present, evidence, timestamp}`, cached per (media file hash, requirement hash). The separate description pass is dropped |
| R39 | Fixed pipeline: qualify → rank → greedy fill → calculators | The model has no role in deciding what the case needs | **Per-case planner (§2.6.3).** An LLM uses function calling over the core (retrieval, limits, metrics, calculators, a fill tool). It returns a JSON plan: allocations, comparisons, a proposed test, creative recommendations, and answers to each sub-question. The **deterministic verifier** recomputes every number and enforces eligibility, caps, budget, the secondary limit, net > 0 and creative verdicts. It corrects or rejects invalid parts, and the trace records every correction |
| R40 | Writer only quotes facts. The evaluator's LLM judge is optional | No measure of reasoning quality or of what the model adds | **Writer + evaluator (§2.6.4).** The LLM writes rationale and findings under the number-in-facts validator (R20). The evaluator adds an **LLM judge** for reasoning quality next to the deterministic checks, a **regex-vs-LLM comparison report** (agreement rate per field, every disagreement listed) and a **model comparison** on the static passes |
| R41 | No rule against case-specific code | The challenge forbids hardcoding. agent/ had 4 explanatory case-ID mentions (comments and precedence notes) | **Hardcoding guard (§2.6.5).** No case IDs or dataset-specific answers in agent code. Phrase lists live only in the regex baseline. `tests/test_hardcoding.py` scans every text file under agent/ (not tests/) for `case_\d+`. The 4 mentions moved to tests and docs |
| R42 | Build order: deterministic phases 1–6, Gemini in phase 7 | The model becomes the interpreter, so it can't come last | **New order (§6).** Allocator + verifier next (phase 4), then the interpretation layer and VLM (5), the planner/verifier loop (6), the writer/evaluator (7), and the final run (8). The key is needed from phase 5, so the free-tier RPM/RPD question now blocks phase 5. Calls per stage are estimated in §6.1 |
| R43 | R19: no batching except media descriptions | R19 is about prompts that contain `as_of`-filtered facts | **Kept for the planner and writer** (one case per call). **Lifted for the interpretation layer and VLM**: their inputs are static texts and files with no rows, dates or `as_of`, so batching leaks nothing. The judge may batch finished cases, since it can't change answers |
| R44 | Phase 3 TODO: the 10 "signed reservation" `net_value` cases (59, 145, 245, 282, 291, 343, 346, 470, 518, 626) have no value terms | Their terms sit in the selected `ad_limits` row: "Contribution is $9.20 per qualifying order … before the per-order incentive" | **Resolved (phase 3 follow-up).** `metrics.value_terms` falls back to the selected row's `contribution_usd` per (scope, ad), with the request's `incentive_cost_usd`. **10 of 10 cases resolve** (20 eligible pairs). The 10 still unavailable are ineligible-scope pairs with no limit row ("no ad_limits contribution for this (scope, ad)"). case_470 is negative for both ads (−232.47, −286.47), so nothing is funded. In v6 this term is read by the interpretation layer, with the regex as baseline |

What does **not** change: the cutoff, gate, pooling, status, objective, fill, builder and format rules (§2.1–§2.4); the 270/270 metric match and 37-sample pass criteria; the number-in-facts validator; and one final full run with a usage report.

---

## Revision log (v4 → v5)

Answers to v4's "Still open" list, checked read-only against the SQLite files, `marketing_requests.csv` and `sample_output.csv`.

| # | v4 said | Finding | v5 fix |
|---|---|---|---|
| R31 | Open: convert `remaining_capacity` to dollars with observed CPO or a stated rate? | All 792 `ad_limits` rows have `max_spend_usd`; none relies on capacity alone. Of the 18 capacity rows, 17 are $0 / 0 units, and the other (`ad-limit_01`, case_01: $55, 12 units × $9 CPO = $108) is bound by the dollar cap, which the sample uses ($55) | **Resolved: no conversion.** The cap is always `max_spend_usd`. `remaining_capacity = 0` means don't fund (the same as a $0 cap). `limits.py` asserts that capacity × CPO ≥ the dollar cap and logs a warning if that ever fails |
| R32 | Open: confirm the tie-break (qualifying count, then `ad_id`) | No sample decides a tie. 30 scored cases have twin ads in one scope with identical spend and counts (e.g. case_61 ad_63/ad_64, case_132 ad_09/ad_11). All 30 are placement-review or "which image" questions, so the **creative check**, not a number, decides them | Tie order: (1) creative-check verdict (only a compliant ad qualifies), (2) higher qualifying count, (3) lower `ad_id` number. The trace records `tie_broken_by`; the evaluator warns on any tie decided by (3). With the LLM off, unclear verdicts leave twins unfunded, so the no-key run will under-fund about 30 cases. `--llm off` results must say so |
| R33 | Open: where do signed notes, handoffs, clearances, sign-offs and audits live? | **`ad_limits.reason`** holds the creative requirements for each (scope, ad): 273 rows mention clearance (148), handoff (122), production (20) or sign-off (18), e.g. `ad-limit_771` "maximum 4-second video slot… played portion must… show the order-ahead message". Chains like "Preliminary slot spec superseded by the signed handoff" resolve correctly under latest-`reported_on`: in 184 pairs with ≥ 2 applicable rows, the latest is never provisional, and no two rows share a `reported_on`. **Audits** are in `ab_tests.assignment_method` (60 "audit" mentions, e.g. "Owner-signed pilot audit. Eligibility was established before randomization…" vs "repeat shoppers from the assigned panel"); 20 `changed_element` rows say "the traffic handoff also reports a CTA difference… verify against the ad catalog and playback window". Not in `measurement_definition`, `ads` or scope fields | The creative check reads the requirement from the **selected limit row** (same selection as the cap) and checks it against `ads.ad_copy` / `cta` / media / the video segment window. A slot length limit (e.g. 4 s) is checked against `video_segment_metrics` bounds, and the `reference` cites the window. The audit gate reads `assignment_method` + `held_fixed` (keyword map: randomized before eligibility, mutually exclusive, contamination / repeat panel / cross-listing) |
| R34 | Test prices come from the question text | Test terms also sit in `ad_limits.reason` (62 rows contain `$`), e.g. `ad-limit_10`: "$22 for each arm… readout setup is $6 once. Each arm must book 15 distinct eligible recipients… 18 assigned per arm per day. Allow two days after delivery…" | Rule parser reads **request text and the case's selected limit reasons**. `test_shortfall` uses per-arm floor × 2 + one-time fees; a new `test_timing` calculator uses ceil(required per arm ÷ daily assignment) + reporting lag days vs the result date. Each term cites its `ad-limit_` ID |
| R35 | Open: residue case_162, case_303; pass-1 ordering | Both residue questions are creative compliance ("Use its signed creative and destination conditions…"; "With the Mumbai slot in the current placement note…"). Pass-1 ordering can't be checked until the regexes exist | Add pass-2 phrases `signed creative`, `destination conditions`, `placement note` → **500/500 classified, no residue**. The extractor is now only for unmatched rules, never for the type. `test_taxonomy.py` runs **all** patterns per case and fails on any multi-match without an explicit precedence entry (checked in phase 1) |
| R36 | `max_outcomes_count`: "`projected` status" | No sample output uses `projected` anywhere; decision_metrics objects have only the keys from R18 | Primary stays the confirmed historical count (R16). A "how many" answer goes in an extra `forecast` object on the funded pair, `{"name":"projected_outcomes","value":n,"unit":"count","status":"projected"}`, and only when the question asks |
| — | Open: free-tier RPM/RPD for the pinned model | Not in the repo or the data; AI Studio shows it per project | **Still open, but doesn't block phases 1–6**; needed in phase 7 |

## Revision log (v3 → v4)

Checked against `dataset/marketing_requests.csv` (500 scored requests) and `sample_output.csv`.

| # | v3 said | Finding | v4 fix |
|---|---|---|---|
| R24 | Calculators and rationale templates per question type, derived from the 37 samples | The scored questions follow repeated templates that the samples barely cover. A two-pass regex classifies 498 of 500: 426 by opening phrase (16 types) and 72 free-form ones by keyword (4 types). Only 329 of the 500 question texts are distinct | **Question taxonomy (§2.5)** built from the scored file, with a handler, calculators and template per type, and a coverage report that fails the build if any scored case is unclassified. The rule extractor only sees the residue (2 cases: case_162, case_303) |
| R25 | Calculators: pp cushion, +1 stress, outcomes/$100, net/$, min-outcome, test shortfall | Scored types need more: funnel-to-outcome share (proxy_metric_credit, funnel_disagreement: 46 cases), a delivery-dimension breakdown (next_spend_breakdown: 44), a benchmark comparability check (benchmark_validity: 57), block projections (block_quote: 12), a language match (language_ab: 6) | Add `funnel_to_outcome_share`, `dimension_breakdown`, `comparability_check`, `projected_block_outcomes`, `language_match` (§2.3) |
| R26 | The model only writes text | 63 cases (placement_review 20 + creative_compliance 43) turn on whether the shipped creative contains a required element ("check the actual image against the placement note"). That is a qualify/reject input, not text | **Creative check** component: copy/CTA regex first, then the cached media description, then a structured model verdict `{ad_id, requirement, present: yes/no/unclear, evidence}`. Cached per (media file, requirement), which doesn't depend on `as_of`. With no model or `unclear`, the ad is **not funded** and the rationale says why |
| R27 | R12: "numbers can't fail because the model never writes them" | Contradicted by R20: model text quotes numbers | R12 marked superseded by R20 |
| R28 | Validator extracts `$`, `%`, counts, dates, timestamps | Samples write counts as words ("one return in 16", "four late orders") | Validator also maps number words zero–twenty to digits; the writer prompt asks for digits |
| R29 | Open: does the brief's testing allowance cap `available_for_test_usd`? | case_636: 150 − 90 = 60 available, cost 2 × 25 = 50, `fits_budget: true`. case_637: 150 − 120 = 30 available, `fits_budget: false` | **Resolved:** `available_for_test_usd` = budget − rollout allocations |
| R30 | "Which Gemini model to use" open | Model list retrieved from the key | **Model configuration (§3.1):** pin `gemini-3.8-flash`; no `-latest` aliases or preview models; thinking level low for the writer; estimated cost reported at paid rates even though the free tier is $0 |

## Revision log (v2 → v3)

Each finding was checked against `dataset/sample_output.csv`, `dataset/sample_marketing_requests.csv` and the SQLite files (read-only).

| # | v2 said | Finding | v3 fix |
|---|---|---|---|
| R15 | Writer drafts the rationale from facts | Answers depend on derived numbers, such as how far a rate sits from the limit or what one more failure would do. Without them the writer would compute numbers itself | Add **answer calculators** for each question type (pp cushion, +1 stress test, outcomes per $100, net per dollar, min-outcome check, test shortfall). Their results go into the facts packet, and the writer may only quote them. Each question type also gets a **rationale template** that includes these numbers |
| R16 | `max_confirmed_outcomes` → `projected` status; `net_value` ranked "per dollar" with no reported value | Samples: `max_confirmed_outcomes` primary is `{"unit":"count","status":"confirmed"}` and equals `qualifying_outcomes` (case_03: 17 = 17; 10 of 10 objects confirmed). `net_value` primary = (value − incentive) × outcomes − spend, matching all 16 objects (case_12: 26 × 19 − 58 = 436; case_27: 42 × 19 − 71 = 727) | `max_confirmed_outcomes` primary = historical qualifying count, unit `count`, status `confirmed`. `net_value` primary = total net in USD; rank by net per dollar of spend; **never fund net ≤ 0**. `projected` only for forecast fields the request asks for |
| R17 | "Fill: min(scope cap, ad cap, remaining)"; open question on several ads per scope | Several ads per scope are allowed: case_16 `scope_93` (cap $75) funds ad_69 $30 (`ad-limit_05`) + ad_70 $45; case_26 `scope_70` (cap $105) funds ad_120 $25 (`ad-limit_06`) + ad_117 $50, where $50 is the budget left over. Every allocation and `unallocated_budget_usd` in the samples is a whole number, as are all budgets and caps in the data | **Greedy fill** over qualifying ad × scope pairs in rank order: each gets min(ad cap, remaining scope room, remaining budget). Several ads per scope are allowed. Allocations are rounded down to whole dollars and `unallocated` = budget − sum (whole dollars) |
| R18 | JSON builders: "build the 6 JSON columns" | No field spec. Samples: 266 of 270 `decision_metrics` objects carry `spend_usd` and `qualifying_outcomes`, 4 also carry secondary `numerator`/`denominator`, and failing and pending pairs are listed too. `evidence_refs` prefixes: `secondary-report_` 270, `outcome-report_` 269, `delivery_` 78, `scope_` 67, `case_` 37, `ad_` 15, `ad-limit_` 10, `video-segment_` 4, `ab-test_` 2. Every sample `source_id` exists as a DB primary key or request `case_id` | **Builder spec** (§2.4): fields for every candidate pair, including failing ones; detail patterns for each source type; `source_id` = the raw DB key, with no remapping (prefixes confirmed for the 8 tables + `case_` from the CSV) |
| R19 | Batch cases by campaign into one prompt | Each campaign's cases use 4–5 different `as_of` dates within a 4-day window. Pending reports settle and restatements land inside that window, so a shared prompt would leak later evidence into earlier cases | **No batching for the writer or extractor**: one case per prompt, built only from that case's `as_of`-filtered facts. Only media descriptions are batched (they don't depend on time) |
| R20 | Validator: "per-field fallback" for text | Nothing stopped the writer from stating a number that isn't in the facts | Validator extracts every number from model text (`$`, `%`, counts, dates, timestamps) and requires each to match a facts-packet value (with tolerance for rounding). Any miss → that field falls back to its template |
| R21 | Pooling: sum across deliveries | No rule for a pair where some deliveries are settled and others pending. Checked all 10 multi-delivery pairs after the `as_of` cutoff: 9 have consistent status; in the 10th, `scope_241`/`ad_184` (case_58), both deliveries are pending at `as_of` 2026-08-28, and their settled restatements arrive 2026-09-01 | **Mixed rule:** if every delivery is settled, pool. If any is pending, the pooled primary is `pending` with `value: null`, the settled counts are reported in the trace and evidence detail only, and the pair is not funded. Covered by a unit test on case_58 |
| R22 | Measurement gate keyword map "reviewed against definitions" | Samples use only `confirmed` and `pending`. In the sample cases, 522 of 526 usable outcome rows have no `measurement_definition` (the other 4 have a plain definition), so the samples never trigger the gate | Samples verify only that the gate **doesn't misfire** (empty or plain definition → no change). The keyword map is hand-checked on scored cases: list rows per phrase and review ≥ 2 examples each. `partial_window` / `unavailable` paths get unit tests on synthetic rows |
| R23 | "Regression diff, 37 samples" | No pass criteria | **Pass criteria** (§4): exact match on allocations, `unallocated_budget_usd`, each status and `meets_limit`; metric values within ±0.01; every `source_id` exists. Text fields are not compared |

## Revision log (v1 → v2)

| # | v1 said | Problem found | v2 fix |
|---|---|---|---|
| R1 | LLM "intent" parsing runs after `BUILD`, inside the planner | Extra rules (minimum outcomes, contribution terms, test prices) change the allocation, so parsing them after allocation is too late | Two LLM roles: **rule extractor** before allocation (regex first, LLM only for unmatched text, output validated) and **writer** after allocation (text fields only) |
| R2 | Core retrieves scopes, deliveries, outcomes, secondary, limits | `ab_tests`, `video_segment_metrics`, `ads` (copy, CTA, media) and peer deliveries had no retrieval step; they only reached the LLM | Add `get_ab_tests`, `get_video_segments`, `get_ads`, `get_peer_benchmarks` to the core, all `as_of`-filtered |
| R3 | "Right event" = match `success_event` | `measurement_definition` changes whether a row counts ("Dashboard placeholder…", "Qualification review still open…", "final day is incomplete") | Add a **measurement gate** that maps the definition text to `confirmed` / `pending` / `partial_window` / `unavailable` before metrics |
| R4 | Limits: "effective_on, reported_on"; open question on `effective_on` | `ad_limits` has 792 rows for 424 (scope, ad) pairs: provisional, revised and "next window" rows. 116 in-case rows are reported after `as_of`; 68 take effect after the decision deadline; none fall between `as_of` and the deadline. 18 rows use `remaining_capacity` (units), not dollars | Limit rule: keep rows with `reported_on ≤ as_of` and `effective_on ≤ decision_deadline`; latest `reported_on` wins per (scope, ad); a unit cap becomes a dollar cap = `remaining_capacity × cost per outcome`; a 0 cap means don't fund |
| R5 | Status list given, but no rule for each status | `partial_window` and `unavailable` had no trigger | Status table in §2 (window_days < brief window → `partial_window`; missing row or zero denominator → `unavailable`) |
| R6 | "Rank by objective" | Three objectives with different formulas. For 6 of the 52 `net_value` requests, the value terms appear only in the question text (e.g. case_36) | Objective table in §2; the rule extractor supplies per-ad value terms when the CSV columns are empty |
| R7 | One delivery per ad × scope assumed | 10 (scope, ad) pairs have several deliveries, and A/B arms can span several deliveries | **Pooling rule:** sum spend, outcomes and secondary counts across deliveries of the same ad × scope (and the same arm), and cite every delivery ID |
| R8 | A/B attribution judged only by the LLM | `assignment_method`, `changed_element` and `held_fixed` are free text that decide whether one element can get credit | Core computes both arms' metrics; the attribution check (isolated element vs full-ad comparison) is regex first, with LLM fallback, and the result is stored in the trace |
| R9 | "Test cost in comparisons_json" | No formula for fit and timing | `estimated_cost_usd` = both arms + fees; `available_for_test_usd` = budget − rollout; `fits_deadline` = as_of + delivery days + settle/report days ≤ result date |
| R10 | Usage logged per call; `--resume` across days | A final run served from the cache would report ~0 tokens, but `usage_report.md` must describe the final full run | Cache entries store their original token usage. The final run is **one invocation**; the report splits fresh calls from cached replays and gives the totals for both |
| R11 | `traces/case_id.json` with no schema | The evaluator and code.zip both depend on what a trace holds | Trace schema defined in §3 |
| R12 | Validator failure → whole case falls back to template | One bad text field would throw away the good model output | Per-field fallback; numbers can't fail this way because the model never writes them. **Superseded by R20 (v3)** |
| R13 | Evaluator compares a "sample run output" to the samples | No path given; risk of overwriting the root `output.csv` | Sample runs write to `code/runs/sample_output.csv`; only the scored run writes the root `output.csv` |
| R14 | Open questions: column names, delivery dates, `effective_on` | Now answered by the data | Moved to "Resolved"; new open questions listed |

---

## 1. System overview

```mermaid
flowchart TD
    subgraph IN["Inputs: dataset/ (read-only)"]
        REQ["marketing_requests.csv<br/>500 requests"]
        BRIEF["campaign_briefs/*.md<br/>30 briefs"]
        DB[("8 SQLite DBs + request CSV")]
        MEDIA["media/<br/>60 jpg + 28 mp4"]
    end

    subgraph STATIC["Static model passes (batched, no as_of, cached by text/file hash)"]
        INT["LLM interpretation layer<br/>question → request spec<br/>limit reason → requirement, test terms, contribution<br/>definition → effect · audit text → flags"]
        BASE["Regex baseline<br/>rules, extract, parse_reason,<br/>gate phrase map, audit flags"]
        VLM["VLM creative check<br/>media file × requirement → verdict"]
    end

    subgraph CORE["Deterministic core (tools, calculator, verifier)"]
        LOAD["Loader"]
        RET["Retrieval tools<br/>as_of filter, latest restatement"]
        GATE1["Measurement gate<br/>effect → status"]
        MET["Metric engine<br/>pooling, primary, secondary"]
        CALC["Calculators + comparison engine"]
        FILL["Fill tool<br/>greedy whole-dollar fill for a given order"]
        VER["Verifier<br/>recompute, enforce, correct / reject,<br/>reference fill"]
        FACTS[("Facts packet<br/>every quotable number")]
        BUILD["JSON builders<br/>numbers locked here"]
    end

    subgraph CASE["Per-case model loop (v7: 37 samples, 5 cases per call; scored run: rules_plan + templates)"]
        PLAN["LLM planner<br/>function calling over core tools<br/>→ JSON plan"]
        WRITER["LLM writer<br/>quotes facts only"]
        TPL["Templates<br/>LLM off / quota gone / text rejected"]
    end

    VAL["Validator<br/>number-in-facts, IDs, contract"]
    OUT["output.csv"]
    TRACE[("traces/case_id.json")]
    EVAL["Evaluator<br/>deterministic checks + LLM judge<br/>+ regex-vs-LLM + model comparison"]

    REQ --> INT
    DB -- "distinct reason / definition / audit texts" --> INT
    BASE -. "fallback + baseline" .-> INT
    MEDIA --> VLM
    INT -- "creative requirements" --> VLM
    REQ --> LOAD
    BRIEF --> LOAD
    DB --> LOAD
    LOAD --> RET --> GATE1 --> MET
    INT -- "effects" --> GATE1
    INT -- "value terms, test terms, flags" --> CALC
    MET --> CALC
    INT -- "request spec" --> PLAN
    VLM -- "verdicts" --> PLAN
    RET <--> PLAN
    MET <--> PLAN
    CALC <--> PLAN
    FILL <--> PLAN
    PLAN -- "plan JSON" --> VER
    VLM --> VER
    MET --> VER
    VER -- "corrections" --> PLAN
    VER --> FACTS
    CALC --> FACTS
    FACTS --> BUILD
    FACTS --> WRITER
    PLAN -- "reasons, answers" --> WRITER
    WRITER --> VAL
    FACTS --> TPL --> VAL
    BUILD --> VAL
    VAL -- "text field fails" --> TPL
    VAL --> OUT
    VAL --> TRACE
    TRACE --> EVAL
    OUT --> EVAL
```

What each part owns:

| Component | Responsibility | Model? |
|---|---|---|
| Loader | Open the 8 SQLite files read-only, load requests, parse briefs (primary metric, qualifying outcome, budget, testing allowance, deadline rule) | No |
| **Interpretation layer** | Read each distinct question, limit reason, measurement definition and audit text into a schema-validated JSON reading (§2.6.1). Batched and cached by text hash | **LLM** (regex fallback) |
| Regex baseline | The phase 1–3 phrase lists (`rules`, `extract`, `limits.parse_reason`, the gate phrase map, `audit`), behind the same output schemas. Fallback when the model is off or out of quota, and the baseline for the comparison report | No |
| **VLM creative check** | For each (media file, requirement): is the required element present in the actual image or video? Structured verdict with evidence and timestamp (§2.6.2). Copy and CTA requirements are checked against `ads` text by the same call | **VLM** |
| Retrieval tools | One function per table, each `as_of`-filtered, returning rows plus source IDs. Exposed to the planner as tools | No |
| Measurement gate | Apply the definition's *effect* (from the interpretation layer) and `settles_on` / `window_days` to get a status. The fallback and superseded-row logic stay deterministic | No (effect from LLM) |
| Metric engine | Pool deliveries (mixed rule R21); cost per outcome, total net value, qualifying count, secondary rate, status, limit check. Value terms are passed in from the interpretation layer | No |
| Calculators + comparison engine | Derived numbers (§2.3), A/B arm results, test cost and timing. Each is a pure function and a planner tool | No |
| **Planner** | v7: the 37 samples, 5 delimited cases per call (R45); the scored run uses `verifier.rules_plan` instead. Reads the request spec, the case overview and the creative verdicts; calls tools; returns a JSON plan (allocations, comparisons, proposed test, creative recommendations, sub-question answers, reasons) (§2.6.3) | **LLM** |
| Verifier (allocator) | Computes the reference fill. Recomputes every number in the plan, enforces the hard rules, corrects or rejects invalid parts, and accepts justified deviations from the reference fill. Its output is the only source of allocations | No |
| JSON builders | All numeric fields, IDs and `unallocated_budget_usd`, from the verified plan (§2.4) | No |
| **Writer** | Rationale, A/B findings, creative recommendation text and proposed-test wording, from the verified plan and facts; may only quote facts-packet numbers | **LLM** (template fallback) |
| Validator | Number-in-facts check (R20), ID existence, JSON contract; per-field template fallback | No |
| Evaluator | Deterministic checks per case, sample regression, **LLM judge** of reasoning quality, regex-vs-LLM comparison report, model comparison (§2.6.4, §4) | Judge: **LLM** |

---

## 2. Deterministic core: one case, step by step

```mermaid
flowchart TD
    A["Request row<br/>case_id, campaign_id, as_of, deadline, budget,<br/>objective, success_event, value terms, secondary limit"] --> B["Brief for campaign_id"]
    A --> P["Request spec (LLM interpretation;<br/>regex baseline)<br/>type, extra rules, sub-questions"]
    B --> C["get_scopes(case_id)<br/>eligible, max_spend_usd"]
    C --> D["get_deliveries(scope_ids)<br/>join get_ads, campaign ads only"]
    D --> E["get_outcomes(delivery_ids, success_event, as_of)<br/>latest reported_on ≤ as_of"]
    D --> F["get_secondary(delivery_ids, metric, as_of)<br/>numerator / denominator, window_days, settles_on"]
    E --> G0["Measurement gate"]
    G0 --> G["Pool per ad × scope<br/>mixed settled/pending → pending"]
    F --> H["Secondary rate + operator check<br/>true / false / null"]
    D --> AB["get_ab_tests(delivery_ids, as_of)<br/>arms, method, changed, held_fixed"]
    D --> VS["get_video_segments(delivery_ids, as_of)"]
    B --> PEER["get_peer_benchmarks(campaign)<br/>comparable goal, audience, window only"]
    C --> J["get_ad_limits(scope, ad, as_of, deadline)<br/>max_spend_usd; capacity 0 = no fund;<br/>reason → creative requirement + test terms"]
    G --> I{"Qualifies?<br/>eligible scope, campaign ad,<br/>confirmed primary, meets_limit true,<br/>net > 0 (net_value), limit row fundable,<br/>creative requirement met, extra rules met"}
    H --> I
    P --> I
    J --> I
    I -- no --> R["Keep in decision_metrics<br/>with reason, no money"]
    I -- yes --> K["Rank by objective"]
    K --> L["Greedy fill per pair:<br/>min(ad cap, scope room, budget left), floor $"]
    P --> M["Type handlers<br/>block quotes, min outcomes,<br/>reference delivery"]
    M --> L
    J --> L
    L --> N["unallocated = budget − sum(allocations)"]
    AB --> CE["Comparison engine<br/>arm metrics, attribution, test cost + timing"]
    G --> CE
    H --> CE
    P --> CE
    N --> CE
    N --> CALC["Answer calculators"]
    G --> CALC
    H --> CALC
    CE --> CALC
    CALC --> FP[("Facts packet")]
    VS --> FP
    PEER --> FP
    R --> FP
    FP --> O["JSON builders + rationale template"]
```

### 2.1 Rules the core enforces

- **Cutoff.** Every table with `reported_on` (outcomes, secondary, limits, A/B, video segments) drops rows after `as_of`. For each (delivery, event), the latest report on or before `as_of` wins. (Checked: no client delivery has `delivery_date > as_of`; 54 outcome and 11 secondary rows in scored cases fall after the cutoff.)
- **Pending is not zero.** `count IS NULL` / `numerator IS NULL` means `value: null`, `status: "pending"`, `meets_limit: null`. A measured zero stays `0`. If `settles_on` is after the decision deadline, the rationale says the result arrives too late.
- **Right event.** Count only `stage = 'outcome'` rows whose `event` equals `success_event`. Funnel rows are never the primary result.
- **Measurement gate.** A placeholder or dashboard row is `unavailable` when a signed report exists, and that signed report is used instead. "Review still open" is `pending`. "Final day incomplete", or a `window_days` shorter than the brief's window, is `partial_window`. The keyword map lives in `measurement.py` and matches on phrases, not whole strings (166 distinct definitions, 50 normalized phrases). Samples never trigger it (R22), so it is hand-checked on scored cases (`docs/phase2_measurement_definitions.md`) and unit-tested on synthetic rows.
- **Operator.** `<=` passes when value ≤ limit; `>=` passes when value ≥ limit. A value exactly at the limit passes.
- **Pooling.** Deliveries of the same ad × scope (or the same A/B arm) are summed before rates are computed, and every delivery ID is cited. **Mixed rule:** if any delivery's primary or secondary is pending at `as_of`, the pooled value is `null` with status `pending`, and the settled part goes only to the trace and the evidence detail. The pair is not funded.
- **Never fund:** ineligible scopes (even in the same city as an eligible one, as in case_02's Chicago `scope_35`), peer ads, scopes with no case, zero caps, ads whose secondary metric fails or is unknown, and `net_value` pairs with net ≤ 0.
- **Greedy fill.** Sort qualifying pairs by the objective's rank key (ties, R32: creative-check verdict, then higher qualifying count, then lower `ad_id` number; trace records `tie_broken_by`). For each pair: `amount = floor(min(ad_cap, scope_cap − already_in_scope, budget − already_allocated))`; skip if ≤ 0. Several ads can share a scope (case_16, case_26). Missing caps count as unlimited.
- **Test cost** goes in `comparisons_json` and is never subtracted from `unallocated_budget_usd`.
- **Format.** Allocations and `unallocated_budget_usd` are whole dollars. Metric values are rounded to 2 decimals and use `percent` / `USD` / `count` units as in `sample_output.csv`. JSON is compact, with `[]` for empty arrays.

### 2.2 Status and objectives

| Status | Trigger |
|---|---|
| `confirmed` | Usable row, value present, full window, reported ≤ as_of |
| `pending` | Value null with `settles_on`, the definition says review is open, or a pooled pair is mixed |
| `partial_window` | `window_days` shorter than the brief's window, or the definition says the period is incomplete |
| `unavailable` | No row by as_of, zero denominator, or the row is a placeholder |
| `projected` | Only in forecast fields the request asks for (e.g. outcomes the allocation would buy), never the primary metric |

| `objective` | Primary metric reported | Rank key (fill order) | Fund only if |
|---|---|---|---|
| `cost_per_outcome` (418) | spend / outcomes, `USD`, `confirmed` | lowest cost per outcome | secondary passes |
| `net_value` (52) | (value − incentive) × outcomes − spend, `USD`, `confirmed` (case_12: 26 × 19 − 58 = 436) | highest net per dollar = net / spend | net > 0 and secondary passes |
| `max_confirmed_outcomes` (30) | historical qualifying count, `count`, `confirmed` (case_03: 17) | highest outcomes per $100 = 100 × outcomes / spend | secondary passes |

For `net_value`, value terms come from, in order: `outcome_value_usd` / `incentive_cost_usd`; per-ad terms in the question when both columns are empty (6 cases); or the selected `ad_limits` row's signed contribution per (scope, ad), with the request's incentive (10 "signed reservation" cases, R44). No sample has a non-zero incentive. The incentive term is covered by unit tests and the hand-checked signed-reservation values (case_59: (9.20 − 0.55) × 160 − 1024.20 = 359.80).

### 2.3 Answer calculators

Each calculator is a pure function of the facts. Results go into the facts packet with a stable key, which is what the writer and templates quote.

| Calculator | Formula | Used for |
|---|---|---|
| `pp_cushion` | limit − value (`<=`) or value − limit (`>=`), in percentage points | "How close is it to the limit?" |
| `stress_plus_one` | (numerator + 1) / (denominator + 1) and whether it still meets the limit | "Would one more failure break the limit?" |
| `outcomes_per_100` | 100 × outcomes / spend | `max_confirmed_outcomes` ranking and wording |
| `net_per_dollar` | net / spend | `net_value` ranking and wording |
| `min_outcome_check` | outcomes ≥ the request's minimum → pass/fail plus the gap | "At least N outcomes" requests |
| `test_shortfall` | `estimated_cost_usd` − `available_for_test_usd` (≤ 0 means it fits), plus timing slack in days. `available_for_test_usd` = budget − rollout (R29) | Proposed-test feasibility |
| `funnel_to_outcome_share` | qualifying outcomes ÷ funnel count (clicks, installs, starts) per ad × scope, in percent | Proxy vs real result |
| `dimension_breakdown` | pooled spend, outcomes and CPO grouped by one scope dimension at a time | "Which breakdown matters" |
| `comparability_check` | same `success_event`, audience, measurement window; peer or archive flag | Benchmark validity |
| `projected_outcomes` | floor(allocation ÷ CPO) | "How many…" |
| `projected_block_outcomes` | floor(quote ÷ historical spend × historical outcomes); whole blocks only | Block quotes, fixed options |
| `language_match` | ad copy language vs scope `language` | Language arms |
| `test_timing` | ceil(required per arm ÷ daily assignment per arm) + reporting lag days, compared with the result date; terms from the request or `ad_limits.reason` (R34) | `fits_deadline`, sample-size feasibility |

**Rationale templates**, one per question type (e.g. `pick_creative`, `block_quote`, `min_outcomes`, `ab_readout`, `test_proposal`, `net_value_lead`), each with slots for the calculator outputs above, for example:

```text
pick_creative: "Fund {ad} in {scope_name}: {primary_value} per {outcome} with {secondary_value}% {secondary_name}, {pp_cushion} pp inside the {limit}% limit. {rejected_ad} is cheaper but misses the limit at {rejected_secondary}%."
```

Templates are the no-key output and the per-field fallback. The writer gets the same slots and facts, and may rephrase them but may not add numbers.

### 2.4 Builder spec (from the samples)

- **`allocations_json`:** `{"ad_variant_id", "scope": {"scope_id"}, "allocation_usd": int}` in fill order.
- **`decision_metrics_json`:** one object for **every candidate ad × eligible scope pair**, including failing and pending ones: `ad_variant_id`, `scope`, `spend_usd`, `qualifying_outcomes`, `primary {name, value, unit, status}`, `secondary {name, value, unit, status, operator, limit, meets_limit}`. Add secondary `numerator` / `denominator` when the decision turns on the counts (small denominators, stress tests).
- **`evidence_refs_json`:** `source_id` = the raw DB primary key, or the request `case_id`. Prefixes, confirmed in the 8 tables + `case_` from the CSV: `case_`, `scope_`, `delivery_`, `outcome-report_`, `secondary-report_`, `ad-limit_`, `ab-test_` (`arm_` for arms), `video-segment_`, `ad_`. Detail patterns:

| Source | Detail pattern (sample style) |
|---|---|
| `case_` | budget remaining, cutoff and limit ("$180 remaining and 10% maximum uninstall rate") |
| `scope_` | eligibility, market and cap ("Eligible placement in Chicago. Spend cap $77.") |
| `outcome-report_` | which ad, market and qualifying count |
| `secondary-report_` | "{metric} was {num} of {den} over {window} days" or "pending. Expected {settles_on}." |
| `ad-limit_` | "{market} {ad} is capped at ${cap}" |
| `delivery_` | date, spend, impressions, clicks |
| `ab-test_`, `video-segment_`, `ad_` | the comparison, timestamp window or copy line relied on |

### 2.5 Question taxonomy (from the 500 scored requests)

*v6:* the LLM interpretation layer now assigns the type (from the `TYPES` vocabulary, with facets and sub-questions). The two-pass regex below is the **baseline and fallback**. Its pinned counts stay as the regression for the baseline, and the comparison report lists every case where the two disagree.

Two-pass classifier in `rules.py`. **Pass 1** matches the opening phrase of a templated question; **pass 2** matches keywords in free-form questions. Every pattern of both passes is evaluated; a question matching more than one type needs an explicit entry in `rules.PRECEDENCE` (3 entries, 23 cases), and losing types stay as facets. `tests/test_taxonomy.py` fails if any scored `case_id` is unclassified, hits a multi-match without a precedence entry, or changes type. Counts below are the implemented ones (phase 1); v5 estimates in brackets where they differ.

| Type | n | What the question tests | Core handler and calculators | Model? |
|---|---|---|---|---|
| `benchmark_validity` | 57 | A past or peer report "looks stronger"; is it a fair benchmark? (often names a reference delivery) | `comparability_check` (same success_event, audience, window, ad_source) + normal allocation | No |
| `next_spend_breakdown` | 44 | "Where would the next spend be backed… explain which breakdown matters" | `dimension_breakdown` (pooled CPO by region, language, platform, device…) | No |
| `commit_today` | 40 | Commit now, often with a minimum-outcome rule | `min_outcome_check`, pending-arrives-too-late check | No |
| `creative_earns` | 36 | Plain "which creative earns the next $X" | Allocation, `pp_cushion` | No |
| `proxy_metric_credit` | 34 | A deck credits a creative on a proxy (clicks, installs, starts) | `funnel_to_outcome_share`, proxy leader vs outcome leader | No |
| `usable_spend_timing` | 34 | "Which additional spend can we actually use" before a cutoff | Caps, `ad_limits` timing, `settles_on` vs deadline | No |
| `single_edit_credit` | 30 | Credit one creative edit for a lift | Comparison engine attribution verdict (isolated vs full-ad) | Fallback only |
| `ab_readout` | 18 (v5 22) | Review an A/B report, assigned-arm readout or assignment audit | Arm metrics, pooling, assignment check | Fallback only |
| `revise_creative` | 20 | Revise after a weak launch; conditional rules ("only if settled count is zero") | `min_outcome_check` (zero case), proposed test | Writer |
| `placement_review` | 20 | Fund an existing ad whose creative must show a required element | **Creative check** | Yes (verdict) |
| `max_outcomes_count` | 18 | "How many…" outcomes can the budget buy | `projected_outcomes` (floor) in an extra `forecast` object (R36); primary stays the confirmed count | No |
| `net_value_lead` | 16 | Which product leads on contribution; per-ad terms in text | `net_per_dollar`, net ≤ 0 guard | No |
| `split_markets` | 16 | Split $X across markets | Allocation | No |
| `test_pricing` | 21 (v5 15; 14 pass 1 + 7 pass 2) | Price a test per arm / from a placement quote | `test_shortfall`, timing slack | Writer |
| `block_quote` | 12 | Whole signed blocks or fixed booking options | `projected_block_outcomes` = floor(quote ÷ historical spend × outcomes) | No |
| `funnel_disagreement` | 12 | Why the early count and the final result disagree | `funnel_to_outcome_share` | No |
| `creative_compliance` (pass 2) | 46 (v5 45) | Check the actual image, clip or copy against a signed note, handoff or clearance | **Creative check**, `video_segments` window | Yes (verdict) |
| `audit_gate` (pass 2) | 10 (v5 12) | A source, routing or practice audit must pass before funding | Audit gate before allocation, from `ab_tests.assignment_method` + `held_fixed` (R33) | No |
| `ab_readout_freeform` (pass 2) | 12 (v5 11) | Free-form experiment readout ("what did the comparison establish") | As `ab_readout` | Fallback only |
| `language_ab` (pass 2) | 4 (v5 6) | Language arms (Telugu, Spanish) | `language_match`: copy language **and** audience language setting | Fallback only |
| residue | 0 | case_162 and case_303 moved to `creative_compliance` (R35); 500/500 classified | — | — |

The "Model?" column above is the v5 view, kept for the baseline. In v6 every case goes through the interpretation layer, the planner and the writer. The creative check covers 66 scored cases (46 `creative_compliance` + 20 `placement_review`): 132 eligible ad pairs, 111 distinct (media, requirement) pairs over 52 media files (30 images, 21 videos, 1 ad with no media). Call budget: §6.1.

### 2.6 Model roles (v6)

Common rules for every model call:

- **Structured output.** Every call returns JSON against a schema (Gemini `responseSchema`). Enums come from the code's vocabularies (`rules.TYPES`, `limits.LIMIT_STATUS_TAGS`, the gate effects, the audit flags, the verdict values), so the model cannot invent a category. An item whose reading fails parsing or validation gets **one** more attempt: it is re-queued into the **next** batch with its validation errors (v7: never an immediate call of its own). After that, the item uses the regex baseline (interpretation), the catalog verdict (VLM) or the template (text), and the trace records `fallback_reason`.
- **Spans, not numbers.** Every number, ID, date or phrase the model extracts carries `span`, the verbatim substring of the source text it came from. The validator checks that the span is in the source and that the value parses from the span. A failed span check rejects that field.
- **Prompts are versioned files** in `agent/llm/prompts/` (one per role), with a `PROMPT_VERSION` in each cache key. Prompts describe the task, the schema and the vocabulary. They contain no case IDs, no dataset answers and no worked examples copied from the scored cases (R41). Few-shot examples may come only from `sample_*` files.
- **Cache key** = hash(model ID, prompt version + schema version, item hash), **one entry per item** even when the item came from a batch (v7). Each entry stores its share of the batch's token usage (R10).

#### 2.6.1 LLM interpretation layer (static, batched)

The inputs are free-text fields that don't depend on `as_of`, so each distinct text is read **once**, in batches, before any case runs. The output is a lookup table keyed by text hash, which the core reads instead of calling the regex.

| Input (distinct texts) | Output schema (main fields) | Replaces (now baseline) |
|---|---|---|
| Question (329 distinct of 500) | **RequestSpec**: `type` (enum `TYPES` or `null`), `facets[]`, `sub_questions[{id, text, answer_kind: allocation / comparison / creative / count / yes_no / explanation}]`, `extra_rules[{kind, args, span}]` with `kind` ∈ `min_outcomes`, `reference_delivery`, `block_quote`, `per_ad_value`, `test_price`, `result_date`, `hold_for_test`, `leave_open_if`, `creative_requirement`, `other`; `ids_mentioned[]`. *v7 follow-up (`interpret_question/2`):* `leave_open_if` args `{field, op, value, effect, span}`, with `field` ∈ `qualifying_outcomes`, `primary.status`, `primary.value`, `secondary.status`, `secondary.value`, `spend_usd`, `op` ∈ `== != < <= > >=`, `effect` ∈ `exclude_pair`, `hold_all`, and `value` parsed from `span`; `test_price` args `{per_arm_usd, arms, fees_usd}`, each with its own span; `block_quote` is a flag only (no amount: the block price comes from the selected limit row's LimitReading). *v7 follow-up 2 (`interpret_question/3`, from the sentence listing in `code/docs/conditional_rules.md`):* `leave_open_if` `effect` ∈ `require` ("only if X": only pairs that meet X may be funded; the model never negates), `exclude_pair` ("unless X", "not if X"), `hold_all`; new args `subject_ad_id` (whose facts the condition reads) and `target` (ad ID or `"all"`, where the effect lands), both defaulting to each pair itself; "positive" / "negative" read as a comparison with 0. *`interpret_question/4`:* `max_options` `{n}` (a cap on how many options are funded) and `recommend_if` (`leave_open_if`'s condition args plus `target_ad_id`, the ad a recommendation is about; never changes the fill). Conditions on the answer's content are not rules | `rules.classify`, `extract.*` |
| `ad_limits.reason` (263 distinct of 792) | **LimitReading**: `status_tags[]`, `creative_requirement {elements[], text_span}` or `null`, `test_terms {per_arm_usd, fees_usd, min_per_arm, daily_assignment, lag_days, result_rule, spans}` or `null`, `contribution_usd`, `block_quote_usd`, `cap_in_text_usd`, `no_capacity`, `notes[]` | `limits.parse_reason` |
| `measurement_definition` (166 distinct non-null) | **DefinitionEffect**: `effect` ∈ `usable`, `pending`, `partial_window`, `unavailable`; `reason_span` | `measurement` phrase map |
| A/B audit text: `assignment_method` + `changed_element` + `held_fixed` (205 distinct of 210 arm rows) | **AuditReading**: `flags[]` (audit vocabulary), `clean` (bool), `changed_element` (one phrase), `evidence_spans[]` | `audit.py` |

**Who wins.** The regex reading is computed for every item and stored next to the LLM reading: `{llm, regex, used, agree}`. When they disagree on a **numeric field or a gate effect** (limit numbers and test terms, `no_capacity`, the definition effect, the audit `clean` verdict), the item is marked `conflict` and listed in `evaluation/interpret_conflicts.md`.

*v7 follow-up:* the core reads limit reasons, measurement definitions and audit texts through `agent/readings.py`, behind `--interpret llm|regex` (default `llm` with `--llm interpret`, `regex` with `--llm off`; `--llm off --interpret llm` reads the caches only). With `llm`, a text's validated LLM reading is used where it **agrees** with the regex on those fields, or where its conflict is **reviewed**: its item ID is listed in `code/docs/interpret_review.md` with the decision `prompt fixed` or `regex error` (never a per-case decision; a row naming a case ID is rejected). An unreviewed conflict, a missing reading and a validation fallback keep the regex reading. Each case trace records every lookup (`readings.lookups[{kind, item_id, used, why}]`). The LLM limit reading supplies `no_capacity` (limit gate), `contribution_usd` (value terms), `block_quote_usd`, `cap_in_text_usd` and the test-term numbers; the definition reading supplies the gate effect; the audit reading supplies the flags. The **creative requirement is never taken from an LLM reading** (§2.6.2).

**Acceptance gate before phase 6:** with the LLM readings, (a) the 270/270 sample metric match and the 37-sample regression still pass (`tests/test_readings.py`, run on the cached readings); (b) ≥ 98% of items validate on the first or second try; (c) every numeric or effect conflict has been reviewed.

#### 2.6.2 VLM creative check

- **When:** the request or the selected limit row sets a creative requirement for an eligible ad, and the catalog baseline leaves that (ad, requirement) `unclear`. A baseline `no` is a failed exact check on the `ads` row (CTA string, media kind or count, quoted copy), so no reading can release it, and the model is not asked. Dry run: 60 creatives, 113 (creative, requirement) units.
- **Input:** one item per **creative** (an ad's media file(s), its `ad_copy` and `cta`), with **every requirement that applies to it, grouped under it**, each with a requirement ID. Several creatives go in one call (≤ 10, ≤ 14 MB inline media). Each creative is shown under an opaque label (`creative_<hash>`), never its file name. For a video, the call also gets the segment windows of that ad's deliveries (boundaries only, no counts or dates), so timestamps line up with the evidence rows.
- **Output** per verdict: `{file, requirement_ids[], present: yes / no / unclear, evidence, timestamp ("mm:ss-mm:ss" or null), source: media / copy / cta}`. **Each verdict must name its creative label and requirement IDs.** A verdict that names a label not in the call, or a requirement ID of another creative, is rejected (never cached), and the affected requirements go back to the queue with the error. A partly answered creative is re-sent with only its missing requirements. **Slot length** (v7 follow-up): when a requirement has `max_video_seconds` (regex-extracted, e.g. "maximum 4-second"), a VLM `yes` counts only if its timestamp ends at or before that second; otherwise the pair is `unclear` with the reason "slot window not confirmed". The model is not told the slot length.
- **Frozen requirement text** (v7 follow-up): VLM units are keyed on the **regex-extracted** requirement text (`LimitSelection.creative_requirement`), and LLM limit readings never change it, so the VLM cache holds whatever the limit stage returns (`tests/test_readings.FrozenVLMInputTest`).
- **Cache:** per (creative content hash, requirement hash, model, prompt version). The creative hash covers each media file's SHA-256, the copy and the CTA. Verdicts don't depend on `as_of`.
- **Baseline-vs-VLM rule** (`vision.VisionCreativeProvider`): baseline `no` → `no`; baseline `unclear` + VLM verdict → the VLM verdict, **except** a VLM `no` from a source (CTA or copy) whose catalog check passed. That is a **conflict**: the pair stays `unclear` (unfunded) and the conflict is listed for review. Baseline `unclear` with no cached verdict → `unclear` (R32 B-case policy).
- **Use:** only `present: yes` lets an ad with a requirement qualify. `no` rejects it, and `unclear` leaves it unfunded with the reason in the rationale (R32 tie order unchanged). The verdict and its evidence are cited in `creative_recommendations` and `evidence_refs` (`ad_`, `video-segment_`). With the model off, the R32 B-case policy applies (catalog survivors stay unfunded).
- **Token measurement:** the first real VLM batch writes tokens per image and per video second (per-modality token counts) to `code/runs/llm_measured.json`; the packer and the dry run use them from then on, and §6.1 is updated.

#### 2.6.3 Per-case planner and deterministic verifier

*v7 (R45):* the planner runs on the **37 samples only**, 5 cases per call under the batching rules in §3 (delimited packets, no two cases of one campaign, verifier and validator per case). Each case's packet is built only from that case's `as_of`-filtered data. The scored run uses no planner: its plan is `verifier.rules_plan` (the fill with the validated, checkable extra rules).

**Two modes** (`--planner oneshot|tools`, default `oneshot`):

- **`oneshot` (default).** One plan call per batch of cases. The prompt is pre-loaded with everything the tools would return: the request row, the brief summary, the RequestSpec, a compact case overview from the core (eligible and ineligible pairs with metrics, statuses, caps, limit readings and qualification reasons), the creative verdicts, the calculator outputs the RequestSpec asks for, and the **reference fill**. The model returns the plan JSON directly. The verifier runs; **only if it corrected, rejected or overrode something** does the model get **one revision call** with the corrections. Then the verifier's result is final. Calls per batch: 1, plus one batched revision call for the corrected cases.
- **`tools` (37-sample demo and evaluation).** The same first prompt, plus the function declarations below. The model may call tools over several turns (≤ 4) and submits through `submit_plan`. It shows the model choosing evidence, and the evaluator compares it with `oneshot` on the samples (plan agreement, corrections, calls). Like `oneshot`, it runs on the samples only.

**Tools** (`--planner tools` only; Gemini function declarations; each one wraps an existing core function and returns rows with source IDs):

| Tool | Wraps |
|---|---|
| `get_pairs(scope?, ad?)` | `metrics.compute_case_metrics` (pair metrics, parts, claims) |
| `get_limits(scope, ad)` | `limits.select_case_limits` + LimitReading |
| `get_ab_comparisons()` | `retrieval` + comparison engine (arm metrics, AuditReading) |
| `get_video_segments(ad)` | `retrieval.get_video_segments` |
| `get_reference(delivery_id)` | `retrieval.get_reference_evidence` (benchmark questions) |
| `get_peers()` | `retrieval` peer benchmarks + `comparability_check` |
| `calc(name, args)` | any §2.3 calculator |
| `fill(order, exclusions, holds)` | greedy whole-dollar fill for a ranking the planner chooses, with caps and budget applied. The model chooses; the code computes the amounts |
| `submit_plan(plan)` | the verifier; returns corrections |

**Plan JSON:** `allocations[{ad, scope, amount, rule_refs[]}]`, `rejected[{ad, scope, reason_code}]`, `comparisons[{comparison_id, verdict, attribution}]`, `proposed_test` or `null`, `creative_recommendations[{ad, change, verdict_ref}]`, `answers[{sub_question_id, answer, fact_keys[]}]`, `reasons[]`.

**Verifier** (deterministic, `agent/verifier.py`, built on `allocator.py`):

1. **Hard rules: correct or reject.**
   - Reject: an ineligible scope, a non-campaign or peer ad, a primary not `confirmed`, `meets_limit` not true, net ≤ 0 (`net_value`), a non-fundable limit row, a creative requirement without a `present: yes` verdict, or an unknown ID.
   - Correct: clamp the amount to min(ad cap, scope room, budget left); floor to whole dollars; recompute `unallocated_budget_usd` (never taken from the plan); recompute test cost, `available_for_test_usd`, `fits_budget` and `fits_deadline` with the calculators.
2. **Reference fill.** The verifier always computes the v5 reference fill (rank by objective, R32 tie order, greedy). If the corrected plan differs, each difference must cite a `rule_ref` to a validated `extra_rule` whose kind the verifier can check (`verifier.CHECKABLE_KINDS`): `min_outcomes`; `hold_for_test`; `block_quote` (whole blocks: each qualifying pair whose selected limit row states `block_quote_usd` books exactly that block or nothing; a pair without a limit-row price takes the rule span's dollar amount when the span holds exactly one, for the ads the question names or every qualifying pair if it names none); `leave_open_if` (the condition is evaluated on the subject's facts, i.e. each qualifying pair itself or `subject_ad_id`'s pairs, qualifying or not; the effect applies to `target`, i.e. each pair, an ad, or `"all"`. `require` keeps only the targets where the condition holds, and an unknown fact does not hold. `exclude_pair` drops the targets where it holds, and an unknown fact leaves them in. `hold_all` holds the whole budget only if the condition holds on every eligible pair (campaign ad, eligible scope, qualifying or not; "neither offers X"), and an unknown fact is not a hold. A subject whose pairs disagree is refused unless `scope_id` narrows it); `max_options` (keep at most n qualifying pairs that no other rule excluded, the smallest n winning: the first n in rank order, or, when all of them are fixed `block_quote` blocks, the subset that fits and maximizes the projected objective total, i.e. floor(block ÷ spend × outcomes) or block ÷ spend × net, ties to rank order; a judgment no sample covers, `code/docs/conditional_rules.md`); `recommend_if` (no change to the fill: the condition on the subject's facts, by default `target_ad_id`'s own, read on its pair in an eligible scope when no `scope_id` is given (refused unless that is exactly one pair; a settled 0 with reason `zero outcomes` is a known 0, a pending count unknown), goes to `VerifiedPlan.recommend_inputs` `{holds, subject, target}` for phase 6's `creative_recommendations` / `comparisons_json`); `test_price` (**not a hold**, §2.1 and R29: cost = per_arm × arms + fees, with arms = 2 if not stated, refused if a selected limit row prices the test differently; the fill is unchanged, and `VerifiedPlan.test_inputs` carries `estimated_cost_usd`, `available_for_test_usd` = budget − rollout and `test_shortfall_usd` for `comparisons_json`, phase 6). `reference_delivery` is evidence, not an allocation rule. If the check passes, the deviation is accepted. Otherwise the reference allocation is used and the part is marked `overridden`.
3. **One revision round.** The corrections go back to the planner (the revision call in `oneshot`, the `submit_plan` result in `tools`), which may resubmit once, and only when there was a correction. After that, the verifier's corrected plan is final.
4. **Trace:** every correction is recorded as `{part, kind: corrected / rejected / overridden / accepted_deviation, before, after, rule}`. The evaluator reports plan-vs-reference agreement and correction counts per type.

The verified plan, not the model output, feeds the facts packet and the builders. With the model off, the reference fill is the plan.

#### 2.6.4 Writer and evaluator

- **Writer** (v7: samples, 5 cases per call; the scored rationale is a template unless spare quota allows 25 cases per call). Input per case: the facts packet, the verified plan (with its corrections) and the planner's reasons and answers. It writes `rationale`, A/B `finding`, `creative_recommendations` text and `proposed_change`, and must answer every RequestSpec sub-question. The number-in-facts validator (R20, R28) runs on each field of each case, against that case's facts only; a failing field falls back to its template. To save quota, the writer can run as the planner's final turn (same conversation, after the verifier's feedback). It is then still validated as a separate step.
- **LLM judge** (evaluator, never changes output): it sees the request, the RequestSpec, the facts packet, the verified plan, the output row and the deterministic check results. It scores `evidence_cited`, `consistent_with_facts`, `answers_all_sub_questions` and `decision_justified` (1–5 each) and lists `issues[]`. Finished cases are batched (5 per call), because the judge can't change answers. v7: the judge runs on the 37 samples on the comparison model (model B, its own quota), which also reduces self-preference.
- **Comparison report** (`evaluation/comparison.md`):
  - regex vs LLM agreement per interpretation field (type, each `extra_rule` kind, each limit-reading field, gate effect, each audit flag), with every disagreement listed (text hash, both readings, which was used);
  - model A vs model B on the static passes and VLM verdicts (agreement, latency, tokens);
  - plan vs reference fill (agreement, corrections by kind).

#### 2.6.5 Hardcoding guard

- No case IDs and no dataset-specific answers in agent code or prompts. `tests/test_hardcoding.py` scans every text file under `agent/` (code, comments, strings and prompt files; not `tests/`) for `case_\d+`, and checks that agent code never imports `scripts` or `tests`. Case lists and worked examples live in `tests/` and `docs/` only.
- Phrase lists live only in the regex baseline modules (`rules`, `extract`, `limits.parse_reason`, the gate phrase map, `audit`). New v6 modules (`interpret`, `vision`, `planner`, `verifier`, `allocator`) read text through the interpretation layer's schemas. A test checks that they don't import the baseline modules' pattern tables directly.
- The `scripts/` reports (e.g. `twin_ties.py`) are development listings, not part of the run path.

---

## 3. Run loop built for a 20-RPD free tier (v7, R45)

Free-tier limits for `gemini-3.8-flash` on this project: **5 RPM, 250,000 TPM, 20 RPD**. The run is shaped around the RPD. The model is called only for **static, batchable inputs** on the scored run. The per-case model stages run on the **37 samples only**, batched.

```mermaid
flowchart TD
    S["python3 code/main.py<br/>--llm off|interpret, --dry-run, --resume,<br/>--stage, --max-calls, --daily-cap, --model, --cases"] --> L1["Load data once"]
    L1 --> DRY{"--dry-run?"}
    DRY -- yes --> PL["Print planned batches, est. tokens per batch,<br/>calls per stage, day-by-day plan<br/>(no key, no call)"]
    DRY -- no --> P1["Stage 1: interpretation layer<br/>uncached distinct texts only, packed batches<br/>(regex baseline computed alongside)"]
    P1 --> P2["Stage 2: VLM creative check<br/>uncached (creative, requirement) units,<br/>several creatives per call"]
    P2 --> CAP{"daily cap, --max-calls<br/>or 429 after backoff?"}
    CAP -- yes --> STOP["Save queue (attempts, errors), write table + conflicts report,<br/>exit 0; --resume after midnight Pacific"]
    CAP -- "no, caches complete" --> L2{"Next case (500 scored + 37 samples)"}
    L2 --> L4["Core: metrics, limits, creative check<br/>(catalog baseline + cached VLM verdicts)"]
    L4 --> L5["rules_plan: fill with validated, checkable extra rules<br/>→ verifier (0 calls)"]
    L5 --> L6["Builders + template text → validator"]
    L6 --> L7["traces/case_id.json"]
    L7 --> L2
    L2 -- done --> OUT["output.csv (0 new calls once the caches are filled)"]
    OUT --> SMP["Samples only (phases 6–7): planner oneshot / tools, writer,<br/>5 cases per call → verifier → validator per case<br/>judge on model B, batched"]
    SMP --> EV["Evaluator: checks + judge + comparison report"]
```

**Client path** (`agent/llm/client.py`), for every request: per-item cache lookup → daily counter `reserve()` (persistent, `code/runs/llm_quota.json`, per model, reset at midnight America/Los_Angeles; refuses past `DAILY_CAP` = 18) → RPM/TPM sliding-window limiter → HTTP with the key in the `x-goog-api-key` header → on 429 (rate limit) or 503 (model overloaded), **one** backoff (`retryDelay` or 30 s) and one retry, which is counted again → a second 429/503 stops the stage. No other automatic retries. Pinned settings: model `gemini-3.8-flash`, temperature 0, thinking level low, JSON output against a `responseSchema`, low media resolution for the VLM.

**Which stages call the model:**

| Stage | Input | Runs on | Batching | Calls (dry run) |
|---|---|---|---|---|
| 1 Interpretation | 366 questions, 263 limit reasons, 166 definitions, 205 audit texts (distinct, static) | scored + samples | packer: ≤ 80–100 texts per call, ≤ 60k est. input / **16k** est. output tokens | 19 (question 9, limit 5, definition 2, audit 3) |
| 2 VLM creative check | 60 creatives, 113 (creative, requirement) units the catalog baseline leaves `unclear` | scored + samples | ≤ 10 creatives per call, ≤ 14 MB inline media, all requirements of a creative grouped under it | 6 (1 done) |
| 3 Planner `oneshot` / `tools` | one case packet each | **37 samples only** | 5 cases per call, no two cases of one campaign | 8 / 24 (3 turns) |
| 4 Writer | facts + verified plan | **37 samples only** | 5 cases per call | 8 |
| 4b Writer, scored rationale | facts + verified plan | 500 scored, **only if spare quota** | 25 cases per call | 20 (optional) |
| 5 Judge | finished sample cases | 37 samples | 5 cases per call, on **model B** (own quota) | 8 |
| Model B comparison | stages 1–2 | as stages 1–2 | same batches | 25 |

**The scored run.** Scored allocations come from the deterministic fill with **verified extra rules** and **VLM verdicts**: `verifier.rules_plan` applies every validated rule of a checkable kind (`min_outcomes`, `hold_for_test`, `block_quote`, `leave_open_if`, `test_price`) from the question's cached reading, cites them all, and the verifier re-checks the plan like any other. The creative check is the catalog baseline plus the cached VLM verdict for what the baseline leaves `unclear` (§2.6.2). Once the stage 1–2 caches are filled, the scored run makes **0 new calls**. The scored rationale stays a template unless spare quota allows the batched writer (25 cases per call, validated per case).

**Batching rules.**

1. **Per-item cache** keyed by (model, prompt version, item hash). Each item (a text reading, or one verdict per requirement of a creative) is cached on its own, even when it came from a batch. So re-batching never re-spends a call, and a new requirement on a known creative sends only that requirement.
2. **Packer** (`agent/llm/batching.py`): first fit under `max_items` and the input-token, output-token and media-byte targets. With groups (campaigns), the most frequent groups are placed first, and two items of one group never share a batch.
3. **Failures are per item, never per call.** An item whose reading fails validation, or is missing from the response, is queued for the **next** batch with its validation errors. It is never retried in an immediate call of its own. After 2 attempts it falls back (regex reading or catalog verdict) and the ledger records `fallback`. A non-JSON response spends the call and re-queues every item in it the same way.
4. **Daily cap.** The runner stops cleanly at the cap (exit 0), saves the waiting items with their attempts and errors to `code/runs/llm_queue.json`, and `--resume` continues from there the next day. `--max-calls N` stops after N real calls (used to approve a single batch).
5. **Dry run.** `--dry-run` prints, per stage, the batches still to send (items, units, estimated input/output tokens, media bytes) and the calls, then the day-by-day plan (§6.1). It needs no key and makes no call.
6. **Usage ledger** per stage (`code/runs/llm_usage.jsonl`): fresh calls with token counts (input, output, thinking, per modality), cached replays with each entry's stored share of its batch's usage, failures and fallbacks. `usage_report.md` is built from it (R10).

**R19 relaxed for the sample-only planner and writer (R45).** R19 was "one case per prompt", because a shared prompt could leak later evidence into an earlier case of the same campaign. With 20 RPD, the planner and writer run 5 sample cases per call under these rules:

- **No two cases of one campaign in a batch.** Same-campaign cases are the ones whose `as_of` windows overlap, so this removes the leak path R19 was about. The 37 samples (30 campaigns) still pack into 8 batches.
- **Delimited packets.** Each case's packet sits inside its own `<case id="…" as_of="…">…</case>` block, built only from that case's `as_of`-filtered facts. The prompt says to use only that block for that case, and each answer must carry its case ID.
- **Validator per case.** The number-in-facts validator (R20) runs on each case's fields against **that case's facts packet only**. A number that only appears in another case's packet fails, and the field falls back to its template. The verifier also runs per case.
- **The judge** may batch freely, because it never changes an answer.

The scored run keeps one case per unit of work. It makes no per-case model call at all, except the optional batched rationale writer, which follows the same four rules.

### 3.1 Model configuration

| Setting | Value | Why |
|---|---|---|
| Model ID | `gemini-3.8-flash` (pinned in `agent/llm/config.py`) | Stable (not preview), Flash-class, accepts text, image, video and PDF, available on the free tier |
| Avoid | `*-latest` aliases, `*-preview`, Pro/Gemini 4 models | Aliases change under you; preview models have tighter limits; Pro and Gemini 4 aren't on the free tier or burn quota fast |
| Thinking level | low for every stage (the planner may move to medium on the samples if the quota allows) | Thinking tokens count as output and use quota |
| Temperature | 0 | Reproducible cache keys and outputs |
| Output | `responseMimeType: application/json` with a `responseSchema` per stage | Schema-checked JSON; enums from the code's vocabularies |
| Media | images and videos inline (base64), several creatives per call, ≤ 14 MB raw media per call; `MEDIA_RESOLUTION_LOW` | The 24 creative-check videos are 6–54 s and ≤ 3.8 MB each, so no upload step is needed |
| Comparison model (model B) | a second Flash-class model with its **own** free-tier quota; set in `config.COMPARISON_MODEL_ID`. `python3 code/main.py --list-models` lists the key's models (2026-12-13: Flash-Lite text models `gemini-3.5-flash-lite`, `gemini-3.1-flash-lite`; no 3.8 Flash-Lite text model); not set until its RPD is known | Runs the stage 1–2 comparison and the judge without spending the main model's RPD |
| Fallback model | none for the scored run | One model keeps the run reproducible. `usage_report.md` reports every model used, per stage |
| Rate limits | **5 RPM, 250,000 TPM, 20 RPD** (free tier, per model, per project); `DAILY_CAP` = 18, with 2 spare | RPD resets at midnight Pacific; the persistent counter refuses call 19 |
| Key | `GEMINI_API_KEY` from the environment or the repo-root `.env`, sent only in the `x-goog-api-key` header | Never logged, never in a URL, never in `code.zip` |
| Cost in `usage_report.md` | actual = $0 (free tier); **estimated** = tokens × paid rate at the time of the run | The report asks for estimated cost, which still needs a rate |

Free-tier prompts may be used to improve Google's products. The dataset is synthetic and contains no secrets, so this is acceptable here. Never send `.env` contents or local paths; media go under opaque labels (`creative_<hash>`), not file names.

### Validator: numbers in model text

1. Extract tokens from each model-written field: money (`$12`, `$6.50`), percentages and pp, plain counts, number words zero–twenty ("one", "four"), dates (`Jun 8`, `2026-06-08`) and timestamps (`00:03–00:04`). The writer prompt asks for digits.
2. Normalise each token and look it up in the facts packet (values, calculator outputs, the request row, citable timestamps), allowing ±0.01 for rounding and also matching the value rounded to whole numbers.
3. Any token not found → replace that field with its template and record `{field, token}` in `validator.replaced`.
4. Also check that each `source_id` in the text or evidence refs exists in the case's retrieved rows.

### Trace schema (`traces/<case_id>.json`)

```text
case_id, run_id, as_of, mode (off | interpret | full)
interpretation: per field {llm, regex, used, agree, fallback_reason} for the question,
                the case's selected limit rows, gated definitions and audit texts (by text hash)
creative:     [{ad_id, media, requirement, present, evidence, timestamp, cache_hit}]
planner:      mode (oneshot | tools), turns [{n, tool_calls [{tool, args, row_ids_returned}], tokens}],
              plan (raw JSON), revision (raw JSON or null)
verifier:     reference_fill, corrections [{part, kind, before, after, rule}], final plan
tool_calls:   [{tool, args, row_ids_returned, filtered_out: {after_as_of, ineligible, peer}}]
facts:        per ad × scope metrics with status, pooled delivery IDs, mixed-pool flag
calculators:  {key: value} for each calculator run
decision:     qualify/reject reason per pair, rank order, caps applied, allocations
comparisons:  analyzed arms + attribution verdict, proposed test cost/timing
llm_calls:    [{role, model, cache_hit, input_tokens, output_tokens, latency_ms}]
validator:    checks run, numbers not found, fields replaced by template
judge:        scores + issues (added by the evaluator)
output_row:   the 8 CSV cells
```

---

## 4. Evaluator

```mermaid
flowchart LR
    T[("traces/*.json")] --> E1["Evidence checks<br/>right scopes, nothing after as_of,<br/>source IDs exist, right event, gate applied"]
    O["output.csv"] --> E1
    T --> E2["Reasoning checks<br/>re-derive metrics independently,<br/>A/B credit matches design,<br/>test cost and timing, text numbers in facts"]
    T --> E3["Decision checks<br/>eligibility, caps, budget sum,<br/>secondary limit, net > 0, fill order"]
    O --> E0["Contract checks<br/>header, 500 case IDs, JSON fields"]
    E0 --> V
    E1 --> V["Verdict per case<br/>pass / warn / fail + reasons"]
    E2 --> V
    E3 --> V
    T --> J["LLM judge (v6)<br/>reasoning quality, sub-questions answered"]
    J --> V
    T --> CMPR["Comparison report (v6)<br/>regex vs LLM, model A vs B,<br/>plan vs reference"]
    CMPR --> MD
    V --> MD["evaluation/evaluation.md"]
    S[("sample_output.csv")] --> RG["Sample regression<br/>37 cases, fixed criteria"]
    O2["code/runs/sample_output.csv"] --> RG
    RG --> MD
```

The evaluator re-derives metrics with **its own** SQL rather than importing `retrieval.py` or `metrics.py`, so it catches agent bugs instead of repeating them.

v6 additions to `evaluation.md` (one verdict per scored case is unchanged):

- **Judge scores** per case next to the deterministic verdict. A case whose deterministic checks pass but whose judge score is ≤ 2 on any axis is listed as `warn`. The judge cannot turn a deterministic `fail` into a pass.
- **Comparison summary**: regex-vs-LLM agreement per field, model A vs B agreement, and plan-vs-reference agreement, with a link to `comparison.md` for the full disagreement lists.
- **Mode table**: the same deterministic checks and the sample regression for `--llm off` and `--llm full`, so the report shows what the model layer changes.

### Sample-regression pass criteria

A sample case **passes** only if all of these hold. Text fields (`rationale`, `finding`, `detail`, `proposed_change`) are not compared.

| Check | Rule |
|---|---|
| Allocations | Same set of (ad_variant_id, scope_id, allocation_usd), exact |
| Unallocated | `unallocated_budget_usd` exact |
| Statuses | Each (ad, scope) in the sample's `decision_metrics` has the same primary and secondary `status` |
| Limit check | Same `meets_limit` (true / false / null) per pair |
| Metric values | primary and secondary `value`, `spend_usd` and `qualifying_outcomes` within ±0.01 |
| Source IDs | Every `source_id` the agent emits exists in the DBs or is the request `case_id` |

Reported per case and as totals (target: 37 of 37 before the Gemini layer is built). Missing or extra `decision_metrics` pairs are listed as warnings.

---

## 5. Proposed `code/` layout

```text
code/                        # = the root of code.zip (no code/ prefix); extracted into <repo>/code/ next to dataset/
├── main.py                  # entry point: python3 code/main.py [--llm off|interpret] [--interpret llm|regex] [--dry-run] [--resume] [--stage ...] [--max-calls N] [--cases ...] [--list-models]
├── requirements.txt         # standard library only (nothing to install)
├── .env.example             # GEMINI_API_KEY=  (real .env never zipped)
├── README.md                # setup, extraction into code/, run commands (phase 7 adds evaluator, comparisons, costs)
├── docs/
│   ├── architecture.md      # this file
│   ├── phase1_twin_ties.md  # generated by scripts/twin_ties.py
│   ├── phase2_measurement_definitions.md  # generated by scripts/phase2_listings.py
│   ├── phase2_audit_text.md # generated by scripts/phase2_listings.py
│   ├── interpret_review.md  # v7: reviewed interpretation conflicts (item ID → prompt fixed / regex error)
│   └── conditional_rules.md # v7: conditional sentences in the scored questions by shape → leave_open_if v3 encoding
├── scripts/
│   ├── twin_ties.py         # phase-1 report: twin-ad ties without a model
│   ├── phase2_listings.py   # phase-2 listings: definitions + A/B audit text
│   └── package.py           # v7: stage + zip code.zip, files at the archive root (includes traces/; excludes runs/, caches, .env, keys)
├── agent/
│   ├── loader.py            # SQLite + CSV + brief parsing
│   ├── retrieval.py         # as_of-filtered tools incl. ab_tests, video segments, ads, peers
│   ├── measurement.py       # measurement_definition / window gate → status, placeholder fallback
│   ├── audit.py             # ab_tests audit text → flags (used by the audit_gate handler)
│   ├── extract.py           # question-text extraction (reference delivery IDs, later rule terms)
│   ├── metrics.py           # pooling (mixed rule), primary/secondary values, limit check (phase 3)
│   ├── limits.py            # ad_limits selection (latest applicable row), dollar cap, reason → requirement + test terms
│   ├── readings.py          # v7: which reading the core uses (--interpret llm|regex): agree / reviewed / regex; per-case lookup log
│   ├── rules.py             # two-pass question taxonomy (§2.5): regex baseline for RequestSpec.type
│   ├── interpret/           # v6: LLM interpretation layer (§2.6.1) (phase 5)
│   │   ├── schemas.py       # RequestSpec, LimitReading, DefinitionEffect, AuditReading: Gemini schemas + validators (span check)
│   │   ├── layer.py         # distinct texts → batched stage specs; {llm, regex, used, agree} table; conflicts report
│   │   └── baseline.py      # adapters: rules / extract / parse_reason / gate map / audit → same schemas
│   ├── vision.py            # v6: VLM creative check: creatives × grouped requirements, verdict validation, provider (§2.6.2) (phase 5)
│   ├── creative.py          # Requirement, CreativeVerdict, CreativeVerdictProvider interface (phase 4)
│   ├── creative_baseline.py # catalog-only verdicts for --llm off: CTA, media kind/count, quoted phrases (phase 4)
│   ├── allocator.py         # qualify (reason codes), rank by objective, R32 tie order, greedy whole-dollar fill (reference fill + fill tool)
│   ├── pipeline.py          # one case end to end: allocator → plan → verifier → builders + trace (phase 4)
│   ├── verifier.py          # v6: recompute, hard rules, correct / reject, deviation checks (§2.6.3)
│   ├── tools.py             # v6: function declarations → core functions, row IDs returned
│   ├── planner.py           # v6: per-case planner: oneshot (1 call + 1 revision if corrected) or tools (≤ 4 turns)
│   ├── comparisons.py       # A/B arm results, attribution, test cost + timing
│   ├── calculators.py       # pp cushion, +1 stress, outcomes/$100, net/$, min-outcome, test shortfall
│   ├── facts.py             # facts packet assembly (the only number source for text)
│   ├── builders.py          # JSON columns per builder spec
│   ├── templates.py         # rationale + text templates per question type (fallback)
│   ├── text_writer.py       # v6: LLM writer (or the planner's final turn)
│   ├── validator.py         # number-in-facts check, IDs, contract checks, per-field fallback
│   ├── trace.py             # trace schema writer
│   ├── writer.py            # output.csv (UTF-8, LF, compact JSON)
│   └── llm/                 # phase 5 (R45)
│       ├── config.py        # pinned model, temperature 0, low thinking, 5 RPM / 250k TPM / 20 RPD, cap 18, targets
│       ├── client.py        # Gemini client (x-goog-api-key, JSON schema output, one 429/503 backoff) + FakeClient
│       ├── quota.py         # persistent daily counter (code/runs/llm_quota.json, midnight Pacific) + RPM/TPM limiter
│       ├── cache.py         # per-item disk cache by (model, prompt version, item hash); stores the usage share
│       ├── batching.py      # packer, stage runner (re-queue to the next batch, fallback, stop at cap, --resume queue)
│       ├── ledger.py        # usage ledger per stage (code/runs/llm_usage.jsonl)
│       ├── plan.py          # day-by-day call plan for --dry-run (§6.1)
│       ├── prompting.py     # versioned prompt loader
│       └── prompts/         # interpret_*.md, vision.md (phase 5); planner.md, writer.md, judge.md (phases 6–7); no case IDs
├── evaluation/
│   ├── main.py              # runs all checks, writes the reports
│   ├── checks.py            # independent SQL re-derivation
│   ├── regression.py        # sample pass criteria
│   ├── judge.py             # v6: LLM judge (batched, never changes output)
│   ├── compare.py           # v6: regex vs LLM, model A vs B, plan vs reference
│   ├── applied_rules.py     # v7: question rules applied in the scored run → applied_rules.md
│   ├── applied_rules.md     # generated: item ID, kind, span, args, change vs reference fill and vs --llm off
│   ├── interpret_conflicts.md  # generated: regex vs LLM readings, conflicts
│   ├── interpret_notes.md   # hand-written reviewer findings on the conflicts (not review rows)
│   ├── evaluation.md        # generated
│   ├── comparison.md        # generated (v6)
│   └── usage_report.md      # generated
├── runs/                    # NOT in code.zip: model cache, daily quota, usage ledger, re-queue file, measured media tokens, sample outputs and traces
├── traces/                  # in code.zip (SUBMISSION.md: scored agent traces): one JSON per scored case, regenerated by the run; scanned for absolute paths, the username and key-like strings
└── tests/
    ├── test_samples.py      # 37-sample regression
    ├── test_metrics.py      # pooling incl. mixed settled/pending (case_58 pair), 270-object sample regression
    ├── test_measurement.py  # gate no-misfire on samples + synthetic rows + 537-request sweep (phase 2)
    ├── test_audit.py        # audit-text flag counts (phase 2)
    ├── test_calculators.py
    ├── test_loader.py       # read-only DBs, requests, briefs (phase 1)
    ├── test_retrieval.py    # as_of cutoff + restatement sweep over all 537 requests (phase 1)
    ├── test_limits.py       # selection rule, caps, reason parser (phase 1)
    ├── test_twin_ties.py    # twin-tie report invariants (phase 1)
    ├── test_taxonomy.py     # all 500 scored cases classified; expected type counts (baseline)
    ├── test_hardcoding.py   # no case_\d+ anywhere under agent/; agent never imports scripts/tests (v6)
    ├── test_verifier.py     # hard rules, corrections, deviation checks on synthetic plans (v6)
    ├── test_allocator.py    # reason codes, ranking + tie order, fill tool, creative baseline, worked fills, sweep (phase 4)
    ├── test_output_contract.py  # header, 500 case IDs, JSON cells, whole dollars, budget sum, eligibility (phase 4)
    ├── synthetic.py         # synthetic requests / pairs / cases for allocator and verifier tests
    ├── test_interpret.py    # schema + span validation, baseline adapters, batched stages, table + conflicts (phase 5)
    ├── test_llm.py          # quota, rate limiter, client (fake transport), cache, packer, runner, ledger, day plan, dry run (phase 5)
    ├── test_vision.py       # grouping, opaque labels, wrong-file rejection, narrowing, token measurement, provider rule, slot window (phase 5)
    ├── test_rule_kinds.py   # question schema v3 + verifier: leave_open_if require/exclude_pair/hold_all with subject/target, test_price (no hold, test_inputs), block_quote from the limit row (v7)
    ├── test_readings.py     # review file, agree/reviewed/regex choice, gate effects, frozen VLM input, 270/37 on LLM readings (v7)
    └── test_packaging.py    # code.zip contents listed from a temp build: files at the root, traces included, runs/ excluded; leak scan of every staged text file (v7)
```

`handlers/` (one module per question type) is dropped in v6: the planner decides what each case needs, and type-specific numbers come from calculators it calls.

---

## 6. Build order (v7; key needed from phase 5)

1. **Schemas, loader, taxonomy.** *(done)* `loader.py`, `retrieval.py` and `limits.py`, plus the two-pass classifier (now the baseline).
2. **Measurement gate and limits.** *(done)* Gate phrase map, audit flags, reason parser (now the baseline).
3. **Metric engine.** *(done, including the R44 follow-up)* 270/270 sample metric objects; signed-reservation terms 10/10.
4. **Allocator + verifier (deterministic, no key).** *(done; see the phase 4 notes)*
   - `allocator.py`: reproduce case_01 ($55 / $110 / $15), case_02 ($77 / $77 / $17), case_16 ($30 + $45 in `scope_93`, $89, $36 left) and case_26 ($25 + $50 in `scope_70`, $87, $0 left).
   - Minimal builders for `allocations_json`, `decision_metrics_json` and `unallocated_budget_usd`, so the 37-sample regression runs on the reference fill (target 37/37).
   - `verifier.py` with `verify(plan)` and the hard rules, tested on synthetic plans (ineligible pair, over-cap amount, net ≤ 0, missing verdict, unjustified deviation).
   - `--llm off` produces a full, valid `output.csv` from here on.
5. **Interpretation layer + VLM check (key needed).** *(built and tested offline, 0 real calls; see the phase 5 notes)*
   - `llm/` client, quota, cache, packer, ledger, dry run; schemas and span validators (fake client only in tests).
   - Stage 1 over all distinct texts (13 calls), with the regex adapters giving the same schemas, and the first conflicts report.
   - Stage 2 over 60 creatives / 113 units (6 calls); the first batch measures tokens per image and per video second.
   - Acceptance gate §2.6.1 (samples still pass, ≥ 98% validate, conflicts reviewed). Real calls only after approval, per the §6.1 day plan.
6. **Planner/verifier loop.**
   - Calculators and the comparison engine as tools, `tools.py`, `planner.py`, the facts packet.
   - Run on the 37 samples only (R45), 5 cases per call, in both modes (`oneshot` and `tools`: verifier corrections, plan-vs-reference agreement and calls reported). The scored cases use `rules_plan` and make no planner call.
7. **Writer + evaluator.** Templates (fallback), the writer, the validator and full builders; then the evaluator with deterministic checks, judge and comparison report, and the off vs full mode table.
8. **Final full run.** One invocation of `--llm interpret` for the scored output (cache replays only, R45), the sample stages from their caches, then `evaluation.md`, `comparison.md`, `usage_report.md`, README and packaging.

### 6.1 Model-call plan (free tier, day by day; v7, R45)

Limits: 5 RPM, 250,000 TPM, **20 RPD per model**. **At most 18 real calls a day** per model (`DAILY_CAP`), keeping 2 of the 20 spare. Of the 18, stages are planned at ≤ 16 and 2 are reserved for batches that carry re-queued items (`REQUEUE_RESERVE`). The plan below is the output of `python3 code/main.py --llm interpret --dry-run` with empty caches. "Day" means a day with fresh quota, not a fixed calendar date: the sample-only stages start once phases 6–7 are built.

**Static stages (scored + samples), from the dry run:**

| Stage | Items → units | Batches | Est. tokens per call (in / out) |
|---|---|---|---|
| `interpret_question` (prompt v2) | 366 texts | 9 (8 × 45 + 6) | ~7–8k / ~16k (last: ~3k / ~2k) |
| `interpret_limit` | 263 texts | 5 (4 × 64 + 7) | ~5–7k / ~16k (last: ~2k / ~2k) |
| `interpret_definition` | 166 texts | 2 (100, 66), **done** | actual 6.1k / 5.3k and 4.5k / 3.6k |
| `interpret_audit` | 205 texts | 3 (80, 80, 45), **done** | actual 14.0k / 8.0k, 14.1k / 10.8k, 8.3k / 6.4k |
| `vision` | 60 creatives → 113 units (3 copy-only, 24 with video, 1 eight-image gallery) | 6 (≤ 10 creatives, 2–4 MB media); batch 1 **done** (20 units) | batch 1 actual 9.3k / 2.1k; the rest ~7–14k / ~2.2k with measured tokens |
| **Static total** | | **25 calls (6 done, 19 left)** | |

Output tokens, not input, bound the interpretation batches: the packer caps estimated output at **16k per call** (`BATCH_OUTPUT_TOKENS`), half of `MAX_OUTPUT_TOKENS` 32,768, which also counts thinking tokens, so a long reading is not cut off and the call wasted (v7 follow-up; at 28k the question and limit stages took 5 and 3 calls, now 9 and 5). Actual output per item so far: definition ~53 tokens (estimate 60), audit ~100–135 (estimate 150). **Measured media tokens** (first VLM batch, low media resolution, `code/runs/llm_measured.json`): **258 tokens per image** and **91 per video second** (planning values were 1,100 and 300). With these, VLM calls are bound by the 10-creatives-per-call limit, not by tokens or bytes.

**Sample-only and optional stages (phases 6–7, planned):** 37 samples → 8 batches of ≤ 5 cases, no two cases of one campaign. Planner `oneshot` 8, revision ≤ 3 (assumes ≤ 30% of cases corrected, re-batched 5 per call), writer 8, planner `tools` 24 (8 batches × ≤ 3 turns), judge 8 on model B. Optional scored rationale writer: 500 ÷ 25 = 20.

**Day-by-day plan** (≤ 16 planned + 2 requeue reserve = 18; 2 of the 20 RPD stay spare):

| Day | `gemini-3.8-flash` | Calls | Model B (own quota) | Calls |
|---|---|---|---|---|
| 0 (2026-12-12, done) | interpret: definition 2, audit 3; vision 1 (measured media tokens) | 6 | — | 0 |
| 1 | interpret: question 9, limit 5; vision 2 | 16 | comparison: question 9, limit 5, vision 2 | 16 |
| 2 | vision 3 · planner `oneshot` 8 · revision 3 · writer (samples) 2 | 16 | comparison: vision 3 | 3 |
| 3 | writer (samples) 6 · planner `tools` 10 | 16 | — | 0 |
| 4 | planner `tools` 14 · *optional* scored writer 2 | 16 | judge (samples) 8 | 8 |
| 5–6 | *optional* scored writer 16 + 2 | 18 | — | 0 |

- **After day 2 the scored output is complete:** the stage 1–2 caches are full, so the scored run (`--llm interpret`) makes **0 new calls**, and every later rerun is a cache replay.
- **Stopping and resuming:** a day that hits the cap stops cleanly and saves the queue; `--resume` continues the next day. A stage can be split across days at any batch boundary.
- **Approval before spending:** no real call is made without an explicit approval. A single batch runs with `--max-calls 1` (for example the first VLM batch, to measure tokens before the rest of stage 2).
- **Reductions if a day is lost:** drop the optional scored writer (−20), run `tools` on half the sample batches (−12), and skip the model-B vision comparison (−6). Each reduction is noted in `usage_report.md`.
- **Final run:** one invocation of `--llm interpret` for the scored output (cache replays only), and the sample stages from their caches. `usage_report.md` reports fresh calls, cached replays (with their stored token shares) and fallbacks per stage and model (R10).

## Implementation notes (phase 1)

Where the code differs from, or adds to, v5. **Test command (the only one):** `cd code && python3 -m unittest discover -s tests -v`.

- **8 tables + `case_` from the CSV.** The dataset ships 8 SQLite files; the ninth source-ID prefix (`case_`) comes from the request CSV.
- **Limits before qualification.** `limits.select_case_limits` runs first; the selected row supplies the cap, the no-fund block (21 pairs: $0 cap or capacity 0), the creative requirement and any test terms. Totals match v5: 424 pairs, 184 superseded, 116 reported after `as_of`, 68 effective after the deadline; no selected row is provisional or next-window.
- **Taxonomy counts differ from the §2.5 table in six types** (500/500 still classified, no residue). `test_pricing` 21 (v5 15: seven free-form "signed quote / production note / timeline" questions are now test_pricing), `ab_readout` 18 (22), `audit_gate` 10 (12), `language_ab` 4 (6), `ab_readout_freeform` 12 (11), `creative_compliance` 46 (45). Template-sentence types (`test_pricing`, `block_quote`, `net_value_lead`) are pass 1. Every multi-match, including pass 1 + pass 2, needs an entry in `rules.PRECEDENCE` (3 entries, 23 cases); losing types stay on `Classification.facets`. The pinned counts live in `tests/test_taxonomy.py`.
- **Sample questions are not in the taxonomy** (36 of 37 match no type; case_24 is creative_compliance). `classify` returns type `None` for them and `rules.handler_key` maps that to `rules.DEFAULT_HANDLER` (`"default"`): plain allocation with no type-specific calculators.
- **The core never branches on question type.** Loader, retrieval, metrics, limits, allocation and the output/trace builders take the request and the data only; they must not import `rules` or read the classification (a test checks loader, retrieval and limits). Only the type-specific calculators, the answer templates and the creative check use the type. So the 37-sample regression runs the same core path with type `None`.
- **Reference deliveries (benchmark_validity).** All 57 benchmark_validity questions, and no other scored or sample question, name exactly one `delivery_N` ("Use delivery_1963 as the reference extract"). `rules.extract_reference_delivery_ids` finds them; `retrieval.get_deliveries_by_id` / `get_reference_evidence` fetch them in any scope, with ad source, scope row and `reference_kind`. 40 are the client's own ads in an ineligible scope of the same case (`client`); 17 are peer ads in scopes with no case (`peer`); none is `archive`. A sweep of all 537 requests through peer and reference lookups hits no ambiguous same-date restatement.
- **Cap text vs column.** Where a selected row's reason states a cap (4 rows over all 537 requests), it equals `max_spend_usd`; the column stays the only cap.
- **Twin-ad ties (R32), `docs/phase1_twin_ties.md`:** 30 ties, one per case. The selected limit row decides **0**: both twins share the same requirement text and both are fundable. 18 placement-review ties have no limit rows; their requirement is in the question ("Placement approval requires the shipped creative to use …"). The ads catalog (CTA, copy, media count / type) breaks **25 of 30**: 9 fully verified from text, 16 broken but the survivor still needs a visual check, 5 need media inspection (case_101, 237, 257, 513, 614).
- **B-case policy without a key (R32).** In the 16 B ties the catalog eliminates one twin but cannot confirm the survivor's visual detail. With `--llm off`: the **eliminated twin is never funded**, and the **catalog survivor is not funded until a visual check passes** (its budget stays unallocated, and the rationale says a visual check is pending). A cases fund the verified survivor; C cases fund neither twin. With a key, a passing creative-check verdict releases the B survivor.

## Implementation notes (phase 2)

- **Measurement gate, `agent/measurement.py`.** 4,571 outcome rows: 166 distinct definition texts (NULL on 4,049), 50 normalized phrases, 11 phrase rules + `blank`. Effects: `usable` (blank, plain, signed/reconciled, proxy counts: status unchanged), `pending` (review open, reconciliation pending), `partial_window` (final day incomplete / partial-day export), `unavailable` (dashboard placeholder, operational dashboard export, provisional rows, planning-deck attribution). An `unavailable` latest row falls back to the newest usable row with a count in `Result.superseded` reported on or before `as_of`, and the decision records the row and why. The two real fallbacks: case_323 (export 27 on 01-29 → signed 13 of 01-28) and case_164 (export 27 on 01-29 → signed 23 of 01-26; the signed 13 of 01-30 is after `as_of`). `Dashboard placeholder` rows sit on their own funnel event, so they never shadow an outcome row. `review_open` / `reconciliation_pending` rows already have NULL counts. Sweep of all 537 requests (client scopes, peers, references): no exceptions, 0 status changes on the 37 samples; pinned counts in `tests/test_measurement.py`. Listing and per-phrase hand-check: `docs/phase2_measurement_definitions.md`.
- **Secondary window.** No brief states a window for a secondary metric (campaign_06's "seven-day activation window" is about the primary), and the samples include 3- and 4-day windows marked `confirmed`. The expected window therefore comes from the metric name (`seven_day_uninstall_rate` → 7) or an explicit argument; `partial_window` from `window_days` fires 0 times on the dataset.
- **A/B audit text, `agent/audit.py`.** Keyword map to `clean_assignment`, `contaminated`, `cross_listed`, `repeat_panel`, `eligibility_after_randomization`, `cta_difference_reported` over `assignment_method` + `changed_element` + `held_fixed`. 210 arm rows in 98 comparisons: 86 clean, 4 contaminated (ab-test_52, 219, 541, 596), 8 with a handoff-reported CTA difference. A declared CTA test ("The CTA changed from X to Y") is the treatment, not a flag. No allocation logic yet. Listing: `docs/phase2_audit_text.md`.
- **Question-text extraction, `agent/extract.py`.** `extract_reference_delivery_ids` moved here from `rules.py` (re-exported there for now). measurement, extract and audit join loader, retrieval and limits in the test that core modules never import `rules`.

## Implementation notes (phase 3)

- **Phase 2 fixes.** `GateDecision.count` returns the used row's count for `confirmed` and `partial_window` (the contract still reports a partial value); only `pending` / `unavailable` give `None`. A secondary row with a numerator and `denominator = 0` is `unavailable` ("zero denominator"); the table has no such row, so the 537-request sweep pins 0. `gate_case` now labels each gated report by the ad behind it in `cg.sources` (`campaign` / `peer` / `other_campaign`, fallback rows included) and keeps the retrieval route in `cg.groups` (`client` / `peer` / `reference`). Sweep: 6,402 client/campaign and 2,053 peer/peer rows; every named reference delivery is already reached as a client or peer delivery.
- **Audit flags added.** Four sentences phase 2 left unflagged now set flags: `audit_open` (publisher check still open) and `session_keyed_measure` (dashboard keyed to browser sessions), both only in ab-test_58; `post_hoc_adjustment` (returns team added returns to one block), only in ab-test_161; `key_mapping_mismatch` (legacy CRM household mapping), only in ab-test_596. ab-test_58 and ab-test_161 were judged clean before and are not now: 84 clean of 98. ab-test_596 was already contaminated.
- **Metric engine, `agent/metrics.py`.** `compute_case_metrics(ds, req)` returns one `PairMetrics` per (scope, campaign ad) in the case's eligible and ineligible scopes. Outcomes: `success_event`, stage `outcome`, gated; secondary: `secondary_metric`, gated. Pools sum spend, outcomes, numerator and denominator and keep every delivery and report ID. Pool status precedence: pending > unavailable > partial_window > confirmed (R21: any pending part → pending, value null, settled parts only in `parts`). Every non-confirmed metric carries a reason. `meets_limit` is set only for a `confirmed` secondary (equal passes); `fundable_metric` = confirmed primary and `meets_limit` true (eligibility, caps and net > 0 are rules, not metrics). Every other outcome row on the pair's deliveries (funnel counts, proxy and planning-deck rows) is a `claim` with report ID, count, rule and status, never the primary.
- **Net-value terms.** CSV columns first; else `extract.extract_per_ad_values` reads "$X per qualifying unit for ad_N and $Y for ad_M" (6 scored cases: 36, 44, 158, 296, 532, 569). The 10 "signed reservation" `net_value` cases (59, 145, 245, 282, 291, 343, 346, 470, 518, 626) have no value in the text; see the follow-up below.

## Implementation notes (phase 3 follow-up, v6)

- **Signed-reservation terms (R44).** `metrics.value_terms(req, limit_contribution)` takes a third source after the CSV columns and question terms: `{(scope, ad): contribution_usd}` from each pair's selected `ad_limits` row (`limits.parse_reason`). Every selected row reads "Signed account finance terms for this full $N booking. Contribution is $X per qualifying order, … before the per-order incentive", so net = (X − `incentive_cost_usd`) × outcomes − spend.
  - **10 of 10 cases resolve, 20 of 20 eligible pairs.** The 10 pairs still unavailable are the ineligible scopes (no limit row), with reason "no ad_limits contribution for this (scope, ad)".
  - Hand-checked: case_59 ad_101 (9.20 − 0.55) × 160 − 1024.20 = 359.80; case_470 ad_101 (5.85 − 0.60) × 144 − 988.47 = −232.47 (both ads negative, so case_470 funds nothing).
  - Sweep pins: `net_value` confirmed 154 → 174, unavailable 34 → 14, `fundable_metric` 1,675 → 1,695. The 270/270 sample match is unchanged. Tests: `SignedReservationTest` in `tests/test_metrics.py`.
- **Hardcoding guard (R41).** The 4 case-ID mentions in agent/ (two `extract.py` comments, two `rules.PRECEDENCE` notes) were rewritten without IDs; the cases stay listed in `tests/test_taxonomy.py`. `tests/test_hardcoding.py` added. 124 tests.
- **Sample regression.** All 270 sample `decision_metrics` objects match exactly (spend, outcomes, both values ±0.01, both statuses, `meets_limit`, names, units, operator, limit); 0 mismatches. The samples list exactly the eligible pairs; the 256 ineligible pairs we also compute stay in the trace. Sweep of 537 requests: 2,100 pairs, 10 multi-delivery, 0 mixed, no exceptions; pinned in `tests/test_metrics.py`.

## Implementation notes (phase 4)

- **Allocator, `agent/allocator.py`.** `allocate_case(ds, req, provider)` qualifies every (scope, campaign ad) pair from `metrics`; each failure adds a reason code (`ineligible_scope`, `not_campaign_ad`, `primary_not_confirmed`, `secondary_fails_limit`, `secondary_unknown`, `limit_blocked`, `net_not_positive`, `creative_no`, `creative_unclear`). Ranking: CPO ascending, net per dollar descending, outcomes per $100 descending; ties by verdict (`yes` before no requirement), then qualifying count, then ad number, then scope; `tie_broken_by` records the key. `CaseAllocation.fill(order, exclusions, holds, fixed)` is the planner's fill tool: any order, pairs to exclude, dollars held from the budget or a scope, and whole blocks (`fixed`, booked exactly or not at all). Each step records the binding limit (`ad_cap`, `scope_room`, `budget_left`). Scope caps come from `case_scopes.max_spend_usd` (missing = unlimited). No sample or scored case has a numeric tie among qualifying pairs, so `tie_broken_by` is exercised only by synthetic tests.
- **Creative verdicts, `agent/creative.py` + `agent/creative_baseline.py`.** Requirements per eligible pair: the selected limit row's `creative_requirement` and the request's "requires the shipped creative to use X" sentence (`extract.extract_creative_requirements`, 20 scored questions). The baseline provider ports only the generic parts of `scripts/twin_ties.py`: CTA (any CTA string in the ad catalog, unless negated), media kind and count from `media_path` (none / one image / gallery / video; extensions and count only, never file names), and quoted phrases vs `ad_copy`. `yes` needs every clause settled by a check (or a permission such as "may carry"); a failed check is `no`; anything else is `unclear`, with each pending clause tagged `visual` or `text`. Wording-specific checks (e.g. "caption asks how … route") are not ported. Scored sweep (eligible pairs): 977 without a requirement, 121 `unclear`, 9 `no`, 0 `yes`: every requirement has at least one visual or wording clause. B-case policy holds: the eliminated twin is `no`, the survivor `unclear` ("visual check pending"), and neither is funded.
- **Verifier, `agent/verifier.py`.** `verify(plan, ctx)` rejects unknown, duplicate and non-qualifying pairs (with the allocator's reason codes), floors and clamps amounts in plan order, always recomputes `unallocated_budget_usd`, computes the reference fill and a *justified fill* (the same fill with the cited, checkable rules applied: `min_outcomes`, `hold_for_test`, `block_quote`). If the corrected plan equals the justified fill, the rule-driven differences are `accepted_deviation`; otherwise the justified fill is used and each differing part is `overridden`. Uncheckable or unvalidated rule refs are listed in `rules_refused`. With `--llm off` the plan is the reference fill and the verifier makes 0 corrections on all 537 requests.
- **Output, `builders.py` / `writer.py` / `pipeline.py` / `main.py`.** `python3 code/main.py --llm off` writes the root `output.csv` (500 rows), `code/runs/sample_output.csv` (37) and one trace per case (`code/traces/`, `code/runs/traces/`) in about 1.5 s. `--cases` writes `code/runs/subset_*.csv` so a partial run never overwrites the submission. `decision_metrics_json` lists every eligible pair (funded, then other qualifying, then the rest); `evidence_refs_json` cites the case, eligible scopes, outcome and secondary reports, deliveries and selected limit rows of every eligible pair, and the ineligible scopes where the campaign ran; `creative_recommendations_json` and `comparisons_json` are `[]` until phases 6–7; the rationale is a template from facts. Traces carry `degraded: true` for `--llm off`.
- **Sample regression, `evaluation/regression.py` + `tests/test_samples.py`.** **37/37** on allocations (set) and `unallocated_budget_usd`, and 37/37 on decision_metrics statuses, `meets_limit` and values. No sample needed a question-text rule, so none was added. The scored set does have rules the reference fill ignores; they are left to the interpretation layer (phase 5) and cited through the verifier's checkable kinds: minimum outcomes (40 `commit_today` questions, e.g. "Require at least 9 confirmed outcomes before funding an unproven option"), whole blocks (12 `block_quote`), conditional "only if" rules (35, mostly `revise_creative`), per-arm test minimums (14 `test_pricing`).
- **`--llm off` scored output:** 434 of 500 cases fund something; 66 fund nothing. In 64 of the 66 the creative gate blocks every eligible pair (43 `creative_compliance`, 20 `placement_review`, 1 `test_pricing`). The VLM provider (phase 5) should recover most of these. The other 2 are correct as they stand: case_429 (both ads fail the secondary limit) and case_470 (net ≤ 0 for both ads, R44).

## Implementation notes (phase 5, v7)

**0 real model calls were made in this phase.** Every test uses `FakeClient`, or the real client with a fake transport. `code/runs/llm_quota.json` does not exist yet.

- **`agent/llm/`.**
  - `client.GeminiClient` posts to `v1beta/models/gemini-3.8-flash:generateContent` with the key only in `x-goog-api-key` (environment first, then the repo-root `.env`). The request carries temperature 0, `thinkingLevel: low`, `responseMimeType: application/json`, a `responseSchema` and `maxOutputTokens` 32,768, plus `MEDIA_RESOLUTION_LOW` for the VLM. It uses stdlib `urllib`, so there is no new dependency.
  - `quota.DailyQuota` counts every HTTP request (a 429 retry counts too) per model, in `code/runs/llm_quota.json`, with the day taken in America/Los_Angeles. It refuses past the cap (default 18).
  - `quota.RateLimiter` keeps a 60-second window over requests and tokens; the actual token count replaces the estimate after each call.
  - One backoff on 429 (honours `retryDelay`), then `RateLimited`.
  - `cache.ItemCache` keeps one file per item (`code/runs/llm_cache/<stage>/`).
  - `ledger.UsageLedger` appends one JSON line per call, replay, failure or fallback.
- **Packer and runner (`llm/batching.py`).** First fit under `max_items` and the 60k input / 28k output / 14 MB targets, with group-exclusive batches (largest groups first). A failed or missing item goes into the next batch with `previous_errors`; after 2 attempts it falls back. The runner stops at the cap, at `--max-calls` or on a second 429, and saves the queue for `--resume`.
- **Interpretation layer (`interpret/`).**
  - `layer.collect_texts`: 366 questions (329 scored), 263 limit reasons, 166 definitions and 205 audit texts. An audit text is the three `ab_tests` columns, labelled.
  - Validators check vocabularies, verbatim spans (whitespace and quote style normalized), that each number parses from its span, and that each ID is in its span and the source. Audit `clean` must equal `audit.is_clean(flags)`.
  - The regex definition and audit readings pass the full validator. Question and limit regex readings carry no spans: they are the baseline, not model output.
  - `InterpretationTable` stores `{llm, regex, used, agree, conflict, diffs, fallback_reason}` per text and writes `code/runs/interpretation.json` and `code/evaluation/interpret_conflicts.md`.
  - `extra_rules_for` returns verifier rules only from validated LLM readings, and only of the checkable kinds. `limits.LIMIT_STATUS_TAGS` was added as the status vocabulary.
- **VLM (`vision.py`).**
  - 60 creatives (per ad, since twins share media but differ in copy or CTA), 3 copy-only and 24 with video. 113 units, only the pairs the catalog baseline leaves `unclear`, in 6 calls.
  - mp4 durations are read from the `mvhd` box, without external tools.
  - `VisionCreativeProvider` applies the §2.6.2 rule.
- **Scored path.** `verifier.rules_plan(ctx)`, and `pipeline.run_case(..., mode="interpret", extra_rules=...)`. `main.py --llm interpret` fills the caches, then writes the outputs only once every stage is complete. `--llm full` is phases 6–7.
- **Dry run (empty caches).** 19 static calls (13 interpretation + 6 VLM), 8 sample batches, and the day plan in §6.1.
- **Tests.** 169 → 231. New files: `test_llm.py` (32), `test_interpret.py` (17), `test_vision.py` (13), plus the hardcoding guard extended to the new modules. `--llm off` output is byte-identical to phase 4.

## Implementation notes (phase 5 follow-up, v7 fixes)

**Real calls: 6** on 2026-12-12 (Pacific), all approved: `interpret_definition` 2 and `interpret_audit` 3 (166 + 205 readings, all validated on the first try), and one `vision` batch (10 creatives, 20 units) that measured media tokens. Definitions: 166/166 agree with the regex. Audit: 202 agree; 3 differ only in `clean_assignment` alongside an open publisher check (`clean` is false in both readings, so no conflict).

1. **Checkable rule kinds.** `verifier.CHECKABLE_KINDS` adds `leave_open_if` and `test_price`, and `block_quote` takes its amount from the selected limit row (`LimitSelection.block_quote_usd`). The vocabularies (`FACT_FIELDS`, `CONDITION_OPS`, `LEAVE_OPEN_EFFECTS`) live in the verifier; the question schema's enums and `layer.VERIFIER_RULE_KINDS` import them. Prompt `interpret_question/2`.
2. **Output target** 16k per call (`BATCH_OUTPUT_TOKENS`): 25 static calls in all, 19 left.
3. **Readings in the core** (`agent/readings.py`, `--interpret`). With the cached readings, `--llm off --interpret llm` gives a byte-identical `output.csv` and sample output; 302 definition lookups use the LLM reading and the 303 limit lookups stay regex (limit stage not run yet). The audit flags have no consumer in the scored path yet (the A/B comparison engine is phase 6), so audit readings only reach `audit.row_flags`. The audit `clean` disagreement now counts as a conflict (it is a gate).
4. **Frozen VLM input**: see §2.6.2.
5. **Slot window**: see §2.6.2. `Requirement.max_video_seconds` comes from the regex requirement and is not part of the requirement hash.
6. **Packaging**: `scripts/package.py` stages `code/` into `submission-stage/` and writes `code.zip`, excluding `code/runs/` and `code/traces/`.
7. **Ranking** compares exact ratios (`allocator.rank_exact`, `fractions.Fraction` of spend, outcomes and the cents-exact net), so a rounded-value tie is no longer a tie. `rank_value` (the rounded display value) and every pinned number are unchanged; `--llm off` output is byte-identical.
8. **Model B**: `--list-models` (metadata request, no daily-counter use). `COMPARISON_MODEL_ID` stays unset until the Flash-Lite RPD is known.

Tests 231 → 262.

## Implementation notes (phase 5 follow-up 2, v7)

1. **leave_open_if from the data.** `code/docs/conditional_rules.md` lists the conditional sentences of the scored questions by shape. New effect `require` ("only if X" → only pairs meeting X may be funded; the model never negates a condition); `exclude_pair` ("unless", "not if") and `hold_all` stay. New args `subject_ad_id` (whose facts the condition reads, any of its pairs, qualifying or not) and `target` (ad ID or `"all"`); both default to each pair itself. Under `require` an unknown fact does not hold. "positive" / "negative" validate as a comparison with 0. Prompt `interpret_question/3` routes conditions on recommendations, tests or answer content to `other`. Shapes that stay `other`: gate checks (A3), audit status (A4), selection preference (A5), the "at most one" cap, and the recommendation gate B1 (a phase 6 input).
2. **test_price is not a hold** (§2.1, R29). The verifier validates it and cross-checks it with the selected limit row's test terms, then leaves the fill alone. `VerifiedPlan.test_inputs` (also in the trace) carries `estimated_cost_usd` = per_arm × arms + fees, `available_for_test_usd` = budget − rollout, `test_shortfall_usd` and `fits_budget` for `comparisons_json`. A cost above the budget is a shortfall, not a refusal. `hold_for_test` is unchanged.
3. **Applied-rules report.** `--llm interpret` (full run) writes `code/evaluation/applied_rules.md`: each applied or refused question rule with its item ID, kind, span, args, and the change vs the reference fill and vs `--llm off`.
4. **Packaging.** `code/traces/` is in code.zip again; `code/runs/` stays out. `test_packaging` scans every staged text file for absolute paths, the home-directory username and key-like strings.
5. **Completeness across stages.** `main.py --llm interpret --stage X` now writes outputs only when every stage's cache is complete (`batching.pending_items`, no call). Before this, a run of one stage could write `output.csv` while another stage still had uncached items.

## Implementation notes (phase 5 follow-up 3, v7)

1. **max_options** `{n, span}`: a checkable kind, applied after the other exclusions. It keeps the first n qualifying pairs in rank order and excludes the rest; `rules_applied` records `kept` and `excluded`. In the D sentences only "Book at most one complete block" needs it, alongside `block_quote` (`conditional_rules.md`). Open finding: in all 10 of those cases rank order keeps the smaller block, while the larger block projects more whole outcomes by the question's own formula.
2. **recommend_if**: the condition args of `leave_open_if` plus `target_ad_id`. `VerifiedPlan.recommend_inputs` (and the trace) gets `{rule, holds, subject, target, field, op, value}`; the fill never changes. `RECORD_ONLY_KINDS` = `test_price`, `recommend_if`.
3. **Prompt `interpret_question/4`** with both kinds; no scored wording.
4. **Client:** HTTP 503 gets the 429 treatment (one backoff, one retry, both counted; a second 503 raises `RateLimited` and stops the stage).
5. **Packaging:** the code.zip files sit at the archive root (SUBMISSION.md). `code/README.md` says to extract them into `code/` next to `dataset/`. Added `README.md`, `requirements.txt` (standard library only) and `.env.example`.
6. **Limit conflicts:** the regex reading is right in all 5. These are written up as findings in `code/evaluation/interpret_notes.md`, not as review rows, so the regex reading stays in use.

## Open questions

Resolved by the data:

- Image and video tokens at low media resolution: 258 per image, 91 per video second (first VLM batch, 2026-12-12).

- Column names: confirmed (see schemas in `dataset/*.sqlite`).
- Delivery dates: no client delivery is dated after `as_of`, so `reported_on` filtering is enough.
- `ad_limits.effective_on`: in scored cases, a limit takes effect either by `as_of` or after the deadline, never in between. Apply rows with `effective_on ≤ decision_deadline`; the 68 later rows are ignored.
- Several ads per scope: yes (case_16, case_26), and the greedy fill reproduces both (v3).
- Testing allowance: `available_for_test_usd` = budget − rollout (case_636, case_637) (v4).
- Gemini model: `gemini-3.8-flash`, pinned (v4).
- Whole dollars: every sample allocation and remainder is a whole number; budgets and caps in the data are too (v3).
- `max_confirmed_outcomes` / `net_value` primary metric: count/confirmed and total net USD (v3).
- Unit caps: no conversion; the cap is always `max_spend_usd`, and `remaining_capacity = 0` means don't fund (v5, R31).
- Ranking ties: the creative check breaks the 30 twin-ad ties; numeric fallback after that (v5, R32).
- Where signed notes, handoffs, clearances and audits live: `ad_limits.reason` (selected limit row) and `ab_tests.assignment_method` / `changed_element` / `held_fixed` (v5, R33). Test terms are there too (R34).
- Taxonomy residue: both cases are `creative_compliance`; 500/500 classified (v5, R35).

- Signed-reservation `net_value` terms: the selected `ad_limits` row's contribution, 10/10 cases (v6, R44).
- Pass-1 multi-match ordering: enforced by `test_taxonomy.py` (phase 1).
- Free-tier limits for `gemini-3.8-flash`: 5 RPM, 250,000 TPM, 20 RPD; design fitted in v7 (R45).

Still open:

- Comparison/judge model (model B): Flash-Lite candidates on this key are `gemini-3.5-flash-lite` and `gemini-3.1-flash-lite`; waiting for the free-tier RPD (assumed to match the main model's in §6.1).
- One-shot revision rate in practice (the plan assumes ≤ 30% of cases corrected); measure on the 37 samples in phase 6.
- Real interpretation output length per item for questions and limits (the packer assumes 350 / 250); definitions and audits measured below their estimates (§6.1).
- ~~`test_price` holds the test cost from the budget before the fill.~~ Resolved (v7 follow-up 2): `test_price` no longer holds. Its cost goes to `test_shortfall` against budget − rollout (§2.1, R29). `hold_for_test` is unchanged.
