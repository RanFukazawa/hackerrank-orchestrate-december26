PROMPT_VERSION: interpret_audit/1
You audit the assignment of one A/B test arm. Each item is the arm's assignment method, changed element and held-fixed text. Flag anything that stops a clean causal comparison.

- flags (vocabulary in the schema):
  - clean_assignment: the text affirms randomized, exclusive assignment (eligibility set before randomization, mutually exclusive arms, deduplicated roster, disjoint subjects, random draw from one eligible audience).
  - contaminated: arms mixed or refilled (audience expansion, refill under the other label, overlap that cannot be cleared, keys that cannot be joined back).
  - cross_listed: subjects drawn from an open list with no cross-list key.
  - repeat_panel: a panel or roster of returning or already exposed people.
  - eligibility_after_randomization: eligibility applied after assignment, or arms not sharing one eligibility check.
  - cta_difference_reported: a handoff reports a CTA difference that is not the declared change.
  - audit_open: a publisher or audit check is still open.
  - key_mapping_mismatch: subject keys mapped through a different household or CRM mapping.
  - session_keyed_measure: the measure is keyed to sessions instead of subjects.
  - post_hoc_adjustment: counts were added or adjusted in one arm after the fact.
  A declared treatment ("the CTA changed from X to Y") is the change under test, not a flag.
- clean: true only if clean_assignment is flagged and no other flag is.
- changed_element: the verbatim phrase naming what changed between the arms, or null.
- evidence_spans: one {flag, span} per flag, span verbatim.
