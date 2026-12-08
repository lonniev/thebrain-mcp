- The docs and the `search_thoughts`, `get_thought_by_name` and `brain_query` descriptions no
  longer describe the large-brain name and search index as merely lagging. Measured on a
  12,558-thought brain, it permanently lacks whole days of thoughts (`nameExact` found 99% of
  those made 2009-2025, 57% of Jan-early Jun 2026, 42% since Jun 7) and some notes; waiting
  does not fill the holes, and a real write (a rename and back, a note re-save) does. The
  earlier "seconds of lag" wording came from a 10-thought brain. Both are in
  `docs/upstream-limitations.md`, with how to run the reindex script.
