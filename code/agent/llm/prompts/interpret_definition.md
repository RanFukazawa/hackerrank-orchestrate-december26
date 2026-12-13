PROMPT_VERSION: interpret_definition/1
You read the measurement definition attached to an outcome report row. Each item is one definition. Decide whether the row's count can be used as a settled outcome count.

- effect:
  - usable: a plain, signed, reconciled or final count definition, or a funnel/proxy count definition. The count can be used as reported.
  - pending: a review or reconciliation is still open, so the count is not settled yet.
  - partial_window: the reporting window is incomplete (for example the final day is a partial export).
  - unavailable: not a measured qualifying count (a dashboard placeholder, an operational export with unchecked rows, provisional rows, planning-deck attribution).
- reason_span: the verbatim phrase that decides the effect; null only for a plain usable definition.
