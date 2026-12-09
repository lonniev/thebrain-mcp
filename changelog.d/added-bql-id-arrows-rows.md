- BrainQuery matches by id: `MATCH (n {id: "..."})` and `WHERE n.id = "..."`
  fetch the thought directly, and a wrong id says it is not in the brain.
- Left `<-[...]-` and undirected `-[...]-` arrows for MATCH. CREATE, MERGE and
  relationship DELETE need a forward arrow, so a write is never flipped.
- A MATCH with relationships also returns `rows`, one per matched path, so a
  source is paired with what it reached. A path never comes back through a
  thought already on it.
