PROMPT_VERSION: interpret_question/4
You read marketing budget requests. Each item is one request question. Return a RequestSpec for each.

Fields:
- type: the one question type that best describes what the request asks (vocabulary below), or "none" for a plain "which ad and scope should get the budget" request that fits no type.
- facets: other types the question also touches.
- sub_questions: each separate thing the request asks for, in order. id is "q1", "q2", ...; text is the verbatim question sentence or clause; answer_kind is allocation (who gets money and how much), comparison (A/B or benchmark verdict), creative (does a creative meet a requirement / what to change), count (how many), yes_no, or explanation.
- extra_rules: every condition in the text that changes what may be funded or how much. kind:
  - min_outcomes: "require at least N confirmed outcomes" before funding; args.min_outcomes = N.
  - hold_for_test: a dollar amount kept back from rollout for a test, stated as one total; args.amount_usd.
  - block_quote: the text requires booking a whole, indivisible block or quote (no partial blocks). This rule only flags the requirement: do not copy a block price into args (the price comes from the booking records). Set args.ad_id / args.scope_id only if the text names them.
  - per_ad_value: a value per qualifying unit for an ad; args.value_usd and args.ad_id.
  - test_price: the price of a proposed test stated per arm (a cost to compare with the budget left after rollout; it is not taken from the budget). args.per_arm_usd = the media price per arm; args.arms = the number of arms only if the text states it (else null); args.fees_usd = a one-time setup or test fee if stated (else null). Give each number's verbatim span in args.per_arm_usd_span, args.arms_span, args.fees_usd_span.
  - result_date: the date a result must be ready by; args.date exactly as written.
  - reference_delivery: a named delivery to use as a reference or benchmark; args.delivery_id.
  - leave_open_if: what may be funded depends on a condition on the evidence ("only if", "unless", "not if", "leave the budget open if"). Write the condition exactly as the text states it, as one comparison on one fact; never negate it:
    - args.field, one of: qualifying_outcomes (the confirmed count), primary.status, primary.value (for a net-value objective, the net value), secondary.status, secondary.value, spend_usd;
    - args.op, one of: ==, !=, <, <=, >, >= (status fields take only == or !=);
    - args.value, written as text: a number for count, value and spend fields ("0" for "no" or "zero", and for "positive" or "negative" with > or <), or a status for status fields (confirmed, pending, partial_window, unavailable);
    - args.effect: require when funding is allowed only if the condition holds ("fund only if X", "leave the budget open if none meets X"); exclude_pair when funding is ruled out if the condition holds ("unless X", "not if X"); hold_all when the whole budget must stay unallocated if the condition holds;
    - args.subject_ad_id: the ad whose facts the condition is about, only if the text names a different ad from the one being funded, or one ad for the whole request; else null (each pair is checked on its own facts);
    - args.target: the ad the effect applies to, or "all" for every ad; null means the same pairs as the subject;
    - args.span: the verbatim clause the value comes from (the value must be readable from it).
    Use leave_open_if only for conditions on funding. A condition on whether to recommend something about an ad is recommend_if. A condition on what to say, an outcome definition ("count an order if ..."), and "even if" wording are not rules. If a funding condition cannot be written this way, use kind other.
  - max_options: the text caps how many options (ads or bookings) may be funded in total, e.g. "fund no more than two of them". args.n = that number, readable from the span. A limit on how often a single option is bought, or on partial bookings, is not max_options (see block_quote).
  - recommend_if: a recommendation about an ad (a follow-up test, a creative change, a comparison) is to be made only if a condition on the evidence holds. Same args as leave_open_if for the condition (field, op, value, span; never negated), without effect or target; args.target_ad_id = the ad the recommendation is about (required, written in the text); args.subject_ad_id = the ad whose facts the condition reads, only if it differs from target_ad_id (else null). It never changes what is funded. A recommendation whose condition is not a comparison on one fact, or that names no ad, is not a rule.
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
