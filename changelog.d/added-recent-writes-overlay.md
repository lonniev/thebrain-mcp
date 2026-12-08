- Each patron session remembers the thoughts it created, renamed or deleted
  in the last 60 s (up to 500, using tollbooth-dpyc's `SessionCache`) and
  merges them into name lookups and search while TheBrain's index catches up.
  A thought you just made is found by `get_thought_by_name`, `search_thoughts`,
  BQL and wikilinks at once (marked `source: "session_overlay"` in search and
  listed first). A thought you just deleted, or the old name of one you just
  renamed, is no longer returned. Every overlay hit is read back by id first.
- `search_thoughts` adds `indexLagSeconds: 15` when this session wrote in the
  last 15 s. When a names-only search finds nothing, it tries the exact-name
  lookup and returns that hit with `source: "name_exact"`.
