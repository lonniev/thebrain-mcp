- A BrainQuery visits at most 2,000 thoughts across all its traversals
  (`MAX_TRAVERSAL_VISITS`); past that the traversal stops and the result
  carries a warning that it is truncated. Hop limits are unchanged (an explicit
  upper bound of at most 5), and their errors now name the limit from one
  constant.
- A `(?i)` flag placed after the start of a `=~` pattern gets an error that
  shows the corrected pattern, instead of Python's "global flags not at the
  start of the expression".
