- The lag warnings now rest on measurements. On 2026-12-08 the consistency probe,
  run live on API v1 and v2, found the graph showing every write within 0.3-0.5 s
  and the name and search index showing creates and renames after a median of
  3-7 s (worst seen 8 s). The old "hours-to-days" graph warning is gone from the
  server instructions, tool descriptions and `docs/upstream-limitations.md`,
  which now holds the measured tables (§5). Large and desktop-synced brains were
  not measured, and the docs say so.
- The probe names everything it makes `zz-lag-probe-…`, polls every 0.5 s by
  default (0.25 s drew HTTP 429), waits out rate limits when it deletes what it
  made, asks again when a missing-thought delete is rate limited, and prints
  `CLEANUP FAILED` with the ids if a delete never succeeds.
