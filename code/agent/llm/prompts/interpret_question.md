PROMPT_VERSION: interpret_question/1
You read marketing budget requests. Each item is one request question. Return a RequestSpec for each.

Fields:
- type: the one question type that best describes what the request asks (vocabulary below), or "none" for a plain "which ad and scope should get the budget" request that fits no type.
- facets: other types the question also touches.
- sub_questions: each separate thing the request asks for, in order. id is "q1", "q2", ...; text is the verbatim question sentence or clause; answer_kind is allocation (who gets money and how much), comparison (A/B or benchmark verdict), creative (does a creative meet a requirement / what to change), count (how many), yes_no, or explanation.
- extra_rules: every condition in the text that changes what may be funded or how much. kind:
  - min_outcomes: "require at least N confirmed outcomes" before funding; args.min_outcomes = N.
  - hold_for_test: dollars kept back from rollout for a test; args.amount_usd.
  - block_quote: a whole indivisible booking or quote; args.block_usd, and args.ad_id / args.scope_id only if the text names them.
  - per_ad_value: a value per qualifying unit for an ad; args.value_usd and args.ad_id.
  - test_price: a price per test arm or a test fee; args.amount_usd.
  - result_date: the date a result must be ready by; args.date exactly as written.
  - reference_delivery: a named delivery to use as a reference or benchmark; args.delivery_id.
  - leave_open_if: budget must stay unallocated under a condition ("only if", "unless"); args.condition is a short verbatim phrase of the condition.
  - creative_requirement: the shipped creative must show or say something; args.element is the verbatim requirement.
  - other: any other funding condition; args.condition verbatim.
  span is the verbatim clause the rule comes from. Leave unused args null.
- ids_mentioned: every ad_, scope_, delivery_ or campaign_ ID written in the question.

Question types:
- benchmark_validity: whether a past, peer or reference report is a fair benchmark.
- next_spend_breakdown: where the next spend is backed and which breakdown (region, language, platform, device) matters.
- commit_today: commit budget now, often with a minimum-outcome rule.
- creative_earns: which creative earns the next amount of budget.
- proxy_metric_credit: a deck credits a creative on a proxy metric (clicks, installs, starts).
- usable_spend_timing: which additional spend can actually be used before a cutoff.
- single_edit_credit: whether one creative edit can be credited for a lift.
- ab_readout: review an A/B report, assigned-arm readout or assignment audit.
- revise_creative: revise after a weak launch; conditional rules.
- placement_review: fund an existing ad whose creative must show a required element.
- max_outcomes_count: how many outcomes the budget can buy.
- net_value_lead: which product leads on contribution or net value.
- split_markets: split an amount across markets.
- test_pricing: price a test per arm or from a placement quote.
- block_quote: whole signed blocks or fixed booking options.
- funnel_disagreement: why an early count and the final result disagree.
- creative_compliance: check the actual image, clip or copy against a signed note, handoff or clearance.
- audit_gate: a source, routing or practice audit must pass before funding.
- ab_readout_freeform: free-form experiment readout.
- language_ab: arms that differ by language.
