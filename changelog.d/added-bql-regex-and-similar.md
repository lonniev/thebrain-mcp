- BrainQuery `=~` is now a real regular expression, as in Cypher: full Python
  `re` syntax, a case-sensitive full match on the name, `(?i)` to ignore case.
  TheBrain cannot list thoughts, so a regex filters a region: the names of the
  thoughts a traversal reaches from a thought matched by `{name}` or `{id}`
  (or confirms that thought itself). A runaway pattern is stopped after 1
  second.
- `SIMILAR` keeps the old fuzzy `=~` lookup: exact name first, then ranked
  search.
