- **Behaviour change:** an unscoped `=~` is refused before any API call, as a
  full scan of the brain, with an error that shows the scoped query built from
  your own pattern. `MATCH (n) WHERE n.name =~ "(?i).*walsh.*" RETURN n`, which
  searched names in the first `=~` release, now needs a starting thought:
  `MATCH (p {name: "…"})-[:CHILD*1..3]->(n) WHERE n.name =~ "(?i).*walsh.*" RETURN n`.
  `=~` no longer searches or warns about the search index; use `CONTAINS`,
  `STARTS WITH`, `ENDS WITH` or `SIMILAR` to look thoughts up by name.
- A node with both `{name: "…"}` and `WHERE … =~` now finds the thought by
  name and lets the regex confirm it; the regex used to ignore the name.
- A `(?i)` flag placed after the start of a `=~` pattern gets an error that
  shows the corrected pattern, instead of Python's "global flags not at the
  start of the expression".
