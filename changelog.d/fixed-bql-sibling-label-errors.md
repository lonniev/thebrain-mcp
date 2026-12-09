- BrainQuery `-[:SIBLING]->` returns siblings; it asked TheBrain for a graph
  without them and always came back empty.
- `RETURN n` includes the thought's `label`.
- `COUNT`, `DISTINCT`, `ORDER BY`, `SKIP`, `LIMIT`, `AS`, `<>`, `!=`,
  `RETURN n.label` / `n.typeId` and a bare `--` get a plain error naming the
  problem, and syntax errors list what was expected in words instead of
  lark's `__ANON_n` token names.
- `MATCH ... CREATE` and `MATCH ... MERGE` wrote the MATCH relationships again
  as links; they now write only their own CREATE/MERGE relationships.
