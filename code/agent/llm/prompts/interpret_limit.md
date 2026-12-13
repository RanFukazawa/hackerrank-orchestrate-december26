PROMPT_VERSION: interpret_limit/1
You read spend-limit notes attached to an (ad, scope) pair. Each item is one note. Return a LimitReading for each.

Fields:
- status_tags: what kind of note this is (vocabulary in the schema): signed_handoff, signed_clearance, approval, backup, ops_update, next_release, next_window (applies to a later window), provisional (preliminary or unsigned), revised, superseded_note (says an earlier spec is superseded), cross_check, not_current (not approved for the current booking), signed_block (an indivisible booking), finance_terms (signed contribution terms), ops_cap (an operations cap stated in the text).
- creative_requirement: what the shipped creative must show, say or be, or null if the note sets no creative condition. text_span is the verbatim requirement passage; elements are the verbatim required elements (quoted phrases, CTA labels, visual details); media_kind is text_only, image, gallery or video when the note requires one; max_video_seconds when it caps the played length.
- test_terms: test pricing and sizing, or null: per_arm_usd (price per test arm), setup_usd (one-time fee), required_per_arm (distinct people each arm must book or include), available_per_arm, daily_per_arm (assigned per arm per day), review_days (days to allow after delivery).
- contribution_usd: contribution per qualifying order or unit. block_quote_usd: the total of a whole booking. cap_in_text_usd: a spend cap stated in the text.
- no_capacity: true only if the note says there is no remaining capacity.
- spans: one {field, span} per number you output. field is the field name (test terms as "test_terms.per_arm_usd", the video cap as "creative_requirement.max_video_seconds").
- notes: other sentences that matter, verbatim.
