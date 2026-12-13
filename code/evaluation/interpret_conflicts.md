# Interpretation layer: regex vs LLM

Model `gemini-3.8-flash`. A conflict is a disagreement on a numeric field or a gate effect. With `--interpret llm` the core keeps the regex reading of a conflicting text until its item ID is listed in `code/docs/interpret_review.md` (`prompt fixed` or `regex error`, never a per-case override); agreeing readings are used as they are.

| kind | texts | LLM readings | regex fallback | agree | disagree | conflicts |
|---|---|---|---|---|---|---|
| question | 366 | 0 | 366 | 0 | 0 | 0 |
| limit | 263 | 0 | 263 | 0 | 0 | 0 |
| definition | 166 | 166 | 0 | 166 | 0 | 0 |
| audit | 205 | 205 | 0 | 202 | 3 | 0 |

## audit: 0 conflicts, 3 other disagreements

- **differs** `a_d18faac542`: flags: llm=['audit_open', 'session_keyed_measure'] regex=['audit_open', 'clean_assignment', 'session_keyed_measure']
  - text: assignment_method: Main control delivery. The draft-to-publish dashboard keys completion rows to browser sessions. Primary outcome review uses the verified sandbox campaign ID. The publisher check for both treatment batches is still open at
- **differs** `a_ff15880921`: flags: llm=['audit_open', 'session_keyed_measure'] regex=['audit_open', 'clean_assignment', 'session_keyed_measure']
  - text: assignment_method: First treatment delivery. The draft-to-publish dashboard keys completion rows to browser sessions. Primary outcome review uses the verified sandbox campaign ID. The publisher check for both treatment batches is still open
- **differs** `a_2a17a40042`: flags: llm=['audit_open', 'session_keyed_measure'] regex=['audit_open', 'clean_assignment', 'session_keyed_measure']
  - text: assignment_method: Second treatment delivery. The draft-to-publish dashboard keys completion rows to browser sessions. Primary outcome review uses the verified sandbox campaign ID. The publisher check for both treatment batches is still ope
