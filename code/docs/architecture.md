# Campaign agent: architecture design

Status: draft v5; phase 1 built (see [Implementation notes (phase 1)](#implementation-notes-phase-1)). Lives at `code/docs/architecture.md` so it ships in `code.zip`; repository paths below are relative to the repo root. v1 was written without repository access. v2 checked it against the SQLite schemas, `sample_output.csv` and `output_json.md`. v3 sets the fill, metric and builder rules from the 37 worked samples. v4 adds a question-type taxonomy built from the 500 scored requests, a creative check, and the model configuration. v5 settles the pre-implementation open questions from the data. See [v4 → v5](#revision-log-v4--v5), [v3 → v4](#revision-log-v3--v4), [v2 → v3](#revision-log-v2--v3) and [v1 → v2](#revision-log-v1--v2).

Design principle: **the deterministic core produces a complete, valid `output.csv` with no API key.** The Gemini layer is optional and improves question parsing, creative inspection and wording. **The model never sets a number.** Allocations, metrics, statuses, limit checks and every number quoted in text come only from the core's facts packet. Every model call is cached, rate-limited and resumable because the free tier has strict request quotas.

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

    subgraph CORE["Deterministic core (no API key)"]
        LOAD["Loader<br/>read-only DBs, parsed briefs"]
        RULES["Rule parser (regex)<br/>question type + extra rules"]
        RET["Retrieval tools<br/>as_of filter, latest restatement"]
        GATE1["Measurement gate<br/>definition text → status"]
        MET["Metric engine<br/>pooling, primary, secondary, status"]
        ALLOC["Allocator<br/>greedy fill, whole dollars"]
        CMP["Comparison engine<br/>A/B arms, test cost + timing"]
        CALC["Answer calculators<br/>per question type"]
        FACTS[("Facts packet<br/>every quotable number")]
        BUILD["JSON builders<br/>numbers locked here"]
    end

    subgraph LLM["Model layer (optional, Gemini)"]
        EXTRACT["Rule extractor<br/>unmatched question text, one case per call"]
        WRITER["Writer<br/>one case per call, quotes facts only"]
        CACHE[("Response cache<br/>prompt hash + stored usage")]
        MCACHE[("Media descriptions<br/>batched, once per file")]
        TPL["Rationale + text templates<br/>per question type"]
        CHECK["Creative check<br/>requirement vs copy + media"]
    end

    VAL["Validator<br/>recompute numbers, number-in-facts check,<br/>contract checks"]
    OUT["output.csv"]
    TRACE[("traces/case_id.json")]
    EVAL["Evaluator"]
    EVMD["evaluation/evaluation.md"]
    USAGE["evaluation/usage_report.md"]

    REQ --> LOAD
    BRIEF --> LOAD
    DB --> LOAD
    LOAD --> RULES
    RULES -- "unmatched text" --> EXTRACT --> RULES
    LOAD --> RET --> GATE1 --> MET --> ALLOC
    RULES --> ALLOC
    RULES -- "creative requirement" --> CHECK
    MCACHE --> CHECK
    CHECK <--> CACHE
    CHECK -- "present / absent / unclear" --> ALLOC
    MET --> CMP
    RULES --> CMP
    ALLOC --> CALC
    MET --> CALC
    CMP --> CALC
    CALC --> FACTS
    ALLOC --> FACTS
    CMP --> FACTS
    FACTS --> BUILD
    FACTS --> WRITER
    MEDIA --> MCACHE --> WRITER
    WRITER <--> CACHE
    EXTRACT <--> CACHE
    WRITER --> VAL
    FACTS -- "LLM off / quota gone" --> TPL --> VAL
    BUILD --> VAL
    VAL -- "text field fails" --> TPL
    VAL --> OUT
    VAL --> TRACE
    TRACE --> EVAL
    OUT --> EVAL
    EVAL --> EVMD
    TRACE --> USAGE
```

What each part owns:

| Component | Responsibility | Needs API key? |
|---|---|---|
| Loader | Open the 8 SQLite files read-only, load requests, parse briefs (primary metric, qualifying outcome, budget, testing allowance, deadline rule) | No |
| Rule parser | Classify the question into a §2.5 type and extract extra rules (min outcomes, reference delivery, block quotes, test prices and fees, contribution terms, result date) with regex | No |
| Creative check | For placement-review and creative-compliance types: decide whether each ad's shipped copy or media contains the required element. Regex on copy first, then a cached structured model verdict; `unclear` or no model → not funded | Partly (optional) |
| Rule extractor | Only for question text the regex can't match: returns the same JSON schema, validated against IDs and amounts that appear in the question. One case per call | Yes (optional) |
| Retrieval tools | One function per table, each `as_of`-filtered, returning rows plus source IDs | No |
| Measurement gate | Map `measurement_definition` and `settles_on` to a usable/unusable verdict and a status | No |
| Metric engine | Pool deliveries (mixed rule R21); cost per outcome, total net value, qualifying count, secondary rate, status, limit check | No |
| Allocator | Qualify ad × scope pairs, rank by objective, greedy whole-dollar fill (R17) | No |
| Comparison engine | Per-arm results of completed A/B tests, attribution check, proposed-test cost and timing | No (LLM fallback for attribution text) |
| Answer calculators | Derived numbers for each question type (§2.3), written to the facts packet | No |
| JSON builders | All numeric fields, IDs and `unallocated_budget_usd`, per the builder spec (§2.4) | No |
| Writer | Creative recommendations, A/B finding text, proposed-test wording, rationale; may only quote facts-packet numbers | Yes (optional) |
| Validator | Recompute every number, enforce budget, eligibility and limits, check that each number in the text appears in the facts packet, check IDs and JSON format; per-field fallback | No |
| Evaluator | Verdict per case on evidence, reasoning and decision; sample regression with fixed pass criteria | No (LLM judge optional) |

---

## 2. Deterministic core: one case, step by step

```mermaid
flowchart TD
    A["Request row<br/>case_id, campaign_id, as_of, deadline, budget,<br/>objective, success_event, value terms, secondary limit"] --> B["Brief for campaign_id"]
    A --> P["Rule parser (+ extractor)<br/>question type + extra rules"]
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

For `net_value`, value terms come from `outcome_value_usd` / `incentive_cost_usd`, or per-ad terms from the question when both columns are empty (6 cases). No sample has a non-zero incentive, so the incentive term is unit-tested only.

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

Model-call estimate from this table: the creative check covers about 63 cases, but verdicts are cached per (media file, requirement), so far fewer calls. Writer calls run only for types marked "Writer" or with creative or test content. Every other type is fully deterministic with templates.

---

## 3. Run loop built for a free-tier quota

```mermaid
flowchart TD
    S["python3 code/main.py<br/>--llm off|on, --resume, --cases, --input"] --> M0["One-time media pass<br/>batched descriptions → cache"]
    M0 --> L1["Load data once"]
    L1 --> L2{"Next case"}
    L2 --> L3{"Trace exists<br/>and --resume?"}
    L3 -- yes --> L2
    L3 -- no --> L4["Rule parser (+ cached extractor)<br/>core + calculators → facts packet"]
    L4 --> L5{"LLM on?"}
    L5 -- no --> L9["Rationale template"]
    L5 -- yes --> L6{"Cache hit?"}
    L6 -- yes --> L8["Use cached response<br/>+ its stored usage"]
    L6 -- no --> L7["Rate limiter<br/>call Gemini (one case), backoff on 429"]
    L7 -- "quota exhausted" --> L9
    L7 -- ok --> L8
    L8 --> L10["Validator: numbers in facts?<br/>per-field fallback"]
    L9 --> L10
    L10 --> L11["Write traces/case_id.json"]
    L11 --> L2
    L2 -- done --> L12["Assemble output.csv from traces"]
```

Quota-saving choices:

1. **Deterministic-first.** The extractor runs only when the regex leaves question text unmatched, and the writer only for cases with creative, A/B or test content. Templates cover the rest.
2. **Response cache on disk**, keyed by a hash of the model name, prompt and parameters (temperature 0). Each entry stores the token usage of the original call.
3. **Media processed once, batched.** The 88 files are described in batches, and cases reuse the text. Video descriptions are timestamped so they line up with `video_segment_metrics`. This is the only batching, because media has no `as_of` dependence.
4. **One case per writer/extractor prompt.** No campaign batching: cases in one campaign have 4–5 different `as_of` dates, and a shared prompt would leak later evidence (R19).
5. **Compact facts packet.** The model gets the calculated facts and the calculator outputs, never raw rows.
6. **Resumable during development.** `--resume` skips cases that already have a trace, so you can fill the cache over several days.
7. **One final run.** The submitted `output.csv` comes from a single invocation (cache replays plus any fresh calls). `usage_report.md` reports fresh calls, cached replays (with their stored token counts) and template fallbacks separately.

### 3.1 Model configuration

| Setting | Value | Why |
|---|---|---|
| Model ID | `gemini-3.8-flash` (pinned in `config.py`) | Stable (not preview), Flash-class, accepts text, image, video and PDF, available on the free tier |
| Avoid | `*-latest` aliases, `*-preview`, Pro/Gemini 4 models | Aliases change under you; preview models have tighter limits; Pro and Gemini 4 aren't on the free tier or burn quota fast |
| Thinking level | low for writer and creative check | Thinking tokens count as output and use quota |
| Temperature | 0 | Reproducible cache keys and outputs |
| Fallback model | none by default | One model keeps `usage_report.md` simple. If a cheaper Lite model is added later, report it per model |
| Rate limits | read from AI Studio before phase 7 and set in `config.py` (RPM, RPD) | Limits are per project, per model; RPD resets at midnight Pacific |
| Cost in `usage_report.md` | actual = $0 (free tier); **estimated** = tokens × paid rate at the time of the run | The report asks for estimated cost, which still needs a rate |

Free-tier prompts may be used to improve Google's products. The dataset is synthetic and contains no secrets, so this is acceptable here. Never send `.env` contents or local paths.

### Validator: numbers in model text

1. Extract tokens from each model-written field: money (`$12`, `$6.50`), percentages and pp, plain counts, number words zero–twenty ("one", "four"), dates (`Jun 8`, `2026-06-08`) and timestamps (`00:03–00:04`). The writer prompt asks for digits.
2. Normalise each token and look it up in the facts packet (values, calculator outputs, the request row, citable timestamps), allowing ±0.01 for rounding and also matching the value rounded to whole numbers.
3. Any token not found → replace that field with its template and record `{field, token}` in `validator.replaced`.
4. Also check that each `source_id` in the text or evidence refs exists in the case's retrieved rows.

### Trace schema (`traces/<case_id>.json`)

```text
case_id, run_id, as_of
rules:        parsed extra rules + source (regex | llm)
tool_calls:   [{tool, args, row_ids_returned, filtered_out: {after_as_of, ineligible, peer}}]
facts:        per ad × scope metrics with status, pooled delivery IDs, mixed-pool flag
calculators:  {key: value} for each calculator run
decision:     qualify/reject reason per pair, rank order, caps applied, allocations
comparisons:  analyzed arms + attribution verdict, proposed test cost/timing
llm_calls:    [{role, model, cache_hit, input_tokens, output_tokens, latency_ms}]
validator:    checks run, numbers not found, fields replaced by template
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
    V --> MD["evaluation/evaluation.md"]
    S[("sample_output.csv")] --> RG["Sample regression<br/>37 cases, fixed criteria"]
    O2["code/runs/sample_output.csv"] --> RG
    RG --> MD
```

The evaluator re-derives metrics with **its own** SQL rather than importing `retrieval.py` or `metrics.py`, so it catches agent bugs instead of repeating them.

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
code/
├── main.py                  # entry point: python3 code/main.py [--llm on|off] [--resume] [--cases ...] [--input ...]
├── config.py                # paths, pinned model ID, thinking level, RPM/RPD (no secrets)
├── requirements.txt
├── .env.example             # GEMINI_API_KEY=  (real .env never zipped)
├── README.md
├── docs/
│   ├── architecture.md      # this file
│   ├── phase1_twin_ties.md  # generated by scripts/twin_ties.py
│   ├── phase2_measurement_definitions.md  # generated by scripts/phase2_listings.py
│   └── phase2_audit_text.md # generated by scripts/phase2_listings.py
├── scripts/
│   ├── twin_ties.py         # phase-1 report: twin-ad ties without a model
│   └── phase2_listings.py   # phase-2 listings: definitions + A/B audit text
├── agent/
│   ├── loader.py            # SQLite + CSV + brief parsing
│   ├── retrieval.py         # as_of-filtered tools incl. ab_tests, video segments, ads, peers
│   ├── measurement.py       # measurement_definition / window gate → status, placeholder fallback
│   ├── audit.py             # ab_tests audit text → flags (used by the audit_gate handler)
│   ├── extract.py           # question-text extraction (reference delivery IDs, later rule terms)
│   ├── metrics.py           # pooling (mixed rule), primary/secondary values, limit check (phase 3)
│   ├── limits.py            # ad_limits selection (latest applicable row), dollar cap, reason → requirement + test terms
│   ├── rules.py             # two-pass question taxonomy (§2.5) + rule extraction (regex)
│   ├── handlers/            # one module per question type
│   ├── allocator.py         # qualify, rank, greedy whole-dollar fill
│   ├── comparisons.py       # A/B arm results, attribution, test cost + timing
│   ├── creative_check.py    # required element vs copy/media; cached structured verdicts
│   ├── calculators.py       # pp cushion, +1 stress, outcomes/$100, net/$, min-outcome, test shortfall
│   ├── facts.py             # facts packet assembly (the only number source for text)
│   ├── builders.py          # JSON columns per builder spec
│   ├── templates.py         # rationale + text templates per question type
│   ├── validator.py         # recompute, number-in-facts check, contract checks, per-field fallback
│   ├── trace.py             # trace schema writer
│   ├── writer.py            # output.csv (UTF-8, LF, compact JSON)
│   └── llm/
│       ├── client.py        # Gemini client, rate limiter, retries, usage log
│       ├── cache.py         # disk cache by prompt hash, stores usage
│       ├── media.py         # batched one-time image/video descriptions
│       └── prompts/         # extractor + writer prompts (one case per call)
├── evaluation/
│   ├── main.py              # runs all checks, writes the two reports
│   ├── checks.py            # independent SQL re-derivation
│   ├── regression.py        # sample pass criteria
│   ├── evaluation.md        # generated
│   └── usage_report.md      # generated
├── runs/                    # sample-run outputs (not the submission)
├── traces/                  # one JSON per scored case (ships in code.zip)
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
    └── test_taxonomy.py     # all 500 scored cases classified; expected type counts
```

---

## 6. Build order (no key needed until phase 7)

1. **Schemas, loader, taxonomy.** *(done; `limits.py` from phase 2 was pulled in because selection must run before qualification)* Write `loader.py` and `retrieval.py` for the 8 tables (+ `case_` from the CSV) with `as_of` filtering, and the two-pass classifier with `test_taxonomy.py` (500/500, no multi-match without precedence, R35). Parse creative requirements and test terms from `ad_limits.reason` and audit text from `ab_tests.assignment_method` (R33, R34).
2. **Measurement gate and limits.** *(done)* List the distinct `measurement_definition` and `ad_limits.reason` texts, build the keyword map, hand-check it on scored cases, and write `limits.py`.
3. **Metric engine.** Reproduce the case_01 numbers ($6 and $9 per order, 12% / 4% / 3.33% / pending), the case_12 net values (436 / 343 / 150) and the case_03 count (17). Add the pooling test on case_58.
4. **Allocator.** Reproduce case_01 ($55 / $110 / $15), case_02 ($77 / $77 / $17), case_16 ($30 + $45 in `scope_93`, $89, $36 left) and case_26 ($25 + $50 in `scope_70`, $87, $0 left).
5. **Calculators, facts packet, builders, templates.** Builder output must meet the sample-regression pass criteria on all 37 samples.
6. **Comparisons, validator, writer, traces.** Full deterministic `output.csv` for all 500 cases; evaluator v1.
7. **Gemini layer.** Batched media descriptions first (one-time), then creative-check verdicts (cached per media file × requirement), then the extractor for the residue, then the writer (one case per call, number check on).
8. **Final full run.** One invocation, then the evaluation report, usage report, README and packaging.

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
- **Net-value terms.** CSV columns first; else `extract.extract_per_ad_values` reads "$X per qualifying unit for ad_N and $Y for ad_M" (6 scored cases: 36, 44, 158, 296, 532, 569). The 10 "signed reservation" `net_value` cases (59, 145, 245, 282, 291, 343, 346, 470, 518, 626) have no value in the text: primary `unavailable`, reason "no value terms for this ad" (TODO: find their terms).
- **Sample regression.** All 270 sample `decision_metrics` objects match exactly (spend, outcomes, both values ±0.01, both statuses, `meets_limit`, names, units, operator, limit); 0 mismatches. The samples list exactly the eligible pairs; the 256 ineligible pairs we also compute stay in the trace. Sweep of 537 requests: 2,100 pairs, 10 multi-delivery, 0 mixed, no exceptions; pinned in `tests/test_metrics.py`.

## Open questions

Resolved by the data:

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

Still open:

- Free-tier RPM/RPD for `gemini-3.8-flash` on this project (read in AI Studio before phase 7). Doesn't block phases 1–6.
- Pass-1 multi-match ordering: enforced by `test_taxonomy.py` once the regexes exist (phase 1). It's a test, not a design decision.
