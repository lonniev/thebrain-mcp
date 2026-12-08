# Changelog

All notable changes to this project will be documented in this file.
Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

Changes not yet released live in `changelog.d/`, one file per change — see the README there for why, and `scripts/changelog.py` for what folds them in at release time.

## [1.20.0] — 2026-12-08

### Added

- `scripts/probe_consistency.py` measures how long TheBrain's read paths (by
  id, graph, nameExact, search, change log) take to show creates, renames,
  links and deletes. It also records what deleting a missing thought answers,
  then cleans up. It only runs against a brain whose exact name is passed in
  and that holds few thoughts. `docs/upstream-limitations.md` §5 says how to
  run it. The test suite exercises it against the fake TheBrain.

- Each patron session remembers the thoughts it created, renamed or deleted
  in the last 60 s (up to 500, using tollbooth-dpyc's `SessionCache`) and
  merges them into name lookups and search while TheBrain's index catches up.
  A thought you just made is found by `get_thought_by_name`, `search_thoughts`,
  BQL and wikilinks at once (marked `source: "session_overlay"` in search and
  listed first). A thought you just deleted, or the old name of one you just
  renamed, is no longer returned. Every overlay hit is read back by id first.
- `search_thoughts` adds `indexLagSeconds: 15` when this session wrote in the
  last 15 s. When a names-only search finds nothing, it tries the exact-name
  lookup and returns that hit with `source: "name_exact"`.

- Every write tool's successful answer now carries `status` alongside the
  unchanged `success`: `confirmed` once a read by id shows the change, or
  `accepted_pending` when TheBrain accepted the write but no read by id showed
  it within about 3 s (reads at 0, 0.2, 0.6, 1.4 and 3 s). Thought, link, note
  and attachment creates, updates and deletes, reparents and morphs, and each
  `brain_query` SET entry are all checked.
- URL and file attach tools return the new attachment's `id` (D11). When
  TheBrain's answer has no id, it is found in the thought's attachment list.

### Changed

- The lag warnings now rest on measurements. On 2026-12-08 the consistency probe,
  run live on API v1 and v2, found the graph showing every write within 0.3-0.5 s
  and the name and search index showing creates and renames after a median of
  3-7 s (worst seen 8 s). The old "hours-to-days" graph warning is gone from the
  server instructions, tool descriptions and `docs/upstream-limitations.md`,
  which now holds the measured tables (§5). Large and desktop-synced brains were
  not measured, and the docs say so.
- The probe names everything it makes `zz-lag-probe-…`, polls every 0.5 s by
  default (0.25 s drew HTTP 429), waits out rate limits when it deletes what it
  made, asks again when a missing-thought delete is rate limited, and prints
  `CLEANUP FAILED` with the ids if a delete never succeeds.

- The server now speaks TheBrain API v2 (`/v2/` paths). Set
  `THEBRAIN_API_VERSION=v1` to go back. Times, the private default for new
  thoughts and repeated URL attachments keep their v1 behaviour (a repeated
  URL now answers the attachment it has, with `alreadyAttached: true`).
  Changed outputs: link thickness reads in pixels (`null` for the default),
  note appends start a new paragraph, and v2 refuses with 400 a PATCH naming a
  path it can't patch and a name over 1024 characters.
- Reparenting a thought with one parent moves its link with a single PATCH
  (`moved_link_id`), falling back to delete-and-create. A retype TheBrain
  refuses to PATCH is retried as a type link (`typeChangeVia: "type_link"`).
  See `docs/upstream-limitations.md` §6.

### Fixed

- A create whose answer was lost (a 5xx, or a timeout after sending) is looked
  for before anything is sent again: in the source thought's graph, the name
  index, then the change log. If it landed it is returned with
  `deduplicated: true`, and its #207 name repair is redone. If the change log
  shows it did not land, it is sent once more (D1).
- A create whose follow-up PATCH fails (the #207 name repair, thought colours,
  link styling) still fails, but the result now carries the new `id` and the
  `pending` fields, so callers update it instead of creating a twin (D1).
- `brain_query` MERGE, `event_for_person` (person, Year, Month and Day) and
  `scan_orphans` (the Orphanage) look for an existing thought under its parent
  or linked thought first, then in the name index, then among creates in the
  change log over the last 30 s. A thought made seconds earlier is no longer
  duplicated because the name index had not caught up (D4, #188).
- MERGE checks whether a link exists by reading it by pair
  (`GET /links/{brain}/{A}/{B}`) instead of through the lagging graph.
- An append whose answer was lost is checked against the note read just
  before it: if the text landed it is not sent again; if the note is
  unchanged it is sent once more (D12).

- `update_thought` reads every changed field back, not only a type change, and
  `brain_query` SET now catches a type change TheBrain silently refused (#187):
  the entry says `typeChangePersisted: false`, the query lists the error, and
  the returned thought keeps its old type (D5).
- Deleting a link TheBrain refused (HTTP 400) is no longer reported as done
  when the read that checks for a stale link fails; only a 404 on that read
  means the link is gone. A 400 is now recognised by its HTTP status, not by
  "400" appearing in an error message (D7).

## [1.19.0] — 2026-12-08

### Added

- An in-memory fake of TheBrain's cloud API (`tests/fakes/fake_brain.py`) that
  the real client talks to through an httpx `MockTransport`. It models the
  graph and search-index propagation lag on a manual clock, the vendor quirks
  this server already works around, and injected 5xx, 429 and timeout faults,
  including a timeout on a write that landed. `TheBrainAPI` gains an optional
  `transport` argument for this; production keeps httpx's default transport.
- Characterization tests pin today's behaviour of every write and search tool
  against the fake, quirks included, ahead of the consistency work. No tool
  behaviour changes.

- Calls to TheBrain's API are retried when sending them again is safe, so a
  single empty-body 5xx, 429 or dropped connection no longer fails the tool.
  Reads, JSON Patch updates, deletes and link creation (TheBrain upserts by
  thought pair) are retried on 500/502/503/504, 429 and transport faults, up
  to 3 sends with capped, fully-jittered backoff. A 429's `Retry-After` is
  honoured up to 10 s; a longer one fails at once.
- Thought creates, note updates and appends, and URL attachments are resent
  only when TheBrain cannot have acted on them (a 429, or a fault before the
  request left the server), so a write that may have landed is never
  duplicated. File uploads are never resent.
- A retried DELETE that answers 404 after an earlier send may have landed now
  succeeds, returning `already_absent: true`.

- `TheBrainAPIError` now has typed subclasses: `TheBrainHTTPError` (with
  `status`, `method` and `endpoint`), `TheBrainNotFoundError` (404),
  `TheBrainRateLimitedError` (429, with the parsed `Retry-After`),
  `TheBrainUpstreamError` (5xx), and `TheBrainTransportError`, whose
  `maybe_sent` says whether the request could have reached TheBrain. Every
  error keeps the message callers saw before.

### Changed

- Directory listings now name this service as part of Tollbooth DPYC™, link its page, and are claimed on Glama; a release whose listing drifts stops before the registry.

- A 1200×630 social-preview image, `assets/og-image.png`: a library desk with an
  index-card graph on a corkboard and the headline "A memory that outlives the
  session." The README's Trademarks section now says TheBrain and PersonalBrain
  are trademarks of TheBrain Technologies LP and that this is an independent
  connector that uses no TheBrain logo.

- The Trademarks section now thanks TheBrain Technologies LP and states that
  Personal Brain MCP is an independent integration built on TheBrain's API,
  not affiliated with or endorsed by them. TheBrain® is named as their
  registered trademark, with a link to https://www.thebrain.com; PersonalBrain
  is named as one of their trademarks. No TheBrain logo is used.

- The `TheBrainAPIError` family moved to `thebrain_mcp.api.errors` so the
  retry policy can use it; `thebrain_mcp.api.client` still exports every name.

- tollbooth-dpyc 0.131.1 → 0.133.0. The standard tools now register from
  `tollbooth.tools.<area>` modules instead of inline in `runtime.py`, so
  those tools log under `tollbooth.tools.<area>`. Tool names, schemas and
  descriptions are unchanged; `open_channel` results gain `courier_url`.

- tollbooth-dpyc 0.133.0 → 0.133.1. A second courier request (npub proof, peer grant,
  signature) while the first can still be answered now returns the open
  request's nonce instead of replacing it, and sends no second DM; a process
  that remembers an older channel checks the vault before refusing a nonce.

- tollbooth-dpyc 0.133.2 → 0.135.0. 0.134.0 adds a standard tool,
  `request_topup_url`, and a `GET /topup` route: an HTTPS link that answers 402
  with an L402 challenge over the standard `purchase_credits` invoice and
  credits the patron when it is paid. Its origin comes from the Oracle's
  registered `service_url` for this operator; without one the tool answers
  `topup_url_unavailable` before anything is invoiced. 0.135.0 makes the pricing
  constraints do what their schemas say: a global `periodic_refresh` limit now
  counts every patron's calls in its rolling `window_duration`;
  `surge_pricing` counts a rolling `window` (`15m`, `1h`, `24h`) instead of the
  current UTC hour; `happy_hour.max_discount` caps `percent_off` instead of
  taking a further flat amount off; and a coupon use is spent only when the
  coupon lowered the call's price. If a count a step needs can't be read, the
  call is refused without charging. No table change.

### Fixed

- TheBrain API clients no longer keep cookies. api.bra.in sets Azure's
  `ARRAffinity` cookie, and replaying it pinned every call in a patron's
  hour-long session to one App Service instance, so one bad instance kept
  failing that patron until the session expired.
- A patron session's HTTP client is now closed when the session is replaced,
  cleared or found expired, after a grace period for calls already using it.
  Before, expired sessions' connection pools stayed open for the life of
  the process.

## [1.18.4] — 2026-11-26

### Changed

- Runs on tollbooth-dpyc 0.131.1: patrons can sign in with a NIP-05 address (name@domain), and a mistyped one says which part to check.

## [1.18.3] — 2026-11-25

### Changed

- Refreshed dependencies (Renovate lock-file maintenance and package updates).

## [1.18.2] — 2026-11-22

### Changed

- Runs on tollbooth-dpyc 0.129.0, which lets an operator ask its own human by Nostr DM to fund an outside account that ran dry.

## [1.18.1] — 2026-11-19

### Changed

- The MCP Registry listing carries a title (Personal Brain) and a link to https://cafe.tollbooth-dpyc.com/products/personal-brain-mcp.

### Fixed

- Moving a thought (`update_thought` or `morph_thought` with a new parent) keeps its type. TheBrain records the type as a parent link, and a move used to delete it.
- `confirm=True` works again: its change-log check now sends the `maxLogs` TheBrain requires, and so does every other read of the change log.

## [1.18.0] — 2026-10-21

### Changed

- Connections authenticate as holders (tollbooth-dpyc 0.101.1 holder bearer): connecting from Claude.ai is an Authorization Code flow with no login page, each npub proven through a connection stays with it, and tool calls pass only `npub`.

- Every TheBrain tool carries a plain title and its behaviour (what it reads, writes or deletes in TheBrain's cloud); `npub` and `dpop_token` use the fleet's shared descriptions; the server reports its own version, website and icon.

- Pins tollbooth-dpyc 0.102.0: a request signed with an npub's own key (NIP-98) acts as that npub with no grant.

- Pins tollbooth-dpyc 0.102.1: a request signed with an npub's own key (NIP-98) acts as that npub with no grant.

- The README describes identity on the connection (OAuth holder or signed request) and the courier calls with `sender_npub` and the returned `nonce`; returning users need no call, and `register_operator` is gone.

- The README matches the code: identity is on the connection (no per-call `proof`; a proof lasts as long as the patron chose, up to 30 days), the unread tuning env vars are gone, the nonexistent `certify_credits`/`operator_status` stub row is dropped, Oracle tools carry their `oracle_` names, and the ecosystem list names the newer operators.

- Dependencies refreshed to current releases (mcp/fastmcp 1.27.1/3.4.7 → 2.3.0/4.1.0; frontend minor/patch). No service stays on old transitive versions.

- Tools take only `npub`; the connection proves it (a request signed with the npub's key, or an OAuth connection that holds it after the DM). The `dpop_token` argument is gone, and the Courier phrase is `nonce`. Pins tollbooth-dpyc 0.103.0.

### Removed

- No seed balance: the unread `seed_balance_sats` setting, its `SEED_BALANCE_SATS` example, and the "Starter Credits" promise in the server instructions and README are removed. New patrons start at zero and fund with `purchase_credits`.

### Fixed

- The server instructions name `request_credential_channel`'s real argument, `sender_npub`, and pass its `nonce` to `receive_credentials`.

## 1.17.8 — 2026-09-02

### Fixed — force Horizon off the still-stale 836baf49 wheel (#241)

Live `brain_service_status` still reports
`build_info.fastmcp_cloud_git_commit_sha = 836baf49…` and `version = 1.17.6`
after main moved through the #236 bump (`562f5ee` → 1.17.7) and the later
`84f11f36` merge. No code defect — deploy smoke passes and `__version__`
matches pyproject. The 1.17.7 metadata bump never made it onto Horizon, so
bump again to 1.17.8 and refresh `.deploy-trigger` so Horizon must rebuild
from HEAD.

## 1.17.7 — 2026-09-01

### Fixed — force Horizon off the stale 836baf49 wheel

Live `brain_service_status` still reported
`build_info.fastmcp_cloud_git_commit_sha = 836baf49…` after main moved through
`1be1ea3c` and the #234 touch-commit `adbf77b8`. No code defect — the artifact
imports, tools register, and `__version__` matches pyproject. Bump the package
version and `.deploy-trigger` so Horizon must rebuild from HEAD (the pure
trigger alone did not move the served sha).

## 1.17.6 — 2026-08-24

### Security — track tollbooth-dpyc 0.88.1 (cryptography floor raised to >=49.0.0)

Picks up the SDK's fix for GHSA-m2h6-j472-rp4c: the X.509 verifier accepted wildcard DNS SANs, escaping `permittedSubtrees`. The advisory is fixed in cryptography 49.0.0, and the SDK previously declared a floor of `>=46.0.5` — which admitted every affected release.

No install here was exposed: the resolved lock already carried a patched cryptography. What changes is what a fresh resolve is *allowed* to land on. See tollbooth-dpyc v0.88.1.

## 1.17.1 — 2026-08-17

### Changed — track tollbooth-dpyc 0.86.0 (GitHub-free bootstrap)

Picks up the GitHub-free operator bootstrap: relays and Authority resolution now come from the Oracle via MCP, so this operator no longer reads the dpyc-community registry on GitHub — closing the fleet-wide bootstrap SPOF.

## 1.17.0 — 2026-08-10

### Fixed — a reparent that half-succeeded reported success

`morph_thought` reparented in steps that could stop partway, and reported success from the
call rather than from the resulting state. A thought could end up attached to neither parent
while the caller was told it had moved. The reparent is atomic now, and a retype that does
not persist is detected and reported instead of being assumed.

### Fixed — an unreadable vault said "you never onboarded"

A cold or unreadable vault surfaced to the patron as though they had never delivered
credentials, which invites re-onboarding that cannot help and quietly discards a session that
was fine. The situation now says the vault could not be read, which is a different problem
with a different remedy.

### Added — the modifications change-log as a write confirmation

Writes can be confirmed against TheBrain's own modifications log rather than re-read through
a cached index. Cached and indexed endpoints are now labelled non-authoritative in the docs,
because a search miss is not proof of absence — verify a write by ID.

### Changed — track tollbooth-dpyc 0.85.0

Picks up `check_authority_balance`, dead for every operator, and the shared param-default
binding.

### Changed — CI runs the check the deploy runs

`ci.yml` inspects the deploy entrypoint, as Horizon does at build time — the gap that cost
optionality-mcp four days stale behind a green suite. `release.yml` notes extraction accepts
this CHANGELOG's heading style rather than publishing a 16-byte body.

## 1.16.3 — 2026-07-16

### Changed — track tollbooth-dpyc 0.63.3

- Bumped the pinned SDK to 0.63.3 (npub-proof challenge DM now stamps the request time). Also cuts a release for changes accumulated since the last tag.

## [1.17.5] — 2026-08-22

### Changed — track tollbooth-dpyc 0.88.0

A relay down for a moment no longer becomes a permanent verdict.
The bootstrap relay poll is retried on a bounded ladder, and a
transient failure is no longer cached for the life of the process.

## [1.17.4] — 2026-08-22

### Changed — track tollbooth-dpyc 0.87.3

Recovering an orphaned job now uses the detached executor it was
dispatched to. The recovery path never resolved the executor, so a
job orphaned by a container recycle was retried in-process on the
new front — bypassing the detached runner precisely when it was
the point.

## [1.17.3] — 2026-08-22

### Changed — track tollbooth-dpyc 0.87.2

An object argument a client serialised as a JSON string is now parsed
rather than refused as `dict_type`. Fixes `update_post` rejecting a
large patch and `update_design_text` rejecting a multi-key edits
object.

## [1.17.2] — 2026-08-22

### Changed — track tollbooth-dpyc 0.87.1

Picks up the relay-reliability work: `COURIER_RELAY_UNREACHABLE` so an
unreachable pinned rendezvous is no longer reported as the patron never
replying, relay-failure reporting to the Oracle, and a publish that counts
only when the relay acknowledges that exact event.

## [1.16.2] — 2026-07-10

### Removed
- Dropped 4 dead re-export shims (`ledger.py`, `ledger_cache.py`, `btcpay_client.py`, `tools/credits.py`) — each was a pure `from tollbooth.X import *` backward-compat shim with no real consumer.
- Removed 7 vendored test files (`test_credit_tools`, `test_invoice_persistence`, `test_ledger_durability`, `test_ledger_hardening`, `test_ledger_cache`, `test_ledger`, `test_btcpay_client`) that tested **SDK-owned** code, not thebrain's. They rotted on every SDK change. The SDK now owns that coverage (equivalents already present or relocated into `tollbooth-dpyc`), so testing responsibility lives where the code lives.

## [1.16.1] — 2026-07-09

### Changed
- Pin bumped `tollbooth-dpyc[nostr]==0.62.0` → `==0.62.1` (security-hardening batch — invoice-owner check on credit settlement, AES-256-GCM credential vault, encrypted self-provisioning ledger, no plaintext audit); `uv.lock` regenerated.

## [1.16.0] — 2026-06-29

### Changed — BREAKING: identity-proof param `proof` → `dpop_token`
- All paid tools that accepted an identity-proof argument now declare `dpop_token: str` instead of `proof: str`, in lockstep with **tollbooth-dpyc 0.57.0**, which unified the Secure Courier possession token under the single name `dpop_token` (retiring `proof_token`, `poison`, and the `proof` tool parameter). The SDK's `paid_tool` decorator now extracts `kwargs["dpop_token"]`; a tool still declaring `proof` would fail every paid call with `proof_required`. No backward-compat shims.
- Secure Courier onboarding instructions/docstrings updated: `receive_credentials(..., dpop_token=<session phrase>)` (was `poison=`).
- Pin bumped `tollbooth-dpyc[nostr]==0.53.1` → `==0.57.0`; `uv.lock` regenerated.

## [1.15.0] — 2026-06-22

### Fixed — Event/Person modeled as thought *types*, not creatable Kinds
- `event_for_person` now resolves **both** the Person and Event thought *types* from the brain's type system (`_find_person_type_id` generalized to `_find_type_id(name)`). In TheBrain, "Person"/"Event" are Kind=Type thoughts applied to Normal thoughts via `typeId` — they are **not** distinct creatable Kinds (the create-thought API accepts only Normal/Type), so a domain object is always a Normal thought wearing a type.
- Human-readable kind labels are now taken from TheBrain's authoritative `kindName` API field when present; the local `ThoughtKind` enum (whose 3/4/5 values are an unverified best-effort fallback) is used only when no API name is available. `Thought` gained a `kind_name` field (alias `kindName`); `get_kind_name(kind, kind_name=None)` prefers it; all `get_thought*/get_types/get_tags/graph` call sites pass it through.
- `create_thought` docstring corrected: `kind` is 1=Normal or 2=Type only; Tags/Events are modeled as Normal thoughts carrying the appropriate `type_id`, not via a kind value the API rejects.

### Fixed — version reporting
- `service_status` now reports the real package version: `__version__` derives from `pyproject [project].version` via installed metadata with a from-source `pyproject.toml` fallback (was `service_version=""`, so service_status reported an empty version). One source of truth — `/release` bumping pyproject is the only lever.

### Changed
- chore: track `tollbooth-dpyc[nostr]` through **0.52.1** — parallel Nostr profile relay I/O (0.52.1); vault_source/purchase_mode decoupling (0.52.0, non-breaking for this operator's defaults); and SDK releases since 0.44.15 (deferred-courtship adoption 0.45.0; refund-on-raise UX 0.45.3; NIP-33 bootstrap switchover 0.49.0; merge-on-receive credentials 0.50.0; kind-0 profile tools 0.51.0). No wire-API changes here.

### Documentation
- README: refreshed the DPYC ecosystem list to the full current roster (adds cypher-mcp, optionality-mcp, tollbooth-pricing-studio, taxsort-mcp, tollbooth-oauth2-collector, tollbooth-shortlinks).

## [1.14.0] — 2026-06-16

### Added
- Note-write tools (`create_or_update_note`, `append_to_note`) now auto-resolve wikilink-style thought references at write time. Write `[[Thought Name]]`, `[[Thought Name|Display]]`, or pin an exact target with `[[#<thoughtId>]]` (hyphenated GUID or compact id); the tool rewrites each to a correct bare two-segment `brain://` in-plex link. Agents no longer hand-author `brain://` URLs or paste raw GUIDs (which don't resolve in TheBrain and leave dead links). Name lookup uses the lag-free exact-name endpoint (`?nameExact`), not the full-text search index.
- Unresolved tokens (no match, ambiguous, or upstream lookup failure) are left literal and returned in a structured `unresolved` list so the agent can disambiguate via `[[#<thoughtId>]]`. A write is never failed because a token didn't resolve. Tokens inside code fences/inline code and already-resolved links are left untouched (idempotent).
- `TheBrainAPI.get_thoughts_by_name` — list-returning exact-name lookup (the existing `get_thought_by_name` collapses to the first match, which can't detect ambiguity).

### Documentation
- `create_or_update_note` and `append_to_note` tool descriptions now carry authoring guidance: prefer plain prose and reserve bold for rare critical flags; link to other thoughts with `[[wikilinks]]` rather than hand-written `brain://` URLs; use normal markdown links for external pages.

## [1.13.0] — 2026-06-16

### Added
- `update_thought` now accepts `new_parent_id`, so a single call can set any subset of {name, label, type, parent} on one thought. Reparenting reuses the morpher's link-surgery (replaces the existing parent link, does not add one), removing the two-call `morph_thought` + `update_thought` dance for routine restructures like Kanban column moves. Still one billable unit — single-thought scope. (Brain task 06e4610c, #163)

### Changed
- Internal: extracted the reparent link-surgery from `morph_thought` into a shared `reparent_thought` helper consumed by both tools (DRY); `morph_thought` behavior is unchanged.

### Documentation
- `morph_thought` and `update_thought` tool descriptions now state reparent semantics explicitly: reparenting *replaces* the existing parent child-link (old deleted, new created); it does not add an additional parent. (Brain task 27deaf6f, #163)

## [1.12.0] — 2026-06-13
- fix: surface upstream TheBrain search 500s as self-describing errors — an empty-body upstream 5xx now names TheBrain's hosted API (api.bra.in) as the source instead of a bare "HTTP 500:"; search/name-resolution is proxied to TheBrain, so there is no local index to rebuild. (#161)
- chore: track tollbooth-dpyc through 0.44.15 — SDK audit hardening (correctness fixes in 0.44.9/0.44.10; mypy + coverage gates). No wire-API changes.

## [1.11.0] — 2026-05-19

### Changed — sync with tollbooth-dpyc 0.25.0

Picks up the wheel's runtime-name + DRY pass:

- **Identity proofs sign the runtime tool name** (`<slug>_<capability>` —
  e.g. `<slug>_check_balance`). The bare capability seed never crosses the
  server boundary. (wheel 0.24.0)
- **Oracle delegations mount under `<slug>_oracle_*`** — every wire-exposed
  tool on this operator now shares the same slug prefix. (wheel 0.24.1)
- **`register_standard_tools` returns the `@tool` decorator** — the slug
  literal now appears exactly once in this server's bootstrap. (wheel 0.25.0)


## [1.10.0] — 2026-04-13

- security: add proof parameter to all tools with npub

## [1.9.24] — 2026-04-12

- chore: pin tollbooth-dpyc>=0.5.0 — Horizon OAuth removed from wheel

## [1.9.23] — 2026-04-11

- chore: pin tollbooth-dpyc>=0.4.9 — credential validator fix

## [1.9.22] — 2026-04-11

- chore: pin tollbooth-dpyc>=0.4.8 — ncred fix, courier diagnostics

## [1.9.21] — 2026-04-11

- chore: pin tollbooth-dpyc>=0.4.6

## [1.9.20] — 2026-04-11

- chore: pin tollbooth-dpyc>=0.4.0
- remove stale whoami tool — superseded by brain_session_status
- chore: pin tollbooth-dpyc>=0.3.3
- chore: pin tollbooth-dpyc>=0.3.2 — lazy MCP name resolution
- chore: pin tollbooth-dpyc>=0.3.1 — function name MCP stamping
- chore: pin tollbooth-dpyc>=0.3.0 — single tool identity model
- chore: pin tollbooth-dpyc>=0.2.16
- fix: remove Horizon OAuth and STDIO mode — npub-keyed sessions only
- chore: pin tollbooth-dpyc>=0.2.15 for closed-door billing gate
- chore: pin tollbooth-dpyc>=0.2.14
- chore: pin tollbooth-dpyc>=0.2.13
- fix: lint — import ordering
- feat: UUID-keyed internals — paid_tool and registry use UUID, not short names
- chore: pin tollbooth-dpyc>=0.2.11
- chore: pin tollbooth-dpyc>=0.2.10
- chore: pin tollbooth-dpyc>=0.2.9
- chore: pin tollbooth-dpyc>=0.2.8
- chore: pin tollbooth-dpyc>=0.2.7
- chore: pin tollbooth-dpyc>=0.2.6 for reset_pricing_model
- chore: pin tollbooth-dpyc>=0.2.5
- chore: pin tollbooth-dpyc>=0.2.4 for security fix + legacy UUID fallback
- chore: pin tollbooth-dpyc>=0.2.3 for pricing cache invalidation
- fix: lint — import ordering, unused import
- feat: UUID-based tool identity — TOOL_COSTS → TOOL_REGISTRY
- fix: mock flush_user returns True in invoice persistence tests
- chore: pin tollbooth-dpyc>=0.2.0 — clean Neon schema isolation
- chore: pin tollbooth-dpyc>=0.1.191 — don't break credential vault
- chore: pin tollbooth-dpyc>=0.1.190 — schema-qualify all vault queries
- chore: pin tollbooth-dpyc>=0.1.189 — parse schema from URL, not SHOW
- chore: pin tollbooth-dpyc>=0.1.186 — operator-schema-qualified vault tables
- chore: pin tollbooth-dpyc>=0.1.183
- chore: pin tollbooth-dpyc>=0.1.182
- chore: pin tollbooth-dpyc>=0.1.181
- chore: pin tollbooth-dpyc>=0.1.180 — Neon search_path fix
- chore: pin tollbooth-dpyc>=0.1.179 — Neon direct endpoint fix
- chore: pin tollbooth-dpyc>=0.1.178
- chore: pin tollbooth-dpyc>=0.1.177 for runtime identity diagnostics
- chore: pin tollbooth-dpyc>=0.1.176 for flush read-back verification
- chore: pin tollbooth-dpyc>=0.1.175 for vault endpoint diagnostic
- chore: pin tollbooth-dpyc>=0.1.174 for credit persistence reporting
- chore: pin tollbooth-dpyc>=0.1.173 for onboarding late-attach fix
- chore: pin tollbooth-dpyc>=0.1.171 — don't cache empty ledgers on cold start
- chore: pin tollbooth-dpyc>=0.1.170 for cold start fixes
- chore: pin tollbooth-dpyc>=0.1.169 for session_status lifecycle
- feat: use wheel's themed infographic, delete local copy, pin >=0.1.167
- fix: DRY cleanup — remove dead shim, fix operator_id → npub in actor
- fix: add onboarding status methods to actor, fix stale tests
- chore: pin tollbooth-dpyc>=0.1.165 for demurrage constraint rename
- chore: pin tollbooth-dpyc>=0.1.164 for tranche_expiration constraint
- chore: pin tollbooth-dpyc>=0.1.163 for authority_client npub fix
- chore: pin tollbooth-dpyc>=0.1.162 for patron onboarding status
- fix: pin tollbooth-dpyc>=0.1.161 (v0.1.160 never published)
- chore: pin tollbooth-dpyc>=0.1.160
- fix: lifecycle-aware session guidance for all patron-facing states

## [1.9.19] — 2026-03-29

- chore: pin tollbooth-dpyc>=0.1.159, bump to v1.9.18
- refactor: adopt @runtime.paid_tool(), SessionCache, annotate 32 npub params
- fix: forget_credentials clears in-memory sessions via on_forget callback
- fix: revoke_patron_session clears both in-memory and vault
- fix: add _ensure_session to set_active_brain and brain_query (F821)
- fix: hard patron credential gate — no operator API fallback
- chore: bump tollbooth-dpyc to >=0.1.154 (patron forget_credentials)
- fix: security — list_brains requires npub, filters internal brains
- refactor: strip fastmcp.json to nsec-only
- fix: natural language for patron onboarding prompts, not error messages
- fix: global active_brain_id only for STDIO — per-session in Horizon
- chore: bump tollbooth-dpyc to >=0.1.152
- chore: require Python >=3.12 (matches Horizon)
- chore: force Horizon cold start for v0.1.150
- chore: bump tollbooth-dpyc to >=0.1.150
- chore: bump tollbooth-dpyc to >=0.1.149
- chore: bump tollbooth-dpyc to >=0.1.148 (late vault attachment)
- chore: bump tollbooth-dpyc to >=0.1.147
- chore: bump tollbooth-dpyc to >=0.1.146 (no time-based DM filter)
- chore: bump tollbooth-dpyc to >=0.1.145 (courier diagnostics)
- refactor: DRY thebrain-mcp — use wheel core, add session persistence
- chore: bump tollbooth-dpyc to >=0.1.144
- chore: bump tollbooth-dpyc to >=0.1.143
- chore: bump tollbooth-dpyc to >=0.1.138
- chore: bump tollbooth-dpyc to >=0.1.137
- chore: bump tollbooth-dpyc to >=0.1.136
- chore: bump tollbooth-dpyc to >=0.1.135
- chore: bump tollbooth-dpyc to >=0.1.134
- chore: bump tollbooth-dpyc to >=0.1.132
- chore: bump tollbooth-dpyc to >=0.1.131
- chore: bump tollbooth-dpyc to >=0.1.129
- chore: bump tollbooth-dpyc to >=0.1.128
- fix: sort imports in test_credit_tools (I001)
- chore: bump tollbooth-dpyc to >=0.1.127
- refactor: dual credential templates, nsec-only Settings
- refactor: npub required in tool descriptions + dead code cleanup
- feat: credential field descriptions for user guidance
- fix: sort imports in test_credit_tools (I001)
- fix: import _get_multiplier and _get_tier_info from tollbooth wheel
- fix: ruff lint cleanup — unused imports + formatting
- ci: add ruff lint step to CI workflow
- chore: bump tollbooth-dpyc to >=0.1.109
- feat: restore operator-specific Secure Courier greeting
- chore: bump tollbooth-dpyc to >=0.1.108 (infographic restored)
- chore: bump tollbooth-dpyc to >=0.1.107
- fix: delete tests for DPYC boilerplate moved to wheel
- fix: tool catalog expected set matches actual 22 tools
- fix: tool catalog count is 22 (includes onboarding + notarization)
- fix: update tests and imports after OperatorRuntime refactor
- refactor: use OperatorRuntime + register_standard_tools
- refactor: npub is required on all credit tools — no session cache
- refactor: _ensure_dpyc_session accepts explicit npub override

## [1.9.18] — 2026-03-22

- fix: update catalog completeness test for 21 tools (notarization + remove get_tax_rate)

## [1.9.17] — 2026-03-22

- chore: bump version to 1.9.17 for release
- chore: bump tollbooth-dpyc to >=0.1.100 (notarization catalog + remove get_tax_rate)
- chore: bump tollbooth-dpyc to >=0.1.98 (cache migration for perpetual tranches)
- chore: sync uv.lock
- chore: bump tollbooth-dpyc to >=0.1.96 for pricing model bridge
- fix: update test mocks for certify → certify_credits rename
- chore: bump tollbooth-dpyc to >=0.1.95 for certify_credits rename
- refactor: rename certifier.certify() to certify_credits()
- chore: bump tollbooth-dpyc to >=0.1.94 for rollback tranche expiry
- chore: nudge deploy for tollbooth-dpyc v0.1.93 PyPI release
- fix: add missing ACCENT_GOLD color constant to infographic palette
- chore: bump tollbooth-dpyc to >=0.1.93
- chore: add fastmcp.json for Horizon deployment config
- chore: nudge deploy for tollbooth-dpyc v0.1.92 release
- Merge pull request #159 from lonniev/chore/bump-tollbooth-0.1.92
- chore: bump tollbooth-dpyc to >=0.1.92 for ACL support
- fix: extract operator_proof from model_json instead of separate tool arg (#158)
- feat: gate anchor_ledger and set_pricing_model as RESTRICTED, bump to 1.9.16

## [1.9.15] — 2026-03-14

- chore: bump tollbooth-dpyc to >=0.1.91
- feat: gate set_pricing_model to operator-only (Step 0C)
- fix: pricing store bypasses AuditedVault wrapper (#157)
- Merge pull request #156 from lonniev/feat/pricing-crud-tools
- feat: wire pricing CRUD tools for operator self-service
- chore: bump tollbooth-dpyc to >=0.1.83 (#155)

## [1.9.13] — 2026-03-09

- chore: bump tollbooth-dpyc to >=0.1.82, version 1.9.13 (#154)
- chore: bump tollbooth-dpyc to >=0.1.81, version 1.9.12 (#153)

## [1.9.11] — 2026-03-08

- chore: bump version to 1.9.11
- Merge pull request #152 from lonniev/refactor/lookup-cache-path
- refactor: remove redundant dpyc_registry_url config

## [1.9.10] — 2026-03-07

- chore: bump version to 1.9.10
- docs: patron npub hints + fix 15 test failures (#151)

## [1.9.9] — 2026-03-07

- Merge pull request #150 from lonniev/feat/invoice-dm-delivery
- feat: wire invoice DM delivery via Secure Courier
- chore: bump version to 1.9.8 (#149)

## [1.9.8] — 2026-03-07

- feat: add EXPIRES column to account statement infographic (#148)

## [1.9.7] — 2026-03-07

- fix: remove legacy royalty payout + fix tax incidence (#147)
- Merge pull request #146 from lonniev/feat/constraint-gate
- feat: wire ConstraintGate into debit flow (opt-in, off by default)
- chore: update README for current architecture (#145)
- Merge pull request #144 from lonniev/chore/ecosystem-links
- chore: pin tollbooth-dpyc>=0.1.74 for ECOSYSTEM_LINKS
- chore: add ecosystem_links to service_status response
- Merge pull request #143 from lonniev/chore/pin-073
- chore: trigger FastMCP Cloud redeploy for tollbooth-dpyc 0.1.73
- Merge pull request #142 from lonniev/feat/pin-trademark
- chore: pin tollbooth-dpyc>=0.1.72 + trademark notices
- chore: trigger FastMCP Cloud redeploy for tollbooth-dpyc 0.1.71
- chore: trigger FastMCP Cloud redeploy for tollbooth-dpyc 0.1.70
- chore: trigger FastMCP Cloud redeploy for tollbooth-dpyc 0.1.70
- feat: auto-restore DPYC identity from vault on cold start (#141)
- chore: trigger FastMCP Cloud redeploy for tollbooth-dpyc 0.1.69
- docs: update README for v1.9.6 features

## [1.9.6] — 2026-03-04

- Merge pull request #140 from lonniev/feat/credential-card-dm
- feat: consume OPERATOR_BASE_CATALOG from tollbooth-dpyc

## [1.9.5] — 2026-03-03

- chore: trigger FastMCP Cloud redeploy for v1.9.5
- Merge pull request #139 from lonniev/feat/oracle-delegation
- docs: bump version to 1.9.5, add Oracle tools to READMEs
- feat: wire 5 Oracle delegation tools via MCP-to-MCP routing
- chore: bump tollbooth-dpyc pin to >=0.1.67 (#138)
- chore: trigger FastMCP Cloud redeploy for tollbooth-dpyc 0.1.66

## [1.9.4] — 2026-03-03

- Merge pull request #137 from lonniev/feat/auto-certify-purchase
- feat: auto-certify purchase_credits via server-to-server OAuth

## [1.9.3] — 2026-03-03

- Merge pull request #136 from lonniev/feat/slug-prefixing
- feat: slug-prefix all MCP tools with "brain_" to avoid name collisions
- feat: BrainOperator protocol conformance (#135)
- Merge pull request #134 from lonniev/fix/ci-test-failures
- fix: align test imports with tollbooth-dpyc API changes
- Merge pull request #133 from lonniev/chore/bump-tollbooth-dpyc-0.1.62
- chore: bump tollbooth-dpyc to >=0.1.62
- Merge pull request #132 from lonniev/feat/dynamic-relay-negotiation
- feat: dynamic relay negotiation for Secure Courier
- Merge pull request #131 from lonniev/feat/qr-credential-card
- feat: wire QR credential card into receive_credentials tool
- Merge pull request #130 from lonniev/chore/bump-tollbooth-dpyc-0.1.59
- chore: bump tollbooth-dpyc to >=0.1.59
- Merge pull request #129 from lonniev/chore/bump-tollbooth-dpyc-0.1.58
- chore: bump tollbooth-dpyc to >=0.1.58
- Merge pull request #128 from lonniev/chore/bump-tollbooth-dpyc-0.1.57
- chore: bump tollbooth-dpyc to >=0.1.57
- chore: bump tollbooth-dpyc to >=0.1.56 (#127)
- chore: bump tollbooth-dpyc to >=0.1.55 (#126)
- chore: bump tollbooth-dpyc to >=0.1.54 (#125)

## [1.9.1] — 2026-03-01

- fix: unwrap AuditedVault via _inner, not _vault (v1.9.1) (#124)

## [1.9.0] — 2026-03-01

- feat: Secure Courier + NeonCredentialVault, drop PersonalBrainVault (v1.9.0) (#123)
- Merge pull request #122 from lonniev/chore/bump-tollbooth-dpyc-0.1.52
- chore: bump tollbooth-dpyc to >=0.1.52
- Merge pull request #121 from lonniev/fix/delete-link-verified

## [1.8.1] — 2026-03-01

- fix: delete_link_verified distinguishes ghost links from API refusals (v1.8.1)

## [1.8.0] — 2026-03-01

- chore: force redeploy after NSEC-only identity migration
- Merge pull request #120 from lonniev/feat/nsec-only-registry-resolution
- NSEC-only registry resolution: derive authority npub at runtime (v1.8.0)
- Merge pull request #119 from lonniev/feat/python-readme-update
- Rewrite python/README.md to reflect current 49-tool surface
- Bump tollbooth-dpyc minimum to >=0.1.44 (bare-key repair) (#118)
- Bump tollbooth-dpyc minimum to >=0.1.43 (lenient JSON parsing) (#117)
- Bump tollbooth-dpyc minimum to >=0.1.42 (smart-quote sanitization) (#116)
- Bump tollbooth-dpyc minimum to >=0.1.41 (anti-replay poison slug) (#115)
- Bump tollbooth-dpyc minimum to >=0.1.40 (dual-protocol DM + timestamp fix) (#114)
- Bump tollbooth-dpyc minimum to >=0.1.39 (base64 padding fix) (#113)
- Bump tollbooth-dpyc minimum to >=0.1.38 (NIP-17 gift-wrapped DMs) (#112)

## [1.7.0] — 2026-02-27

- Bump version to 1.7.0 (#111)
- Fix morpher and BQL DELETE failing on stale graph cache ghost links (#110)
- Bump tollbooth-dpyc minimum to >=0.1.37 (ConstraintGate middleware) (#109)
- Bump tollbooth-dpyc minimum to >=0.1.35 (SecureCourierService) (#108)
- Merge pull request #107 from lonniev/fix/dep-bump-0.1.34
- Bump tollbooth-dpyc minimum to >=0.1.34 (relay diagnostics + DM notifications)
- Merge pull request #106 from lonniev/fix/zero-cost-session
- Ensure auth/identity tools are zero-cost and add bootstrap deadlock tests
- Merge pull request #105 from lonniev/fix/dep-bump-0.1.33
- Bump tollbooth-dpyc minimum to >=0.1.33 (conversational DM + NIP-17)
- Merge pull request #104 from lonniev/fix/dep-bump-0.1.32
- Bump tollbooth-dpyc minimum to >=0.1.32 (welcome DM + profile)
- Bump tollbooth-dpyc minimum to >=0.1.31 (credential vaulting) (#103)
- Merge pull request #102 from lonniev/fix/dep-bump-0.1.29
- Bump tollbooth-dpyc minimum to >=0.1.29 (Secure Courier)
- Merge pull request #101 from lonniev/fix/dep-bump-0.1.28
- Bump tollbooth-dpyc minimum to >=0.1.28 (NIP-44 encrypted audit)
- Merge pull request #100 from lonniev/fix/dep-bump-0.1.27
- Bump tollbooth-dpyc minimum to >=0.1.27 (Nostr-only)

## [1.6.0] — 2026-02-25

- Merge pull request #99 from lonniev/feat/nostr-only
- Remove authority_public_key — Nostr-only certificate verification
- Merge pull request #98 from lonniev/feat/nostr-certificate
- Wire authority_npub into purchase_credits for Nostr certificate support
- Merge pull request #97 from lonniev/feat/whowhen
- Fix three pre-existing test failures in CI
- Add event_for_person tool to create Event+Person+Day in one action
- Merge pull request #96 from lonniev/feat/concurrent-orphanage
- Parallelize scan_orphans with asyncio.gather to avoid FastMCP Cloud timeout
- Merge pull request #95 from lonniev/feat/orphanage
- Add scan_orphans tool to find and rescue unreachable thoughts
- Merge pull request #94 from lonniev/feat/morpher
- Merge pull request #93 from lonniev/fix/uuid-validation
- Add morph_thought tool for atomic reparent/retype
- Add UUID validation to all API client methods (M-4 security fix)
- Merge pull request #92 from lonniev/fix/security-hardening
- Add path traversal protection, whoami cleanup, and crypto floor bump
- Add .mcp.json to .gitignore
- Merge pull request #91 from lonniev/refactor/certify-credits-rename
- Update references from certify_purchase to certify_credits
- Fix env var passthrough by removing :- default syntax in .fastmcp.yaml
- Trigger redeploy for OTS env var pickup
- Trigger redeploy for OTS Bitcoin anchoring tools

## [1.5.0] — 2026-02-23

- Merge pull request #90 from lonniev/feat/ots-bitcoin-anchoring
- Add OTS Bitcoin anchoring MCP tools (anchor_ledger, get_anchor_proof, list_anchors)
- Merge pull request #89 from lonniev/chore/bump-tollbooth-0.1.22
- Bump tollbooth-dpyc to >=0.1.22
- Trigger redeploy for NeonVault env vars
- Merge pull request #88 from lonniev/feat/neonvault-cutover
- Cut over commerce vault from TheBrainVault to NeonVault + AuditedVault
- Merge pull request #87 from lonniev/chore/bump-tollbooth-0.1.21
- Bump tollbooth-dpyc to >=0.1.21
- Merge pull request #86 from lonniev/chore/bump-tollbooth-0.1.20
- Bump tollbooth-dpyc to >=0.1.20
- Merge pull request #85 from lonniev/chore/bump-tollbooth-0.1.19
- Bump tollbooth-dpyc dependency to >=0.1.19
- Merge pull request #84 from lonniev/fix/pin-tollbooth-0.1.18
- Pin tollbooth-dpyc >= 0.1.18 for vault dedup fix

## [1.4.0] — 2026-02-22

- Merge pull request #83 from lonniev/feat/account-statement-infographic
- Add account_statement_infographic MCP tool (SVG)
- Merge pull request #82 from lonniev/feat/account-statement
- Add account_statement MCP tool for customer purchase/usage reports
- Merge pull request #81 from lonniev/feat/tranche-credit-expiration
- Adopt tranche-based credit expiration from tollbooth-dpyc 0.1.16
- Merge pull request #80 from lonniev/refactor/remove-refresh-config
- Remove refresh_config tool — Horizon redeploy makes it unnecessary
- Merge pull request #79 from lonniev/pin/tollbooth-dpyc-0.1.15
- Pin tollbooth-dpyc>=0.1.15 for soft-delete vault support
- Merge pull request #78 from lonniev/fix/full-uuid-tool-intent
- Add Full UUIDs Required section to server instructions
- Merge pull request #77 from lonniev/fix/pin-tollbooth-0.1.14
- Pin tollbooth-dpyc >= 0.1.14 for child-based vault discovery fix
- Merge pull request #76 from lonniev/fix/pin-tollbooth-0.1.13
- Pin tollbooth-dpyc>=0.1.13 for Azure affinity fix
- Merge pull request #75 from lonniev/refactor/link-based-vault
- Slim CredentialVault to delegate to TheBrainVault with separate vault homes
- Add seed balance recovery to activate_session (#74)
- Merge pull request #73 from lonniev/feat/use-shared-vault
- Use canonical TheBrainVault from tollbooth-dpyc
- Merge pull request #72 from lonniev/fix/restore-credits-cache-key
- Fix credit cache key mismatch in restore_credits and test_low_balance_warning
- Force redeploy to pick up cleaned BTCPay API key
- Force redeploy to fix BTCPay API key auth
- Force redeploy to pick up updated tier env vars
- Merge pull request #71 from lonniev/fix/pin-tollbooth-dpyc-0.1.10
- Pin tollbooth-dpyc >= 0.1.10 for payout processor detection
- Merge pull request #70 from lonniev/fix/pin-tollbooth-dpyc-0.1.9
- Pin tollbooth-dpyc >= 0.1.9 for DPYP protocol versioning
- Merge pull request #69 from lonniev/fix/expose-certificate-param
- Make certificate a required parameter in purchase_credits

## [1.3.0] — 2026-02-20

- Merge pull request #68 from lonniev/feat/upgrade-credentials
- Add upgrade_credentials tool for legacy vault migration
- Merge pull request #67 from lonniev/fix/fastmcp-3-compat
- Fix FastMCP 3.0 compatibility in tests
- Merge pull request #66 from lonniev/feat/npub-primary-identity
- Make npub the sole DPYC identity for all credit operations
- Merge pull request #65 from lonniev/feat/dpyc-identity-and-registry
- Wire DPYC identity into credit operations and session management
- Merge pull request #64 from lonniev/feat/nostr-keypair-docs
- Add DPYC identity (Nostr npub) section to README
- Merge pull request #63 from lonniev/feat/vault-flush-durability
- Vault caching, shutdown timeout, reconciliation hook
- Merge pull request #62 from lonniev/feat/enforce-certificate-trust-chain
- Enforce Authority certificate trust chain in purchase_credits
- Pin tollbooth-dpyc >= 0.1.5 (requires purchase_tax_credits_tool)
- Merge pull request #61 from lonniev/feat/split-purchase-tools
- Switch to purchase_tax_credits_tool (uncertified path)
- Merge pull request #60 from lonniev/feat/version-provenance
- Augment btcpay_status versions with thebrain-mcp package version
- Redeploy to pick up tollbooth-dpyc 0.1.3 with bare base64 keys
- Merge pull request #59 from lonniev/fix/remove-authority-url
- Remove authority_url scaffolding (dead code)
- Redeploy to pick up tollbooth-dpyc 0.1.2 with authority_config support
- Merge pull request #58 from lonniev/feat/wire-authority-config-status
- Wire authority_config into btcpay_status diagnostic output
- Redeploy to pick up tollbooth-dpyc 0.1.1 with mandatory Authority certificate verification
- Merge pull request #57 from lonniev/feat/hero-banner
- Add hero banner SVG showing Claude-to-PersonalBrain data flow
- Merge pull request #56 from lonniev/feat/readme-and-tool-metadata
- Add narrative README voice, env var table, and rich credit tool docstrings
- Merge pull request #55 from lonniev/feat/arch-diagram-link
- Point to canonical three-party protocol diagram in tollbooth-authority
- Merge pull request #54 from lonniev/fix/tollbooth-pypi-dep
- Switch tollbooth-dpyc dependency from git URL to PyPI
- Merge pull request #53 from lonniev/refactor/tollbooth-import
- Import Tollbooth from tollbooth-dpyc package (Task 42 Phase 2)
- Merge pull request #52 from lonniev/refactor/vault-backend-protocol
- Dependency-inject persistence layer via VaultBackend Protocol (Task 46)
- Trigger redeploy for new BTCPay API key with payout permissions
- Trigger redeploy to pick up corrected BTCPAY_API_KEY

## [1.2.0] — 2026-02-18

- Merge pull request #51 from lonniev/feat/hard-gate-royalty-permissions
- Enforce hard gate on royalty payout permissions (Task 44)
- Fix create_payout: BTC decimal amount, payoutMethodId field, BTC-LN default
- Fix BTCPay payout permission check: cancreatenonapprovedpullpayments
- Trigger redeploy for TOLLBOOTH_ROYALTY_* env vars
- Merge pull request #50 from lonniev/feat/3-party-royalty-payout
- Prove 3-party royalty payout via BTCPay Store Payouts API
- Merge pull request #49 from lonniev/feat/daily-ledger-snapshots
- Store daily ledger snapshots as separate child thoughts
- Merge pull request #48 from lonniev/feat/test-low-balance-warning
- Add .claude/ and scripts/ to .gitignore
- Revise README to enhance Tollbooth description
- Merge pull request #47 from lonniev/feat/test-low-balance-warning
- Add server onboarding instructions and update README getting started
- Merge pull request #46 from lonniev/feat/test-low-balance-warning
- Add test_low_balance_warning operator diagnostic tool
- Merge pull request #45 from lonniev/feat/low-balance-agent-hint
- Add low-balance warning guidance to server instructions
- Merge pull request #44 from lonniev/feat/low-balance-warning
- Add low-balance warning with top-up nudge and purchase cap
- Merge pull request #43 from lonniev/feat/seed-balance-config
- Add SEED_BALANCE_SATS to FastMCP Cloud config passthrough
- Merge pull request #42 from lonniev/feat/seed-balance
- Seed new users with starter api_sats balance on registration
- Merge pull request #41 from lonniev/fix/root-readme-rewrite
- Rewrite root README to lead with Tollbooth and TheBrain API
- Merge pull request #40 from lonniev/feat/root-readme
- Add root README.md as repository landing page
- Merge pull request #39 from lonniev/feat/tollbooth-branding
- Brand monetization layer as Tollbooth in GitHub docs
- Merge pull request #38 from lonniev/fix/opportunistic-flush
- Add opportunistic request-driven flush for serverless environments
- Merge pull request #37 from lonniev/feat/invoice-persistence
- Add invoice persistence to UserLedger for audit and credit restoration
- Merge pull request #36 from lonniev/feat/license-and-prior-art
- Add Apache 2.0 license, NOTICE, and prior art attribution
- Merge pull request #35 from lonniev/feat/ledger-hardening
- Add ledger hardening: graceful shutdown, health metrics, monitoring
- Merge pull request #34 from lonniev/refactor/api-sats-rename
- Rename internal credit fields from *_sats to *_api_sats
- Merge pull request #33 from lonniev/fix/ledger-durability
- Add restore_credits tool and credited_invoices idempotency tracking
- Fix ledger credits vanishing: flush to vault on credit-critical paths
- Merge pull request #32 from lonniev/feat/tool-gating-middleware
- Add tool gating middleware to debit credits before paid tool execution
- Trigger redeploy
- Merge pull request #31 from lonniev/feat/btcpay-status-tool
- Add btcpay_status diagnostic tool for config and connectivity checks
- Merge pull request #30 from lonniev/feat/ledger-snapshots
- Add timestamped ledger snapshots before config reset
- Merge pull request #29 from lonniev/feat/refresh-config-tool
- Add refresh_config tool for hot-reloading env vars without redeploy
- Trigger redeploy for updated Horizon env vars
- Add BTCPay env vars to .fastmcp.yaml for Horizon passthrough
- Merge pull request #28 from lonniev/feat/vip-tier-visibility
- Merge pull request #27 from lonniev/feat/bql-path-scoping-guidance
- Show tier name and credit multiplier in purchase_credits and check_balance
- Add path-scoping guidance to BQL tool metadata and reference docs
- Merge pull request #26 from lonniev/fix/diagram-trigger-wallet
- Add Balance Gate trigger and Lightning wallet UX to protocol diagram
- Merge pull request #25 from lonniev/fix/update-protocol-diagram
- Update BTCPay protocol flow diagram to match Phase 1 implementation
- Merge pull request #24 from lonniev/feat/credit-tools
- Task 21 D/E/F: purchase_credits, check_payment, check_balance tools
- Merge pull request #23 from lonniev/refactor/remove-upstream-js
- Remove upstream JS codebase, keep Python-only repo
- Merge pull request #22 from lonniev/feat/ledger-cache
- Task 21C: LedgerCache — in-memory LRU with write-behind flush
- Merge pull request #21 from lonniev/feat/btcpay-credit-foundation
- Task 21 A+B: BTCPay Greenfield client and UserLedger model
- Merge pull request #20 from lonniev/feat/docs-diagrams
- Add docs/diagrams directory with BTCPay protocol flow SVG
- Merge pull request #19 from lonniev/revert/task-19-x402-probe
- Revert "Task 19: x402 Payment Probe Tool"
- Merge pull request #18 from lonniev/feature/task-19-payment-probe
- Add x402 payment probe endpoint to test Horizon 402 pass-through
- Merge pull request #17 from lonniev/fix/keyword-in-strings
- Fix reserved keywords falsely rejected inside quoted strings

## [1.1.0] — 2026-02-14

- Release 1.1.0

## [1.0.0-prior-art] — 2026-02-16

- Merge pull request #35 from lonniev/feat/ledger-hardening
- Add ledger hardening: graceful shutdown, health metrics, monitoring
- Merge pull request #34 from lonniev/refactor/api-sats-rename
- Rename internal credit fields from *_sats to *_api_sats
- Merge pull request #33 from lonniev/fix/ledger-durability
- Add restore_credits tool and credited_invoices idempotency tracking
- Fix ledger credits vanishing: flush to vault on credit-critical paths
- Merge pull request #32 from lonniev/feat/tool-gating-middleware
- Add tool gating middleware to debit credits before paid tool execution
- Trigger redeploy
- Merge pull request #31 from lonniev/feat/btcpay-status-tool
- Add btcpay_status diagnostic tool for config and connectivity checks
- Merge pull request #30 from lonniev/feat/ledger-snapshots
- Add timestamped ledger snapshots before config reset
- Merge pull request #29 from lonniev/feat/refresh-config-tool
- Add refresh_config tool for hot-reloading env vars without redeploy
- Trigger redeploy for updated Horizon env vars
- Add BTCPay env vars to .fastmcp.yaml for Horizon passthrough
- Merge pull request #28 from lonniev/feat/vip-tier-visibility
- Merge pull request #27 from lonniev/feat/bql-path-scoping-guidance
- Show tier name and credit multiplier in purchase_credits and check_balance
- Add path-scoping guidance to BQL tool metadata and reference docs
- Merge pull request #26 from lonniev/fix/diagram-trigger-wallet
- Add Balance Gate trigger and Lightning wallet UX to protocol diagram
- Merge pull request #25 from lonniev/fix/update-protocol-diagram
- Update BTCPay protocol flow diagram to match Phase 1 implementation
- Merge pull request #24 from lonniev/feat/credit-tools
- Task 21 D/E/F: purchase_credits, check_payment, check_balance tools
- Merge pull request #23 from lonniev/refactor/remove-upstream-js
- Remove upstream JS codebase, keep Python-only repo
- Merge pull request #22 from lonniev/feat/ledger-cache
- Task 21C: LedgerCache — in-memory LRU with write-behind flush
- Merge pull request #21 from lonniev/feat/btcpay-credit-foundation
- Task 21 A+B: BTCPay Greenfield client and UserLedger model
- Merge pull request #20 from lonniev/feat/docs-diagrams
- Add docs/diagrams directory with BTCPay protocol flow SVG
- Merge pull request #19 from lonniev/revert/task-19-x402-probe
- Revert "Task 19: x402 Payment Probe Tool"
- Merge pull request #18 from lonniev/feature/task-19-payment-probe
- Add x402 payment probe endpoint to test Horizon 402 pass-through
- Merge pull request #17 from lonniev/fix/keyword-in-strings
- Fix reserved keywords falsely rejected inside quoted strings
- Merge pull request #16 from lonniev/chore/trigger-deploy
- Bump version to 1.1.0 to trigger deploy
- Merge pull request #15 from lonniev/task-16-wildcard-relations
- Add wildcard and union relation types to BrainQuery
- Merge pull request #14 from lonniev/feat/delete-operations
- Add DELETE and DETACH DELETE support to BrainQuery
- Merge pull request #13 from lonniev/feat/merge-upsert
- Add MERGE (upsert) support to BrainQuery
- Merge pull request #12 from lonniev/feat/set-properties
- Add SET clause for updating thought properties in BrainQuery
- Merge pull request #11 from lonniev/feat/is-null-operators
- Add IS NULL / IS NOT NULL property existence checks to BrainQuery
- Merge pull request #10 from lonniev/fix/bare-not-traversal
- Fix bare NOT on traversal targets with type labels
- Merge pull request #9 from lonniev/task-14-tool-intent-metadata
- Update tool descriptions with operational intent and selection guide
- Merge pull request #8 from lonniev/feat/compound-where-clauses
- Add NOT and XOR operators to compound WHERE clauses
- Add compound WHERE clauses (AND/OR) to BrainQuery
- Merge pull request #7 from lonniev/feat/variable-length-paths
- Add Python CI workflow for the MCP server
- Add variable-length paths and multi-hop chains to BrainQuery
- Merge pull request #6 from lonniev/feat/name-matching-modes
- Add BrainQuery name matching modes: STARTS WITH, ENDS WITH, =~
- Add brain_query tool with lazy import to prevent startup crash
- Merge pull request #4 from lonniev/feat/brainquery-planner
- Implement BrainQuery planner and executor
- Merge pull request #3 from lonniev/feat/brainquery-parser
- Implement BrainQuery parser with lark
- Merge pull request #2 from lonniev/feat/brainquery-grammar
- Add BrainQuery grammar specification
- Merge pull request #1 from lonniev/feat/paginated-graph-traversal
- Add get_thought_graph_paginated tool for cursor-based graph traversal
- Refactor credential vault into single-responsibility CredentialVault class
- Clean up diagnostics, document search index limitation
- Make Attachment.name optional to fix get_thought_graph
- Add debug_api_call tool to trace raw search/nameExact requests
- Handle 404 as not-found in get_thought_by_name
- Debug get_thought_by_name: handle list response, expose errors
- Add nameExact lookup, fix SearchResult model to match API spec
- Fix JSON Patch: send bare array, not wrapped object
- Add multi-tenant credential vault
- Decode JWT and capture FastMCP Cloud headers in whoami
- Make whoami diagnostic: probe all auth paths and transport info
- Fix whoami: call get_access_token() at runtime, not import time
- Add whoami diagnostic tool to inspect OAuth claims
- Move .fastmcp.yaml to python directory for auto-deployment
- Add FastMCP deployment config for auto-deployment
- Add requirements-deploy.txt for local installation
- Fix remote deployment: explicit dependencies in requirements.txt
- Ensure settings loaded when getting brain ID
- Fix: Defer settings loading to runtime for remote deployment
- Add requirements.txt for remote deployment
- Add Python FastMCP implementation
- Add test GitHub Action workflow
- Add MIT license and update README with realistic limitations
- Add comprehensive documentation and configuration files
- Fix JSON Patch format for update operations
- Fix critical bug: Authorization header was being overwritten by custom headers
- Fix MCP tool result format - use direct string in text field, not nested object
- Initial commit: TheBrain MCP Server v1.0.0
