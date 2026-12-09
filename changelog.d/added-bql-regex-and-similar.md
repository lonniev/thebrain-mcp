- BrainQuery `=~` is now a real regular expression, as in Cypher: a
  case-sensitive full match on the name, `(?i)` to ignore case. A top-level
  `=~` searches names for the pattern's literal text (up to 200 results per
  term), applies the regex, and warns that the search index can be incomplete.
  Patterns over 200 characters, nested quantifiers, backreferences and
  lookarounds are refused, and matching stops after 1 second.
- `SIMILAR` keeps the old fuzzy `=~` lookup: exact name first, then ranked
  search.
