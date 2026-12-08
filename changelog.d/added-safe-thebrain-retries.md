- Calls to TheBrain's API are retried when sending them again is safe, so a
  single empty-body 5xx, 429 or dropped connection no longer fails the tool.
  Reads, JSON Patch updates, deletes and link creation (TheBrain upserts by
  thought pair) are retried on 500/502/503/504, 429 and transport faults, up
  to 3 sends with capped, fully-jittered backoff. A 429's `Retry-After` is
  honoured up to 10 s; a longer one fails at once.
- Thought creates, note updates and appends, and URL attachments are resent
  only when TheBrain cannot have acted on them (a 429, or a fault before the
  request left the server), so a write that may have landed is never
  duplicated. File uploads are never resent.
- A retried DELETE that answers 404 after an earlier send may have landed now
  succeeds, returning `already_absent: true`.
