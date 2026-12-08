- Every write tool's successful answer now carries `status` alongside the
  unchanged `success`: `confirmed` once a read by id shows the change, or
  `accepted_pending` when TheBrain accepted the write but no read by id showed
  it within about 3 s (reads at 0, 0.2, 0.6, 1.4 and 3 s). Thought, link, note
  and attachment creates, updates and deletes, reparents and morphs, and each
  `brain_query` SET entry are all checked.
- URL and file attach tools return the new attachment's `id` (D11). When
  TheBrain's answer has no id, it is found in the thought's attachment list.
