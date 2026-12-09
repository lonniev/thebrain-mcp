- BrainQuery refuses a `=~` that would scan the whole brain, before any API
  call, with an error that shows the scoped query built from your own pattern.
  A `=~` is scoped by a starting thought (`{name}` or `{id}`, then a traversal
  such as `-[:CHILD*1..3]->`) or by a searchable word. TheBrain's name search
  finds whole words and word beginnings only, so `.*[Ww].lsh.*` (whose literal
  `lsh` is mid-word) used to come back empty with only the index warning; it is
  now an error pointing at the scoped form. A literal counts when it is at a
  word start: first, or after `^`, `\b`, `\s`, a space or `.*`.
- A node with both `{name: "…"}` and `WHERE … =~` now finds the thought by
  name and lets the regex confirm it; the regex used to ignore the name and
  search for the pattern.
