- tollbooth-dpyc 0.133.0 → 0.133.1. A second courier request (npub proof, peer grant,
  signature) while the first can still be answered now returns the open
  request's nonce instead of replacing it, and sends no second DM; a process
  that remembers an older channel checks the vault before refusing a nonce.
