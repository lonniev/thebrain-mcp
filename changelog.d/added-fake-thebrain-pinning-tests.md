- An in-memory fake of TheBrain's cloud API (`tests/fakes/fake_brain.py`) that
  the real client talks to through an httpx `MockTransport`. It models the
  graph and search-index propagation lag on a manual clock, the vendor quirks
  this server already works around, and injected 5xx, 429 and timeout faults,
  including a timeout on a write that landed. `TheBrainAPI` gains an optional
  `transport` argument for this; production keeps httpx's default transport.
- Characterization tests pin today's behaviour of every write and search tool
  against the fake, quirks included, ahead of the consistency work. No tool
  behaviour changes.
