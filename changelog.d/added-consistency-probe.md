- `scripts/probe_consistency.py` measures how long TheBrain's read paths (by
  id, graph, nameExact, search, change log) take to show creates, renames,
  links and deletes. It also records what deleting a missing thought answers,
  then cleans up. It only runs against a brain whose exact name is passed in
  and that holds few thoughts. `docs/upstream-limitations.md` §5 says how to
  run it. The test suite exercises it against the fake TheBrain.
