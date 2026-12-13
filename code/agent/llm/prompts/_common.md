Rules for every item:
- Read only the text of that item. Items in one request are independent; never carry a fact from one item into another.
- Answer every item exactly once, with its item_id copied unchanged.
- Spans are verbatim: copy the exact characters of the item text (you may trim leading and trailing words, never rephrase, never join two separate passages into one span).
- Every number, ID and date you output must appear inside the span given for it. Never compute, convert or round a number.
- If something is not stated, use null (or an empty list). Do not guess.
- If an item carries previous_errors, your earlier reading of it was rejected for those reasons; fix them.
