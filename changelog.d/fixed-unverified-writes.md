- `update_thought` reads every changed field back, not only a type change, and
  `brain_query` SET now catches a type change TheBrain silently refused (#187):
  the entry says `typeChangePersisted: false`, the query lists the error, and
  the returned thought keeps its old type (D5).
- Deleting a link TheBrain refused (HTTP 400) is no longer reported as done
  when the read that checks for a stale link fails; only a 404 on that read
  means the link is gone. A 400 is now recognised by its HTTP status, not by
  "400" appearing in an error message (D7).
