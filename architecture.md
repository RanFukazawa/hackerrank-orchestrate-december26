# Campaign agent: architecture design

Status: draft v3 (design only, no code yet). v1 was written without repository access. v2 checked it against the SQLite schemas, `sample_output.csv` and `output_json.md`. v3 sets the fill, metric and builder rules from the 37 worked samples. See [Revision log v2 → v3](#revision-log-v2--v3) and [v1 → v2](#revision-log-v1--v2).

Design principle: **the deterministic core produces a complete, valid `output.csv` with no API key.** The Gemini layer is optional and improves question parsing, creative inspection and wording. **The model never sets a number.** Allocations, metrics, statuses, limit checks and every number quoted in text come only from the core's facts packet. Every model call is cached, rate-limited and resumable because the free tier has strict request quotas.

---

## Revision log (v2 → v3)

Each finding was checked against `dataset/sample_output.csv`, `dataset/sample_marketing_requests.csv` and the SQLite files (read-only).

| # | v2 said | Finding | v3 fix |
|---|---|---|---|
| R15 | Writer drafts the rationale from facts | Answers depend on derived numbers, such as how far a rate sits from the limit or what one more failure would do. Without them the writer would compute numbers itself | Add **answer calculators** for each question type (pp cushion, +1 stress test, outcomes per $100, net per dollar, min-outcome check, test shortfall). Their results go into the facts packet, and the writer may only quote them. Each question type also gets a **rationale template** that includes these numbers |
| R16 | `max_confirmed_outcomes` → `projected` status; `net_value` ranked "per dollar" with no reported value | Samples: `max_confirmed_outcomes` primary is `{"unit":"count","status":"confirmed"}` and equals `qualifying_outcomes` (case_03: 17 = 17; 10 of 10 objects confirmed). `net_value` primary = (value − incentive) × outcomes − spend, matching all 16 objects (case_12: 26 × 19 − 58 = 436; case_27: 42 × 19 − 71 = 727) | `max_confirmed_outcomes` primary = historical qualifying count, unit `count`, status `confirmed`. `net_value` primary = total net in USD; rank by net per dollar of spend; **never fund net ≤ 0**. `projected` only for forecast fields the request asks for |
| R17 | "Fill: min(scope cap, ad cap, remaining)"; open question on several ads per scope | Several ads per scope are allowed: case_16 `scope_93` (cap $75) funds ad_69 $30 (`ad-limit_05`) + ad_70 $45; case_26 `scope_70` (cap $105) funds ad_120 $25 (`ad-limit_06`) + ad_117 $50, where $50 is the budget left over. Every allocation and `unallocated_budget_usd` in the samples is a whole number, as are all budgets and caps in the data | **Greedy fill** over qualifying ad × scope pairs in rank order: each gets min(ad cap, remaining scope room, remaining budget). Several ads per scope are allowed. Allocations are rounded down to whole dollars and `unallocated` = budget − sum (whole dollars) |
| R18 | JSON builders: "build the 6 JSON columns" | No field spec. Samples: 266 of 270 `decision_metrics` objects carry `spend_usd` and `qualifying_outcomes`, 4 also carry secondary `numerator`/`denominator`, and failing and pending pairs are listed too. `evidence_refs` prefixes: `secondary-report_` 270, `outcome-report_` 269, `delivery_` 78, `scope_` 67, `case_` 37, `ad_` 15, `ad-limit_` 10, `video-segment_` 4, `ab-test_` 2. Every sample `source_id` exists as a DB primary key or request `case_id` | **Builder spec** (§2.4): fields for every candidate pair, including failing ones; detail patterns for each source type; `source_id` = the raw DB key, with no remapping (prefixes confirmed for all 9 tables) |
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
| R12 | Validator failure → whole case falls back to template | One bad text field would throw away the good model output | Per-field fallback; numbers can't fail this way because the model never writes them |
| R13 | Evaluator compares a "sample run output" to the samples | No path given; risk of overwriting the root `output.csv` | Sample runs write to `code/runs/sample_output.csv`; only the scored run writes the root `output.csv` |
| R14 | Open questions: column names, delivery dates, `effective_on` | Now answered by the data | Moved to "Resolved"; new open questions listed |

---

## 1. System overview

```mermaid
flowchart TD
    subgraph IN["Inputs: dataset/ (read-only)"]
        REQ["marketing_requests.csv<br/>500 requests"]
        BRIEF["campaign_briefs/*.md<br/>30 briefs"]
        DB[("9 SQLite DBs")]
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
| Loader | Open the 9 SQLite files read-only, load requests, parse briefs (primary metric, qualifying outcome, budget, testing allowance, deadline rule) | No |
| Rule parser | Classify the question and extract extra rules (min outcomes, reference delivery, block quotes, test prices and fees, contribution terms, result date) with regex | No |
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
    G --> I{"Qualifies?<br/>eligible scope, campaign ad,<br/>confirmed primary, meets_limit true,<br/>net > 0 (net_value), extra rules met"}
    H --> I
    P --> I
    I -- no --> R["Keep in decision_metrics<br/>with reason, no money"]
    I -- yes --> J["get_ad_limits(scope, ad, as_of, deadline)<br/>dollar cap or unit cap × CPO"]
    J --> K["Rank by objective"]
    K --> L["Greedy fill per pair:<br/>min(ad cap, scope room, budget left), floor $"]
    P --> M["Type handlers<br/>block quotes, min outcomes,<br/>reference delivery"]
    M --> L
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
- **Measurement gate.** A placeholder or dashboard row is `unavailable` when a signed report exists, and that signed report is used instead. "Review still open" is `pending`. "Final day incomplete", or a `window_days` shorter than the brief's window, is `partial_window`. The keyword map lives in `measurement.py` and matches on phrases, not whole strings (166 distinct definitions, many differing only by date). Samples never trigger it (R22), so it is hand-checked on scored cases and unit-tested on synthetic rows.
- **Operator.** `<=` passes when value ≤ limit; `>=` passes when value ≥ limit. A value exactly at the limit passes.
- **Pooling.** Deliveries of the same ad × scope (or the same A/B arm) are summed before rates are computed, and every delivery ID is cited. **Mixed rule:** if any delivery's primary or secondary is pending at `as_of`, the pooled value is `null` with status `pending`, and the settled part goes only to the trace and the evidence detail. The pair is not funded.
- **Never fund:** ineligible scopes (even in the same city as an eligible one, as in case_02's Chicago `scope_35`), peer ads, scopes with no case, zero caps, ads whose secondary metric fails or is unknown, and `net_value` pairs with net ≤ 0.
- **Greedy fill.** Sort qualifying pairs by the objective's rank key (ties: higher qualifying count, then lower `ad_id` number). For each pair: `amount = floor(min(ad_cap, scope_cap − already_in_scope, budget − already_allocated))`; skip if ≤ 0. Several ads can share a scope (case_16, case_26). Missing caps count as unlimited.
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
| `test_shortfall` | `estimated_cost_usd` − `available_for_test_usd` (≤ 0 means it fits), plus timing slack in days | Proposed-test feasibility |

**Rationale templates**, one per question type (e.g. `pick_creative`, `block_quote`, `min_outcomes`, `ab_readout`, `test_proposal`, `net_value_lead`), each with slots for the calculator outputs above, for example:

```text
pick_creative: "Fund {ad} in {scope_name}: {primary_value} per {outcome} with {secondary_value}% {secondary_name}, {pp_cushion} pp inside the {limit}% limit. {rejected_ad} is cheaper but misses the limit at {rejected_secondary}%."
```

Templates are the no-key output and the per-field fallback. The writer gets the same slots and facts, and may rephrase them but may not add numbers.

### 2.4 Builder spec (from the samples)

- **`allocations_json`:** `{"ad_variant_id", "scope": {"scope_id"}, "allocation_usd": int}` in fill order.
- **`decision_metrics_json`:** one object for **every candidate ad × eligible scope pair**, including failing and pending ones: `ad_variant_id`, `scope`, `spend_usd`, `qualifying_outcomes`, `primary {name, value, unit, status}`, `secondary {name, value, unit, status, operator, limit, meets_limit}`. Add secondary `numerator` / `denominator` when the decision turns on the counts (small denominators, stress tests).
- **`evidence_refs_json`:** `source_id` = the raw DB primary key, or the request `case_id`. Prefixes, confirmed in all 9 tables: `case_`, `scope_`, `delivery_`, `outcome-report_`, `secondary-report_`, `ad-limit_`, `ab-test_` (`arm_` for arms), `video-segment_`, `ad_`. Detail patterns:

| Source | Detail pattern (sample style) |
|---|---|
| `case_` | budget remaining, cutoff and limit ("$180 remaining and 10% maximum uninstall rate") |
| `scope_` | eligibility, market and cap ("Eligible placement in Chicago. Spend cap $77.") |
| `outcome-report_` | which ad, market and qualifying count |
| `secondary-report_` | "{metric} was {num} of {den} over {window} days" or "pending. Expected {settles_on}." |
| `ad-limit_` | "{market} {ad} is capped at ${cap}" |
| `delivery_` | date, spend, impressions, clicks |
| `ab-test_`, `video-segment_`, `ad_` | the comparison, timestamp window or copy line relied on |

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

### Validator: numbers in model text

1. Extract tokens from each model-written field: money (`$12`, `$6.50`), percentages and pp, plain counts, dates (`Jun 8`, `2026-06-08`) and timestamps (`00:03–00:04`).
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
├── config.py                # paths, model name, rate limits (no secrets)
├── requirements.txt
├── .env.example             # GEMINI_API_KEY=  (real .env never zipped)
├── README.md
├── agent/
│   ├── loader.py            # SQLite + CSV + brief parsing
│   ├── retrieval.py         # as_of-filtered tools incl. ab_tests, video segments, ads, peers
│   ├── measurement.py       # measurement_definition / window gate → status
│   ├── metrics.py           # pooling (mixed rule), primary/secondary values, limit check
│   ├── limits.py            # ad_limits selection, unit → dollar caps
│   ├── rules.py             # question-type classifier + rule extraction (regex)
│   ├── handlers/            # one module per question type
│   ├── allocator.py         # qualify, rank, greedy whole-dollar fill
│   ├── comparisons.py       # A/B arm results, attribution, test cost + timing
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
    ├── test_pooling.py      # mixed settled/pending (case_58 pair)
    ├── test_measurement.py  # gate no-misfire on samples + synthetic partial/unavailable rows
    └── test_calculators.py
```

---

## 6. Build order (no key needed until phase 7)

1. **Schemas and loader.** Write `loader.py` and `retrieval.py` for all 9 tables with `as_of` filtering.
2. **Measurement gate and limits.** List the distinct `measurement_definition` and `ad_limits.reason` texts, build the keyword map, hand-check it on scored cases, and write `limits.py`.
3. **Metric engine.** Reproduce the case_01 numbers ($6 and $9 per order, 12% / 4% / 3.33% / pending), the case_12 net values (436 / 343 / 150) and the case_03 count (17). Add the pooling test on case_58.
4. **Allocator.** Reproduce case_01 ($55 / $110 / $15), case_02 ($77 / $77 / $17), case_16 ($30 + $45 in `scope_93`, $89, $36 left) and case_26 ($25 + $50 in `scope_70`, $87, $0 left).
5. **Calculators, facts packet, builders, templates.** Builder output must meet the sample-regression pass criteria on all 37 samples.
6. **Comparisons, validator, writer, traces.** Full deterministic `output.csv` for all 500 cases; evaluator v1.
7. **Gemini layer.** Batched media descriptions first (one-time), then the extractor for unmatched rules, then the writer (one case per call, number check on).
8. **Final full run.** One invocation, then the evaluation report, usage report, README and packaging.

## Open questions

Resolved by the data:

- Column names: confirmed (see schemas in `dataset/*.sqlite`).
- Delivery dates: no client delivery is dated after `as_of`, so `reported_on` filtering is enough.
- `ad_limits.effective_on`: in scored cases, a limit takes effect either by `as_of` or after the deadline, never in between. Apply rows with `effective_on ≤ decision_deadline`; the 68 later rows are ignored.
- Several ads per scope: yes (case_16, case_26), and the greedy fill reproduces both (v3).
- Whole dollars: every sample allocation and remainder is a whole number; budgets and caps in the data are too (v3).
- `max_confirmed_outcomes` / `net_value` primary metric: count/confirmed and total net USD (v3).

Still open:

- Unit caps (`remaining_capacity`): use observed CPO or a stated rate when converting to dollars? Floor the result to whole dollars either way.
- Does the brief's testing allowance also cap `available_for_test_usd`, or only the post-rollout remainder? The problem statement names only the remainder.
- Ranking ties: confirm the tie-break (qualifying count, then `ad_id`) against samples in phase 4.
- Which Gemini model to use, and its current free-tier limits (check before phase 7).
