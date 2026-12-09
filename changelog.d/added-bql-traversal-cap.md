- A BrainQuery visits at most 2,000 thoughts across all its traversals
  (`MAX_TRAVERSAL_VISITS`); past that the traversal stops and the result
  carries a warning that it is truncated. Hop limits are unchanged (an explicit
  upper bound of at most 5), and their errors now name the limit from one
  constant.
- A query reads each thought's graph from TheBrain at most once, and reads
  every graph with siblings when any relationship in the query needs them.
