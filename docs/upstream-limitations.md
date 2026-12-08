# Upstream (TheBrain API) limitations & our mitigations

TheBrain's cloud REST API (`api.bra.in`) has two behaviours that shape how this server
must read and write. They are **vendor-side** — not bugs in this MCP — and are tracked on
TheBrain's own tracker. This note records what they are, how we verified them, and the
stance our tools take so we don't re-litigate them.

## 1. The graph endpoint is a cached projection, stale for recent writes

`GET /thoughts/{brainId}/{thoughtId}/graph` is fronted by an Azure App Service response
cache. It reflects **creates** but lags **updates and deletes by hours-to-days** — it will
return renamed/retyped thoughts with their old values, and even serve thoughts that have
already been deleted.

- Upstream: [TheBrainTech/thebrain-api-quickstart-python#2](https://github.com/TheBrainTech/thebrain-api-quickstart-python/issues/2)
- Verified live 2026-07-18: after `PATCH name`/`typeId` and `DELETE`, `GET /thoughts/{id}`
  (command store) returned the correct new state / 404, while the graph endpoint still
  returned the deleted thought under its pre-rename name — on a parent-graph URL not
  previously requested that session.

### Authoritative vs cached — the read-after-write rule

| Purpose | Use | Why |
|---|---|---|
| Verify a mutation you just made | `get_thought` (by ID), the write tool's own response, or `get_modifications` | Command store / change-log — fresh, authoritative |
| Confirm a delete or a type/link change | `get_modifications` (change-log) | The only place these land visibly; the graph hides them |
| Fast traversal / find older IDs / established structure | `get_thought_graph(_paginated)` | Convenient, but cached — **never** trust for recent writes |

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
  (logged with the old name vs. a bare 404) and **type/link** changes the cached graph hides.
- **Activity / peer-work discovery** — `get_modifications` (with `source_id` / `source_type` /
  `mod_types` filters) answers "what changed since T," so an agent can pick up peer work.

**Attribution caveat:** every entry carries one **account-level `userId`** (the TheBrain API-key
owner). It distinguishes human-desktop vs API activity, but **not one DPYC agent from another** —
all agents share the operator's key. Peer discovery is therefore by **time + content**, not by
author. True per-agent attribution would require *us* to stamp the acting agent's npub into a
label / note / link-name convention on every write (deferred — see below).

## 2. The search / name index is incomplete on large brains

`GET /search/{brainId}` and the `nameExact` parameter return empty/404 for the majority of
thoughts in a large brain, even though those thoughts are reachable by ID and by graph
traversal.

- Upstream: [TheBrainTech/thebrain-api-quickstart-python#1](https://github.com/TheBrainTech/thebrain-api-quickstart-python/issues/1)
- Affects `get_thought_by_name`, `search_thoughts`, wikilink name-resolution, and BQL
  name-based matching (all inherit the index).

**Rule:** a name hit is real, but a **miss is not proof of absence**. Never create a
duplicate node because a name lookup came back empty — verify by ID or by traversing from a
known neighbour first. (This false-negative is what caused a duplicate-stub creation in
issue #188.)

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

## 5. Re-measuring the lags (scratch brains only)

TheBrain's API docs (fetched 2026-12-08) now say the graph lags writes by about 0.5 s and the
search/name index by up to 15 s. That is much shorter than the hours-to-days graph lag
measured here on 2026-07-18 (§1). Until the lags are re-measured, the warnings above stand. The
tools are built to hold either way: writes are verified by id, find-or-create looks in the
change log, and the session overlay covers this server's own writes.

`scripts/probe_consistency.py` measures it. It creates, renames, links and deletes thoughts,
then polls from a second client (one with no session overlay) until each read path shows
each change:

- by id
- graph
- nameExact
- names-only search
- change log

It also records what deleting a missing thought answers, then deletes everything it made.
Because it writes, **it refuses to run unless the brain's name is exactly `--scratch-brain-name`
and the brain has no more than `--max-thoughts` thoughts.** Never point it at a brain the
desktop app syncs, since desktop sync has resurrected API deletes.

    THEBRAIN_API_KEY=... uv run python scripts/probe_consistency.py \
        --brain-id <uuid> --scratch-brain-name "<exact name>" --rounds 3 --markdown

Paste the table into this section, with the date, and rewrite §1/§2 and the tool
descriptions from it.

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

## Reliable-change tactic (for agents mutating the graph)

Prefer **create-new + link-in-place + retire-old**, expressing the desired parent/type as
**creation-time links** (they cannot be PATCHed in afterward). Verify each step by ID with
`get_thought` or via the `get_modifications` change-log, not the graph. For desktop-origin
thoughts, retirement via delete may itself be refused — treat those as effectively immutable
and build alongside them.

**Do not create throwaway test nodes in a *synced* brain.** The stale graph cache (§1) can be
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
