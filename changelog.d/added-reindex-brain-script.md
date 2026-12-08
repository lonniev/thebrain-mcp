- `scripts/reindex_brain.py` puts thoughts and notes that TheBrain's cloud index has lost back
  into it. It walks the brain from its home thought, finds each thought `nameExact` can't, and
  renames it to `Mr <name>` and back (confirmed by id); with `--notes` it re-saves notes that
  full-text search can't find. It journals each original name to disk (fsynced) before writing
  and puts back any entry a crash left open before doing anything else; `--dry-run` writes
  nothing, `--limit`, `--rate`, `--resume` and `--state-dir` are there for a long run. The key
  comes from `THEBRAIN_API_KEY` or the macOS Keychain item `thebrain-api`. The probe and the
  script now share `scripts/_thebrain_cli.py` (key lookup, rate-limit patience).
