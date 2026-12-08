- A create whose answer was lost (a 5xx, or a timeout after sending) is looked
  for before anything is sent again: in the source thought's graph, the name
  index, then the change log. If it landed it is returned with
  `deduplicated: true`, and its #207 name repair is redone. If the change log
  shows it did not land, it is sent once more (D1).
- A create whose follow-up PATCH fails (the #207 name repair, thought colours,
  link styling) still fails, but the result now carries the new `id` and the
  `pending` fields, so callers update it instead of creating a twin (D1).
- `brain_query` MERGE, `event_for_person` (person, Year, Month and Day) and
  `scan_orphans` (the Orphanage) look for an existing thought under its parent
  or linked thought first, then in the name index, then among creates in the
  change log over the last 30 s. A thought made seconds earlier is no longer
  duplicated because the name index had not caught up (D4, #188).
- MERGE checks whether a link exists by reading it by pair
  (`GET /links/{brain}/{A}/{B}`) instead of through the lagging graph.
- An append whose answer was lost is checked against the note read just
  before it: if the text landed it is not sent again; if the note is
  unchanged it is sent once more (D12).
