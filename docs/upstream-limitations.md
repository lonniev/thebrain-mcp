# Upstream (TheBrain API) limitations & our mitigations

TheBrain's cloud REST API (`api.bra.in`) has two behaviours that shape how this server
must read and write. They are **vendor-side** — not bugs in this MCP — and are tracked on
TheBrain's own tracker. This note records what they are, how we verified them, and the
stance our tools take so we don't re-litigate them.

## 1. The graph endpoint is a projection that trails writes by under a second

`GET /thoughts/{brainId}/{thoughtId}/graph` reads a projection of the command store, not
the store itself. **Measured 2026-12-08 (§5): it showed creates, renames, deletes, links and
unlinks within about 0.3–0.5 s, on API v1 and v2 alike.**

It used to be much worse. On 2026-07-18 the graph endpoint was seen returning renamed or
deleted thoughts with their old values long after `GET /thoughts/{id}` (the command store)
had the new state or a 404 ("hours-to-days"). The 2026-12-08 measurement did not reproduce
that, so the §1 rule below no longer rests on a long lag. It rests on the fact that a read
by id is as cheap, and is the store itself. Two things the measurement does **not** cover:
a large brain, and a brain the desktop app syncs (see "Do not create throwaway test nodes"
below). The July behaviour may still apply there.

- Upstream: [TheBrainTech/thebrain-api-quickstart-python#2](https://github.com/TheBrainTech/thebrain-api-quickstart-python/issues/2)
- Seen live 2026-07-18: after `PATCH name`/`typeId` and `DELETE`, `GET /thoughts/{id}`
  returned the correct new state / 404, while the graph endpoint still returned the deleted
  thought under its pre-rename name.

### Authoritative vs cached — the read-after-write rule

| Purpose | Use | Why |
|---|---|---|
| Verify a mutation you just made | `get_thought` (by ID), the write tool's own response, or `get_modifications` | Command store / change-log — fresh, authoritative |
| Confirm a delete or a type/link change | `get_modifications` (change-log) | Logs them with old and new values; the graph is the slowest to show them |
| Fast traversal / find older IDs / established structure | `get_thought_graph(_paginated)` | Convenient; trails writes by under a second (§5), so don't read it back to confirm a write |

**Rule:** never confirm a write by reading `get_thought_graph`. Confirm by ID with
`get_thought`, or via the change-log `get_modifications`. (`morph_thought`'s retype
read-back already does this.)

### The change-log — a third, uncached endpoint

`GET /brains/{brainId}/modifications` is an append-only, **uncached** audit feed that records
every operation (`CREATED` 101, `DELETED` 102, `CHANGED_NAME` 103, `SET_TYPE` 203,
`MOVED_LINK` 402, …) with old→new values and timestamps. It is the closest thing the API has
to the desktop "sync" and reflects writes promptly, so we use it two ways:

- **Write-confirmation** — the `change_confirmed()` helper (`tools/stats.py`) scans it for the
  op just made; `delete_thought`, `morph_thought`, and `update_thought` accept `confirm=True`
  to attach a `confirmation` block. It's *stronger* than `get_thought`-by-ID for **deletes**
  (logged with the old name vs. a bare 404) and **type/link** changes the graph is slow to show.
- **Activity / peer-work discovery** — `get_modifications` (with `source_id` / `source_type` /
  `mod_types` filters) answers "what changed since T," so an agent can pick up peer work.

**Attribution caveat:** every entry carries one **account-level `userId`** (the TheBrain API-key
owner). It distinguishes human-desktop vs API activity, but **not one DPYC agent from another** —
all agents share the operator's key. Peer discovery is therefore by **time + content**, not by
author. True per-agent attribution would require *us* to stamp the acting agent's npub into a
label / note / link-name convention on every write (deferred — see below).

## 2. The search / name index trails writes by seconds, and on a large brain it has lasting holes

Two different things, which an earlier version of this note ran together:

1. **Lag (small brains, and for new writes).** Measured 2026-12-08 (§5) on a 10-thought
   brain: `nameExact` and names-only search showed a create after a median of 2.7–5.2 s (max
   5.9 s) and a rename after a median of 5.9–7.3 s (max 8.3 s), within the vendor's
   documented 15 s. A delete left the old name findable for up to about two seconds. So
   expect a new or renamed name to be invisible to lookup and search for up to about 10 s
   (the server's 15 s `INDEX_LAG_SECONDS` covers it).
2. **Holes (large brains).** On a large brain the index **permanently lacks** many thoughts
   and notes: waiting does not help. See "The index has holes" below. The 10-thought vault
   could not show this, which is why the first version of this note said the large-brain
   problem was "not tested" and described only lag.

`GET /search/{brainId}` and the `nameExact` parameter return empty/404 for many thoughts in
a large brain, even though those thoughts are reachable by ID and by graph traversal.

- Upstream: [TheBrainTech/thebrain-api-quickstart-python#1](https://github.com/TheBrainTech/thebrain-api-quickstart-python/issues/1)
- Affects `get_thought_by_name`, `search_thoughts`, wikilink name-resolution, and BQL
  name-based matching (all inherit the index).

**Rule:** a name hit is real, but a **miss is not proof of absence**, and on a large brain
it is not even a sign that the thought is new. Never create a duplicate node because a name
lookup came back empty — verify by ID or by traversing from a known neighbour first. (This
false-negative is what caused a duplicate-stub creation in issue #188.)

### The index has holes

Measured 2026-12-08 on "My Thoughts" (12,558 thoughts), read-only. A breadth-first graph walk
from the home thought gave a sample of 1,783 thoughts, and each was looked up with
`nameExact` under its exact name:

| created | found by `nameExact` |
|---|---|
| 2009–2025 | 1,257 of 1,273 (99%) |
| 2026-01 to 2026-06-06 | 158 of 275 (57%) |
| 2026-06-07 to 2026-12-08 | 99 of 235 (42%) |

What the measurements showed:

- **The holes follow dates.** A whole day of thoughts is either all found or all missing,
  which suggests something that went wrong in the past (an indexing job that stopped, or a
  restore) rather than random loss. The cause is not known.
- **They do not close by themselves.** An untouched control thought was still missing ten
  minutes after the others had been fixed.
- **Notes have holes too.** Full-text search found notes last modified on Dec 3 and Dec 8,
  and did not find notes last modified on June 16 (search hits on a note come back as type 3,
  "attachment", with the Notes.md attachment id). Link labels never appear in search results.
- **A real write puts a thought back.** Renaming "John Walsh" to "Mr John Walsh" and back
  made it findable by `nameExact`, names-only search and full-text search within 5 s, and it
  was still findable 10 minutes later. Reading both versions back showed the thought
  identical except for its modification time. An untouched control thought stayed missing.
  Re-saving a note through `POST /notes/{brain}/{thought}/update` got the note indexed
  within 22 s.
- **An identical write does nothing.** A PATCH that sets a name or label to the value it
  already has answers 200 but registers no modification and no change-log entry, and the
  thought is not re-indexed. The rename has to be a real change.

### Putting thoughts back into the index: `scripts/reindex_brain.py`

The script does that rename-and-revert for every thought the index can't find, and with
`--notes` the note re-save for every note it can't find. It talks to the TheBrain API
directly (through this repo's client: retries, 429 handling, API v2 by default), not through
the MCP server, and is meant to run on your own machine for hours, behind other work:

    uv run python scripts/reindex_brain.py --dry-run --limit 20   # look first; writes nothing
    uv run python scripts/reindex_brain.py --notes                # do it
    uv run python scripts/reindex_brain.py --notes --resume       # pick up after a stop

Options: `--brain-id` (default `THEBRAIN_BRAIN_ID`, else the only brain the key sees),
`--dry-run`, `--limit N` (stop after N tickles, a tickle being one rename-and-revert or one
note re-save), `--rate` (seconds before each API call, default 1), `--state-dir` (default
`~/.thebrain-reindex`), `--resume`, `--notes`, `--no-verify`, `--api-version`.

The key is read from `THEBRAIN_API_KEY`, else from the macOS Keychain item with service name
`thebrain-api` (`security add-generic-password -s thebrain-api -a "$USER" -w` prompts for it).
It is never printed or logged.

How it works:

- **Walk.** Breadth-first from the brain's home thought over parents, children, jumps, tags
  and type (siblings come through the parents). It does not use the change log, which only
  keeps the most recent 1,000 entries. A thought nothing reachable links to is not visited;
  a finished run prints `not_reachable_from_home` (the brain's own thought count minus
  those walked). It makes one request every `--rate` seconds (default 1), about two per
  thought, or about four with `--notes`. A live dry run with `--notes` on 2026-12-08 checked
  219 thoughts in 806 s (3.7 s each), so 12,500 thoughts would take about 13 hours at the
  default rate (about 7 without `--notes`). Lower `--rate` to go faster; TheBrain answers
  429 when pushed, which the script waits out.
- **Names.** Each thought is looked up with `nameExact` under the exact name read from the
  graph. If our thought isn't in the answer, it is renamed to `Mr <name>`, then back to
  exactly the original, and the original is confirmed by reading it back by id. Thoughts the
  index already finds are not written to. An empty name is skipped (nothing to look up).
  A name too long for the prefix (over 1,021 characters; names over 1,024 are refused) loses
  its last character instead of gaining a prefix, and gets it back. When another thought has
  the same name, `nameExact` may answer that one (it answers the first match), so
  names-only search settles whether ours is indexed.
- **Notes (`--notes`).** The note's markdown is read, and up to three words are searched for
  in full text: words of at least 7 letters that appear once in the note, are not in a short
  list of common long words or in the thought's name, and are not part of a URL or link
  target. The longest are used, so they are likely to be rare, because a common word fills
  the capped result list (100) without our note. If any search shows this thought's note, it
  is indexed. If none does and at least one search came back with fewer than 100 results,
  the note is missing and is re-saved unchanged. If every search came back full, it is
  "inconclusive" and left alone. A note with no such word is skipped. The re-save is read
  back and compared (line endings and surrounding whitespace aside); a note that read
  differently is written again from a backup file. TheBrain's note save turns CRLF into LF,
  which is accepted.
- **Crash safety.** The original name (or the path of the note's backup) is written to
  `journal.jsonl` and fsynced before the first write to that thought. At start-up, before
  anything else, each entry not marked restored is put right: the thought is read by id and,
  if it still has the temporary name, renamed back. A thought someone else renamed in the
  meantime is left as it is. If a revert can't be made, the run stops with the entry still
  open.
- **State.** `--state-dir/<brain-id>/` holds `journal.jsonl`, `progress.jsonl` (one line per
  thought handled, which `--resume` continues from; a run without `--resume` sets the old
  file aside and starts over) and `note-backups/`. A dry run writes nothing, there or to
  the brain; it only reports unfinished journal entries. Only one run at a time can use a
  state directory.
- **Afterwards.** Unless `--no-verify`, it waits 15 s and asks the index again about what it
  wrote, and reports `verify_*_findable` and `verify_still_missing`.

What it doesn't know: whether rewriting the markdown of a note that holds rich content
(tables, images) loses anything. The check compares what comes back with what was sent and
restores from the backup if it differs, but it was tested on plain notes. Try `--limit` first.
It renames types and tags too, briefly. If the desktop app is syncing at that moment it may
see the temporary name for a second or two.

## 3. Desktop-synced links cannot be deleted via the API (a hard write limit)

Links that originated in the TheBrain desktop app are refused by `DELETE /links/...`.
Because a thought's parent and **type** are expressed as links, this makes programmatic
**reparent** and **relink-retype** of desktop-origin thoughts impossible — the old link
cannot be removed, so the move cannot persist.

- `morph_thought` handles this honestly (issue #186 / PR #189): it detects the undeletable
  link, rolls back atomically, and returns `success: false` naming the link — rather than
  reporting a false success.
- Note the interaction with §1: a PATCH to the scalar `typeId` *does* land in the command
  store, but the visible/graph type is governed by the type-**link**, so a desktop-origin
  thought's type will not change via PATCH regardless.


## 4. POST create HTML-entity-encodes thought name/label; PATCH does not

`POST /thoughts/{brainId}` HTML-entity-encodes characters in the standard HTML
entity set (`&`, `<`, `>`, `"`, `'`) when persisting `name` and `label`.
`PATCH /thoughts/{brainId}/{thoughtId}` (JSON Patch) stores the same characters
verbatim. Observed 2026-07-31 (issue #207): creating `Growth & Adoption Strategy`
persisted `Growth &amp; Adoption Strategy`; a subsequent update with the clean
name fixed it.

### Mitigation

`TheBrainAPI.create_thought` detects HTML-sensitive characters in the requested
`name`/`label` and immediately re-PATCHes the verbatim values after a successful
create. All create callers (the `create_thought` tool and BrainQuery CREATE/MERGE)
go through this client method, so the repair is shared. Clean names incur no
extra request.

## 5. Measured lags (2026-12-08)

`scripts/probe_consistency.py` was run on 2026-12-08 against "MCP Credential Vault" (10
thoughts), once on API v1 and once on API v2, 3 rounds each. Each round creates, renames,
links and deletes probe thoughts (named `zz-lag-probe-…`), then polls from a second client
(one with no session overlay) until each read path shows each change. Everything it made
was deleted, and the brain's own thoughts, links, notes and attachments were checked
unchanged afterwards. Seconds until the read path shows the write (3 samples per cell;
polls were 0.5 s apart, so anything under about 0.5 s means "seen on the first check", and
larger values are good to about ±0.5 s):

**API v1**

| write | read path | n | missed | min s | median s | max s |
|---|---|---|---|---|---|---|
| create | by_id | 3 | 0 | 0.13 | 0.13 | 0.14 |
| create | graph | 3 | 0 | 0.27 | 0.27 | 0.31 |
| create | name_exact | 3 | 0 | 2.83 | 5.16 | 5.89 |
| create | search | 3 | 0 | 3.34 | 5.45 | 6.29 |
| create | change_log | 3 | 0 | 0.87 | 0.90 | 1.06 |
| rename | by_id | 3 | 0 | 0.13 | 0.13 | 0.14 |
| rename | graph | 3 | 0 | 0.26 | 0.27 | 0.30 |
| rename | name_exact | 3 | 0 | 4.28 | 5.94 | 6.13 |
| rename | name_exact_old_gone | 3 | 0 | 0.57 | 0.57 | 0.60 |
| rename | search | 3 | 0 | 4.71 | 6.29 | 6.71 |
| rename | change_log | 3 | 0 | 1.06 | 1.17 | 1.20 |
| link | by_id | 3 | 0 | 0.13 | 0.13 | 0.13 |
| link | by_pair | 3 | 0 | 0.25 | 0.26 | 0.26 |
| link | graph | 3 | 0 | 0.40 | 0.41 | 0.42 |
| unlink | by_id | 3 | 0 | 0.13 | 0.13 | 0.14 |
| unlink | graph | 3 | 0 | 0.28 | 0.28 | 0.30 |
| delete | by_id | 3 | 0 | 0.13 | 0.13 | 0.14 |
| delete | graph | 3 | 0 | 0.27 | 0.28 | 0.28 |
| delete | name_exact | 3 | 0 | 0.45 | 0.49 | 0.51 |
| delete | search | 3 | 0 | 0.79 | 0.93 | 1.08 |
| delete | change_log | 3 | 0 | 0.93 | 1.06 | 1.21 |

**API v2**

| write | read path | n | missed | min s | median s | max s |
|---|---|---|---|---|---|---|
| create | by_id | 3 | 0 | 0.14 | 0.15 | 0.18 |
| create | graph | 3 | 0 | 0.30 | 0.31 | 0.33 |
| create | name_exact | 3 | 0 | 1.91 | 2.68 | 2.87 |
| create | search | 3 | 0 | 2.22 | 3.07 | 4.40 |
| create | change_log | 3 | 0 | 1.07 | 1.24 | 2.19 |
| rename | by_id | 3 | 0 | 0.14 | 0.14 | 0.15 |
| rename | graph | 3 | 0 | 0.28 | 0.29 | 0.30 |
| rename | name_exact | 3 | 0 | 5.62 | 6.47 | 6.81 |
| rename | name_exact_old_gone | 3 | 0 | 0.58 | 0.72 | 0.91 |
| rename | search | 3 | 0 | 4.97 | 7.27 | 8.31 |
| rename | change_log | 3 | 0 | 1.04 | 2.29 | 2.51 |
| link | by_id | 3 | 0 | 0.14 | 0.14 | 0.15 |
| link | by_pair | 3 | 0 | 0.28 | 0.28 | 0.28 |
| link | graph | 3 | 0 | 0.43 | 0.44 | 0.44 |
| unlink | by_id | 3 | 0 | 0.14 | 0.14 | 0.16 |
| unlink | graph | 3 | 0 | 0.29 | 0.31 | 0.31 |
| delete | by_id | 3 | 0 | 0.14 | 0.16 | 0.17 |
| delete | graph | 3 | 0 | 0.30 | 0.34 | 0.35 |
| delete | name_exact | 3 | 0 | 0.47 | 0.64 | 0.69 |
| delete | search | 3 | 0 | 0.80 | 1.51 | 2.26 |
| delete | change_log | 3 | 0 | 0.97 | 1.66 | 2.40 |

What it says:

- **By id (the command store): about 0.13 s, which is just the request.** It is always
  current, for creates, renames, links, unlinks and deletes. This is what the write tools
  confirm against.
- **Graph: 0.26–0.45 s on both versions**, for every kind of write, including the updates
  and deletes that used to be reported as lagging for hours.
- **`nameExact` and names-only search: seconds.** A create showed after a median 2.7–5.2 s
  (max 5.9 s), a rename after a median 5.9–7.3 s (max 8.3 s). Deletes disappeared faster
  than creates appeared (max 2.3 s). The documented ceiling is 15 s, and nothing came near
  it. Of the three, the name lookup is the one that most needs the session overlay.
- **Change log: about 1 s, up to 2.5 s.** It is slower than reading by id, so use it for
  proof of deletes and type or link changes, not as the first check.
- **v1 and v2 do not differ in lag.** The v2 table's higher maxima (search 8.3 s against
  6.7 s, change log 2.5 s against 1.2 s) are within what three samples and a 0.5 s poll
  allow. Two earlier v1 runs the same day (one at a 0.25 s poll, one at 0.5 s) landed in the
  same ranges, so there is no sign of a version effect.
- **Deleting a thought that is not there answers 404 on both versions** (with a problem
  details body on both).

Limits: a 10-thought brain on a quiet day, 3 samples per cell, one run per version (plus
the earlier v1 runs). A busy API and a desktop-synced brain were not measured. A large brain
was measured separately, and for the index it is a different story: lasting holes, not lag
(§2, "The index has holes"). The probe backs off on HTTP 429, which it hit when polling at 0.25 s, so the
default poll is now 0.5 s.

### Re-measuring

The probe creates, renames, links and deletes thoughts, then polls until each read path
shows each change:

- by id
- graph
- nameExact
- names-only search
- change log

It also records what deleting a missing thought answers, then deletes everything it made
(waiting out rate limits so nothing is left behind; if a delete still fails it prints
`CLEANUP FAILED` with the ids). Every thought it makes starts with `zz-lag-probe-`, so a
stray is easy to find and delete. Because it writes, **it refuses to run unless the brain's
name is exactly `--scratch-brain-name` and the brain has no more than `--max-thoughts`
thoughts.** Never point it at a brain the desktop app syncs, since desktop sync has
resurrected API deletes.

    THEBRAIN_API_KEY=... uv run python scripts/probe_consistency.py \
        --brain-id <uuid> --scratch-brain-name "<exact name>" --rounds 3 --markdown \
        --api-version v2

The change log keeps an entry for every probe write, and nothing deletes those.

## 6. API v2 (the default since this server moved to it)

The client sends every call under `/v2/` (`THEBRAIN_API_VERSION=v1` returns to
the unversioned v1 paths). Where v2 answers differently, the server either
keeps v1's output or says so here:

| Difference | v1 | v2 | What the server does |
|---|---|---|---|
| Times | zoneless UTC | UTC ending in `Z` | Reads both as zoneless UTC; outputs unchanged. |
| Create with no `acType` | private | public | Sends `acType: 1` when the caller names none, so it stays private. |
| Link thickness read | hundredths of a pixel, `-1` default | pixels, `null` default | Passed through: `get_link` reports v2's pixels. |
| Note append | text added straight after the note | text starts a new paragraph unless it begins with a line break | Passed through: appends are now separated. |
| URL already attached | attached again | 409 `UrlAlreadyAttached` with its id | Answers that attachment, with `alreadyAttached: true`. |
| PATCH with a path it can't patch | applies the rest, 200 | 400, nothing applied | Passed through as an error. |
| Name over 1024 characters | accepted | 400 | Passed through as an error. |

Two documented writes (in both versions) are now used:

- **One-PATCH reparent.** A thought with one parent link has that link's
  `thoughtIdA` patched to the new parent; the link keeps its id, name and
  colour (`moved_link_id`). Several parents, or a refused PATCH, fall back to
  delete-and-create, including its abort for desktop-synced links (§3).
- **Type-link retype.** When a `typeId` PATCH reads back unapplied (#187), a
  `relation` 2 link from the thought to the type is posted, which sets the
  type (`typeChangeVia` / `via: "type_link"`).

### Checked live on 2026-12-08 (v2, "MCP Credential Vault", probe-named thoughts only)

Create, rename (with an `&` in the name, which PATCH stores unescaped), note create and
append, link create with thickness, link update, link delete, URL attach and delete, a
repeated URL attach, one-PATCH reparent, retype by PATCH, delete with `confirm`, and the
type-link retype all worked, and each tool reported `status: confirmed`:

- A note `First.` then an append of `Second.` reads back as `First.\n\nSecond.`.
- A link created with thickness 3 reads back 3; a thickness of 2.5 reads back 2.5 on v2 and
  250 on v1. A link with no thickness reads `null` on v2 and `-1` on v1.
- A repeated URL (with the host's letter case changed) answers the first attachment's id
  with `alreadyAttached: true`; the live 409 body does carry the id the server reads.
- A one-parent reparent moves the link in place (`moved_link_id`), and the change log
  records `MOVED_LINK`.
- Posting a `relation` 2 link from a thought to a type sets that thought's type, replacing
  the old one, and answers a fresh link id. (The PATCH retype was not refused in this
  brain, so the type link was exercised on its own, not as a fallback.)
- A name over 1024 characters answers 400 and the PATCH of a field that cannot be patched
  answers 400 with the list of fields that can: `/name`, `/label`, `/typeId`, `/kind`,
  `/acType`, `/foregroundColor`, `/backgroundColor`, `/aliases`.
- A create that names no `acType` reads back private (1) when made through the client.
- One difference from the fake: a new link reads `direction: -1` on both versions, where
  the fake used 0 (the fake now matches).

## Reliable-change tactic (for agents mutating the graph)

Prefer **create-new + link-in-place + retire-old**, expressing the desired parent/type as
**creation-time links** (they cannot be PATCHed in afterward). Verify each step by ID with
`get_thought` or via the `get_modifications` change-log, not the graph. For desktop-origin
thoughts, retirement via delete may itself be refused — treat those as effectively immutable
and build alongside them.

**Do not create throwaway test nodes in a *synced* brain.** The graph projection (§1) can be
re-materialized by a desktop sync: on 2026-07-18 a thought deleted via the API (`GET` → 404)
came back as a *new persistent node* grafted onto an unrelated real thought after a routine
desktop sync. Only a desktop-side delete removed it. Use a scratch/unsynced brain for
lifecycle probing. Reported upstream on quickstart#2.

## Deferred: per-agent provenance

The change-log's `userId` is account-level, so it cannot attribute a change to a specific DPYC
agent (all share the operator's TheBrain key). If per-agent peer attribution becomes necessary,
have each write stamp the acting agent's npub into a label / note / link-name convention that
`get_modifications` consumers can read back. Not built yet — flagged so we don't assume the
vendor log provides it.

## Related closed issues

- #186 — reparent honest-abort (mitigated, PR #189)
- #187 — retype persistence (mitigated; write is real, graph lag is §1)
- #188 — name lookup false-negative (mitigated; §2)
