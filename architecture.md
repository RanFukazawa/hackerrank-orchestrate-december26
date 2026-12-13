# Campaign agent: architecture design

Status: draft v2 (design only, no code yet). v1 was written without repository access; v2 checks it against the real SQLite schemas, `sample_output.csv` and `output_json.md`. See [Revision log](#revision-log-v1--v2).

Design principle: **the deterministic core produces a complete, valid `output.csv` with no API key.** The Gemini layer is optional and improves question parsing, creative inspection and wording. **The model never sets a number.** Allocations, metrics, statuses and limit checks come only from the core. Every model call is cached, rate-limited and resumable because the free tier has strict request quotas.

---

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
        ALLOC["Allocator<br/>eligibility, caps, objective, budget fill"]
        CMP["Comparison engine<br/>A/B arms, test cost + timing"]
        BUILD["JSON builders<br/>numbers locked here"]
    end

    subgraph LLM["Model layer (optional, Gemini)"]
        EXTRACT["Rule extractor<br/>only for unmatched question text"]
        WRITER["Writer<br/>creative ideas, findings, rationale"]
        CACHE[("Response cache<br/>prompt hash + stored usage")]
        MCACHE[("Media descriptions<br/>once per file")]
        TPL["Template text<br/>per-field fallback"]
    end

    VAL["Validator<br/>recompute numbers, contract checks"]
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
    ALLOC --> BUILD
    CMP --> BUILD
    BUILD --> WRITER
    MEDIA --> MCACHE --> WRITER
    WRITER <--> CACHE
    EXTRACT <--> CACHE
    WRITER --> VAL
    BUILD -- "LLM off / quota gone" --> TPL --> VAL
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
| Rule extractor | Only for question text the regex can't match: returns the same JSON schema; validated against IDs and amounts that appear in the question | Yes (optional) |
| Retrieval tools | One function per table, each `as_of`-filtered, returning rows plus source IDs | No |
| Measurement gate | Map `measurement_definition` and `settles_on` to a usable/unusable verdict and a status | No |
| Metric engine | Pool deliveries; cost per outcome, net value, projected outcomes, secondary rate, status, limit check | No |
| Allocator | Qualify ad × scope, rank by objective, fill to min(scope cap, ad cap, remaining budget) | No |
| Comparison engine | Per-arm results of completed A/B tests, attribution check, proposed-test cost and timing | No (LLM fallback for attribution text) |
| JSON builders | Build all numeric fields, IDs and `unallocated_budget_usd`; template text | No |
| Writer | Creative recommendations, A/B finding text, proposed-test wording, rationale | Yes (optional) |
| Validator | Recompute every number, enforce budget, eligibility and limits, check IDs and JSON format; per-field fallback | No |
| Evaluator | Verdict per case on evidence, reasoning and decision; regression diff against samples | No (LLM judge optional) |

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
    G0 --> G["Pool per ad × scope<br/>primary value + status"]
    F --> H["Secondary rate + operator check<br/>true / false / null"]
    D --> AB["get_ab_tests(delivery_ids, as_of)<br/>arms, method, changed, held_fixed"]
    D --> VS["get_video_segments(delivery_ids, as_of)"]
    B --> PEER["get_peer_benchmarks(campaign)<br/>comparable goal, audience, window only"]
    G --> I{"Qualifies?<br/>eligible scope, campaign ad,<br/>usable primary, meets_limit true,<br/>extra rules met"}
    H --> I
    P --> I
    I -- no --> R["Keep in decision_metrics<br/>with reason, no money"]
    I -- yes --> J["get_ad_limits(scope, ad, as_of, deadline)<br/>dollar cap or unit cap × CPO"]
    J --> K["Rank by objective"]
    K --> L["Fill: min(scope cap, ad cap, remaining)"]
    P --> M["Type handlers<br/>block quotes, min outcomes,<br/>reference delivery"]
    M --> L
    L --> N["unallocated = budget − sum(allocations)"]
    AB --> CE["Comparison engine<br/>arm metrics, attribution, test cost + timing"]
    G --> CE
    H --> CE
    P --> CE
    N --> CE
    VS --> O["JSON builders"]
    PEER --> O
    CE --> O
    N --> O
    R --> O
```

### Rules the core enforces

- **Cutoff.** Every table with `reported_on` (outcomes, secondary, limits, A/B, video segments) drops rows after `as_of`. For each (delivery, event), the latest report on or before `as_of` wins. (Checked: no client delivery has `delivery_date > as_of`; 54 outcome and 11 secondary rows in scored cases fall after the cutoff.)
- **Pending is not zero.** `count IS NULL` / `numerator IS NULL` means `value: null`, `status: "pending"`, `meets_limit: null`. A measured zero stays `0`. If `settles_on` is after the decision deadline, the rationale says the result arrives too late.
- **Right event.** Count only `stage = 'outcome'` rows whose `event` equals `success_event`. Funnel rows are never the primary result.
- **Measurement gate.** A placeholder or dashboard row is `unavailable` when a signed report exists, and that signed report is used instead. "Review still open" is `pending`. "Final day incomplete", or a `window_days` shorter than the brief's window, is `partial_window`. The keyword list lives in `rules.py` and is reviewed against all 166 distinct definitions. Many differ only by date, so match on phrases, not on whole strings.
- **Operator.** `<=` passes when value ≤ limit; `>=` passes when value ≥ limit. A value exactly at the limit passes.
- **Pooling.** Deliveries of the same ad × scope (or the same A/B arm) are summed before rates are computed; every delivery ID is cited.
- **Never fund:** ineligible scopes (even in the same city as an eligible one, as in case_02's Chicago `scope_35`), peer ads, scopes with no case, zero caps, and ads whose secondary metric fails or is unknown.
- **Caps.** The smaller of `case_scopes.max_spend_usd` and the applicable `ad_limits` cap wins. Limit selection follows R4.
- **Test cost** goes in `comparisons_json` and is never subtracted from `unallocated_budget_usd`.
- **Format.** Round values to 2 decimals and use `percent` / `USD` units as in `sample_output.csv`. Write compact JSON and `[]` for empty arrays.

### Status per metric

| Status | Trigger |
|---|---|
| `confirmed` | Usable row, value present, full window, reported ≤ as_of |
| `pending` | Value null with `settles_on`, or the definition says review is open |
| `partial_window` | `window_days` shorter than the brief's window, or the definition says the period is incomplete |
| `unavailable` | No row by as_of, zero denominator, or the row is a placeholder |
| `projected` | Forecasts only (e.g. outcomes bought by the proposed allocation) |

### Objectives

| `objective` | Rank by | Value terms |
|---|---|---|
| `cost_per_outcome` (418) | lowest spend / qualifying outcomes | none |
| `net_value` (52) | highest (outcome value − incentive cost) × outcomes − spend, per dollar | `outcome_value_usd` / `incentive_cost_usd` columns, or per-ad terms from the question (6 cases) |
| `max_confirmed_outcomes` (30) | most projected outcomes = allocation / CPO | none; output `projected` status |

---

## 3. Run loop built for a free-tier quota

```mermaid
flowchart TD
    S["python3 code/main.py<br/>--llm off|on, --resume, --cases, --input"] --> L1["Load data once<br/>group cases by campaign"]
    L1 --> L2{"Next case"}
    L2 --> L3{"Trace exists<br/>and --resume?"}
    L3 -- yes --> L2
    L3 -- no --> L4["Rule parser (+ cached extractor)<br/>then deterministic core"]
    L4 --> L5{"LLM on?"}
    L5 -- no --> L9["Template text"]
    L5 -- yes --> L6{"Cache hit?"}
    L6 -- yes --> L8["Use cached response<br/>+ its stored usage"]
    L6 -- no --> L7["Rate limiter<br/>call Gemini, backoff on 429"]
    L7 -- "quota exhausted" --> L9
    L7 -- ok --> L8
    L8 --> L10["Validator (per field)"]
    L9 --> L10
    L10 --> L11["Write traces/case_id.json"]
    L11 --> L2
    L2 -- done --> L12["Assemble output.csv from traces"]
```

Quota-saving choices:

1. **Deterministic-first.** The extractor runs only when the regex leaves question text unmatched, and the writer only for cases with creative, A/B or test content.
2. **Response cache on disk**, keyed by a hash of the model name, prompt and parameters (temperature 0). Each entry stores the token usage of the original call.
3. **Media processed once.** Each of the 88 files is described one time and cases reuse the text. Video descriptions are timestamped so they line up with `video_segment_metrics`.
4. **Batch by campaign.** Cases that share a campaign share the brief and media context, so related cases go into one prompt where the quota is per request.
5. **Compact evidence packet.** The model gets the computed facts table, never raw rows.
6. **Resumable during development.** `--resume` skips cases that already have a trace, so you can fill the cache over several days.
7. **One final run.** The submitted `output.csv` comes from a single invocation (cache replays plus any fresh calls). `usage_report.md` reports fresh calls, cached replays (with their stored token counts) and template fallbacks separately.

### Trace schema (`traces/<case_id>.json`)

```text
case_id, run_id, as_of
rules:        parsed extra rules + source (regex | llm)
tool_calls:   [{tool, args, row_ids_returned, filtered_out: {after_as_of, ineligible, peer}}]
facts:        per ad × scope metrics with status and pooled delivery IDs
decision:     qualify/reject reason per ad × scope, caps applied, allocations
comparisons:  analyzed arms + attribution verdict, proposed test cost/timing
llm_calls:    [{role, model, cache_hit, input_tokens, output_tokens, latency_ms}]
validator:    checks run, fields replaced by template
output_row:   the 8 CSV cells
```

---

## 4. Evaluator

```mermaid
flowchart LR
    T[("traces/*.json")] --> E1["Evidence checks<br/>right scopes, nothing after as_of,<br/>source IDs exist, right event, gate applied"]
    O["output.csv"] --> E1
    T --> E2["Reasoning checks<br/>re-derive metrics independently,<br/>A/B credit matches design,<br/>test cost and timing"]
    T --> E3["Decision checks<br/>eligibility, caps, budget sum,<br/>secondary limit, objective ranking"]
    O --> E0["Contract checks<br/>header, 500 case IDs, JSON fields"]
    E0 --> V
    E1 --> V["Verdict per case<br/>pass / warn / fail + reasons"]
    E2 --> V
    E3 --> V
    V --> MD["evaluation/evaluation.md"]
    S[("sample_output.csv")] --> RG["Regression diff<br/>37 samples"]
    O2["code/runs/sample_output.csv"] --> RG
    RG --> MD
```

The evaluator re-derives metrics with **its own** SQL rather than importing `retrieval.py` or `metrics.py`, so it catches agent bugs instead of repeating them.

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
│   ├── metrics.py           # pooling, primary/secondary values, limit check
│   ├── limits.py            # ad_limits selection, unit → dollar caps
│   ├── rules.py             # question-type classifier + rule extraction (regex)
│   ├── handlers/            # one module per question type
│   ├── allocator.py         # qualify, rank, cap-fill
│   ├── comparisons.py       # A/B arm results, attribution, test cost + timing
│   ├── builders.py          # JSON columns + template text
│   ├── validator.py         # recompute + contract checks, per-field fallback
│   ├── trace.py             # trace schema writer
│   ├── writer.py            # output.csv (UTF-8, LF, compact JSON)
│   └── llm/
│       ├── client.py        # Gemini client, rate limiter, retries, usage log
│       ├── cache.py         # disk cache by prompt hash, stores usage
│       ├── media.py         # one-time image/video descriptions
│       └── prompts/         # extractor + writer prompts
├── evaluation/
│   ├── main.py              # runs all checks, writes the two reports
│   ├── checks.py            # independent SQL re-derivation
│   ├── evaluation.md        # generated
│   └── usage_report.md      # generated
├── runs/                    # sample-run outputs (not the submission)
├── traces/                  # one JSON per scored case (ships in code.zip)
└── tests/
    └── test_samples.py      # 37-sample regression
```

---

## 6. Build order (no key needed until phase 6)

1. **Schemas and loader.** Write `loader.py` and `retrieval.py` for all 9 tables with `as_of` filtering.
2. **Measurement gate and limits.** List the distinct `measurement_definition` and `ad_limits.reason` texts and build the keyword map; write `limits.py`.
3. **Metric engine.** Reproduce the case_01 numbers: $6 and $9 per order, 12% / 4% / 3.33% / pending.
4. **Allocator.** Reproduce the sample allocations ($55 / $110 / $15 for case_01; $77 / $77 / $17 for case_02), then all 37 samples.
5. **Comparisons, builders, validator, writer, traces.** Full deterministic `output.csv` for all 500 cases; evaluator v1.
6. **Gemini layer.** Media descriptions first (one-time), then the extractor for unmatched rules, then the writer.
7. **Final full run.** One invocation, then the evaluation report, usage report, README and packaging.

## Open questions

Resolved by the data (v2):

- Column names: confirmed (see schemas in `dataset/*.sqlite`).
- Delivery dates: no client delivery is dated after `as_of`, so `reported_on` filtering is enough.
- `ad_limits.effective_on`: in scored cases, a limit takes effect either by `as_of` or after the deadline, never in between. Apply rows with `effective_on ≤ decision_deadline`; the 68 later rows are ignored.

Still open:

- Can one scope fund more than one ad when the scope cap exceeds the best ad's cap? Confirm against the 37 samples in phase 4.
- Unit caps (`remaining_capacity`): use observed CPO or a stated rate when converting to dollars? Confirm against samples.
- Does the brief's testing allowance also cap `available_for_test_usd`, or only the post-rollout remainder? The problem statement names only the remainder.
- Which Gemini model to use and its current free-tier limits (check before phase 6).
