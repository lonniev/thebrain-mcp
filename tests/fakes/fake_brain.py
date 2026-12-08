"""An in-memory TheBrain cloud API, served to the real client through httpx.MockTransport.

It models what the client has to survive rather than an idealised REST API
(sources: https://api.bra.in/v1/docs.json, docs-v2.json and docs/upstream-limitations.md).
It answers both API versions: v1 at the unversioned paths, v2 under ``/v2/``.

* **Two read paths lag the command store.** ``GET .../graph`` reads a projection that
  trails writes by ``graph_lag`` seconds; ``/search`` and ``?nameExact`` read an index
  that trails by ``index_lag`` seconds (the vendor documents ~0.5 s and up to 15 s).
  Time is a manual clock — ``advance()`` — so lag tests never sleep.
* **Vendor quirks.** POST /thoughts HTML-escapes name/label (#207); a v1 PATCH silently
  ignores paths it can't patch and can silently refuse a retype (#187); desktop-synced
  links refuse DELETE with 400 (#186) and so does an already-gone link (the "ghost");
  POST /links upserts the pair; nameExact answers only the first match; a URL attached
  twice is attached twice (v1).
* **v2 differences.** A v2 PATCH refuses (400, nothing applied) a path it can't
  patch; omitted acType means public; names over 1024 characters are refused;
  times end in ``Z``; link thickness reads in pixels (null: default) where v1
  reads hundredths (-1: default); a note append starts a new paragraph; a URL
  already attached answers 409 ``UrlAlreadyAttached`` with its ``attachmentId``.
  Both versions move a link end or change its relation with a one-path PATCH, and
  a ``relation`` 2 link to a type sets the thought's type.
* **Holes in the index.** On a large brain the index permanently lacks some thoughts
  (and some notes) however long you wait; a real write to the thought's name, or a note
  re-save, gets it indexed. ``unindexed_names`` / ``unindexed_notes`` hold those ids.
  Note text is searchable in full-text mode (a type-3 attachment hit on the Notes.md
  attachment, as live), and a v2 note save turns CRLF into LF.
* **Faults.** ``inject()`` answers a matching request with a status (5xx, 429 with
  ``Retry-After``…) or raises an httpx transport exception, either before the write
  commits or after it (a timeout on a write that landed).
* **Session affinity.** Every response sets the ``ARRAffinity`` cookie Azure App Service
  sets on api.bra.in; ``requests`` records what each request carried.
"""

from __future__ import annotations

import html
import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs

import httpx

from thebrain_mcp.api.retry import RetryPolicy

BRAIN_ID = "50817ae2-2c99-3cb0-ebb8-b7006d2bdef6"
HOME_ID = "11111111-1111-4111-8111-111111111111"
ZERO_GUID = "00000000-0000-0000-0000-000000000000"

AFFINITY_COOKIE = "ARRAffinity=instance-a; Path=/; HttpOnly; Secure; Domain=api.bra.in"
# Inject a fault this many times to make it outlast the client\'s retries.
EVERY_ATTEMPT = RetryPolicy().max_attempts

# Modification log codes and entity types (api.bra.in docs).
CREATED, DELETED, CHANGED_NAME, SET_TYPE, MOVED_LINK = 101, 102, 103, 203, 402
THOUGHT, LINK = 2, 3

# PATCH paths a v1 thought patch applies; anything else is ignored, as v1 does.
_THOUGHT_PATHS = {"name", "label", "typeId", "foregroundColor", "backgroundColor", "acType", "kind"}
_LINK_PATHS = {"name", "color", "thickness", "direction", "relation", "typeId", "kind",
               "thoughtIdA", "thoughtIdB"}
# A link patch may change at most one of these (both versions document this).
_LINK_ENDS = {"thoughtIdA", "thoughtIdB", "relation"}
MAX_NAME_V2 = 1024


@dataclass
class _State:
    thoughts: dict[str, dict[str, Any]] = field(default_factory=dict)
    links: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class _Fault:
    method: str
    pattern: re.Pattern[str]
    status: int | None
    body: str
    headers: dict[str, str]
    raises: type[httpx.TransportError] | None
    commit: bool
    times: int


class FakeBrain:
    """A one-brain TheBrain API. Pass ``transport`` to ``TheBrainAPI``."""

    def __init__(self, *, graph_lag: float = 0.0, index_lag: float = 0.0) -> None:
        self.graph_lag = graph_lag
        self.index_lag = index_lag
        self.now = 0.0
        # Timestamps follow the wall clock so change-log confirmation (which marks
        # "since" from the real clock) lines up with entries written here.
        self._epoch = datetime.now(timezone.utc).replace(tzinfo=None)
        self._log: list[tuple[float, Callable[[_State], None]]] = []
        self._seeded = 0
        self.notes: dict[str, str] = {}
        self.unindexed_names: set[str] = set()
        self.unindexed_notes: set[str] = set()
        self.attachments: dict[str, dict[str, Any]] = {}
        self.modifications: list[dict[str, Any]] = []
        self.undeletable_links: set[str] = set()
        self.refuse_retype: set[str] = set()
        # Thoughts whose type a relation-2 "type link" accepts but does not set.
        self.refuse_type_link: set[str] = set()
        # TheBrain documents no body for an attach answer; clear this to answer without the id.
        self.attach_answers_with_id = True
        self.requests: list[httpx.Request] = []
        self.slept: list[float] = []
        self._faults: list[_Fault] = []
        self.transport = httpx.MockTransport(self._handle)
        # The API version of the request being answered ("v1" or "v2").
        self.version = "v1"
        self.seed_thought("Home", thought_id=HOME_ID)

    # ------------------------------------------------------------------ clock

    def advance(self, seconds: float) -> None:
        """Move the clock so lagging read paths catch up."""
        self.now += seconds

    async def sleep(self, seconds: float) -> None:
        """Stand-in for ``asyncio.sleep``: waiting moves the fake clock."""
        self.slept.append(seconds)
        self.advance(seconds)

    def settle(self) -> None:
        """Advance past every lag: all read paths agree with the command store."""
        self.advance(max(self.graph_lag, self.index_lag) + 1)

    def _stamp(self) -> str:
        return (self._epoch + timedelta(seconds=self.now)).isoformat()

    # ------------------------------------------------------------------ state

    def _commit(self, op: Callable[[_State], None]) -> None:
        self._log.append((self.now, op))

    def _seed(self, op: Callable[[_State], None]) -> None:
        # Seeds predate every write, so every read path sees them.
        self._log.insert(self._seeded, (float("-inf"), op))
        self._seeded += 1

    def _view(self, lag: float = 0.0) -> _State:
        state = _State()
        for at, op in self._log:
            if at <= self.now - lag:
                op(state)
        return state

    @property
    def thoughts(self) -> dict[str, dict[str, Any]]:
        """The authoritative thoughts (command store)."""
        return self._view().thoughts

    @property
    def links(self) -> dict[str, dict[str, Any]]:
        """The authoritative links (command store)."""
        return self._view().links

    def named(self, name: str) -> list[dict[str, Any]]:
        """Authoritative thoughts with exactly this name."""
        return [t for t in self.thoughts.values() if t["name"] == name]

    def _log_mod(self, source_id: str, source_type: int, mod_type: int, *,
                 old: str | None = None, new: str | None = None,
                 a: str = ZERO_GUID, b: str = ZERO_GUID) -> None:
        stamp = self._stamp()
        self.modifications.append({
            "sourceId": source_id, "sourceType": source_type, "modType": mod_type,
            "oldValue": old, "newValue": new, "userId": ZERO_GUID,
            "creationDateTime": stamp, "modificationDateTime": stamp,
            "extraAId": a, "extraBId": b,
        })

    # ------------------------------------------------------------------ seeding

    def seed_thought(self, name: str, *, thought_id: str | None = None, kind: int = 1,
                     type_id: str | None = None, parent_id: str | None = None,
                     label: str | None = None, created: str | None = None) -> str:
        """Add a thought (and optional parent link) visible to every read path.

        ``created`` overrides its creationDateTime (naive ISO, UTC)."""
        tid = thought_id or str(uuid.uuid4())
        record = self._thought_record(tid, name, kind=kind, type_id=type_id, label=label)
        if created is not None:
            record["creationDateTime"] = created
        self._seed(lambda s: s.thoughts.__setitem__(tid, dict(record)))
        if parent_id:
            self.seed_link(parent_id, tid, relation=1)
        return tid

    def seed_link(self, a: str, b: str, *, relation: int, link_id: str | None = None) -> str:
        lid = link_id or str(uuid.uuid4())
        record = self._link_record(lid, a, b, relation, None)
        self._seed(lambda s: s.links.__setitem__(lid, dict(record)))
        return lid

    def _thought_record(self, tid: str, name: str, *, kind: int = 1, type_id: str | None = None,
                        label: str | None = None, ac_type: int = 0) -> dict[str, Any]:
        stamp = self._stamp()
        return {
            "id": tid, "brainId": BRAIN_ID, "name": name, "label": label, "kind": kind,
            "typeId": type_id, "acType": ac_type, "foregroundColor": None,
            "backgroundColor": None, "creationDateTime": stamp, "modificationDateTime": stamp,
        }

    def _link_record(self, lid: str, a: str, b: str, relation: int,
                     name: str | None) -> dict[str, Any]:
        return {
            "id": lid, "brainId": BRAIN_ID, "thoughtIdA": a, "thoughtIdB": b,
            "relation": relation, "name": name, "color": None, "thickness": None,
            "direction": -1, "meaning": 1, "kind": 1, "typeId": None,
            "creationDateTime": self._stamp(), "modificationDateTime": self._stamp(),
        }

    # ------------------------------------------------------------------ faults

    def inject(self, method: str, path: str, *, status: int | None = None, body: str = "",
               headers: dict[str, str] | None = None,
               raises: type[httpx.TransportError] | None = None,
               commit: bool = False, times: int = 1) -> None:
        """Make the next ``times`` requests matching ``method`` + ``path`` (a regex on
        the URL path) fail. With ``commit=True`` the write is applied first — the
        request landed and only the answer was lost."""
        self._faults.append(_Fault(method.upper(), re.compile(path), status, body,
                                   headers or {}, raises, commit, times))

    @staticmethod
    def _split_version(path: str) -> tuple[str, str]:
        """(version, unversioned path). Fault and call patterns match the latter."""
        if path.startswith("/v2/"):
            return "v2", path[len("/v2"):]
        return "v1", path

    def _take_fault(self, request: httpx.Request) -> _Fault | None:
        path = self._split_version(request.url.path)[1]
        for fault in self._faults:
            if (fault.times > 0 and fault.method == request.method
                    and fault.pattern.search(path)):
                fault.times -= 1
                return fault
        return None

    def calls(self, method: str, path: str) -> list[httpx.Request]:
        """Recorded requests matching ``method`` and a path regex."""
        rx = re.compile(path)
        return [r for r in self.requests
                if r.method == method and rx.search(self._split_version(r.url.path)[1])]

    # ------------------------------------------------------------------ transport

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        fault = self._take_fault(request)
        if fault and not fault.commit:
            return self._fail(fault, request)
        response = self._route(request)
        if fault:
            return self._fail(fault, request)
        response.headers["set-cookie"] = AFFINITY_COOKIE
        return response

    def _fail(self, fault: _Fault, request: httpx.Request) -> httpx.Response:
        if fault.raises is not None:
            raise fault.raises("simulated transport fault", request=request)
        headers = {"set-cookie": AFFINITY_COOKIE, **fault.headers}
        return httpx.Response(fault.status or 500, text=fault.body, headers=headers)

    _ROUTES: list[tuple[str, str, str]] = [
        ("GET", r"^/brains/(?P<b>[^/]+)$", "_get_brain"),
        ("GET", r"^/brains/(?P<b>[^/]+)/modifications$", "_get_modifications"),
        ("GET", r"^/brains/(?P<b>[^/]+)/statistics$", "_get_statistics"),
        ("GET", r"^/thoughts/(?P<b>[^/]+)/types$", "_get_types"),
        ("GET", r"^/thoughts/(?P<b>[^/]+)/tags$", "_get_tags"),
        ("GET", r"^/thoughts/(?P<b>[^/]+)/(?P<t>[^/]+)/graph$", "_get_graph"),
        ("GET", r"^/thoughts/(?P<b>[^/]+)/(?P<t>[^/]+)/attachments$", "_list_attachments"),
        ("GET", r"^/thoughts/(?P<b>[^/]+)/(?P<t>[^/]+)$", "_get_thought"),
        ("GET", r"^/thoughts/(?P<b>[^/]+)$", "_get_by_name"),
        ("POST", r"^/thoughts/(?P<b>[^/]+)$", "_create_thought"),
        ("PATCH", r"^/thoughts/(?P<b>[^/]+)/(?P<t>[^/]+)$", "_patch_thought"),
        ("DELETE", r"^/thoughts/(?P<b>[^/]+)/(?P<t>[^/]+)$", "_delete_thought"),
        ("GET", r"^/search/(?P<b>[^/]+)$", "_search"),
        ("POST", r"^/links/(?P<b>[^/]+)$", "_create_link"),
        ("GET", r"^/links/(?P<b>[^/]+)/(?P<l>[^/]+)$", "_get_link"),
        ("GET", r"^/links/(?P<b>[^/]+)/(?P<x>[0-9a-f-]{36})/(?P<y>[0-9a-f-]{36})$", "_get_link_between"),
        ("PATCH", r"^/links/(?P<b>[^/]+)/(?P<l>[^/]+)$", "_patch_link"),
        ("DELETE", r"^/links/(?P<b>[^/]+)/(?P<l>[^/]+)$", "_delete_link"),
        ("GET", r"^/notes/(?P<b>[^/]+)/(?P<t>[^/]+)$", "_get_note"),
        ("POST", r"^/notes/(?P<b>[^/]+)/(?P<t>[^/]+)/update$", "_update_note"),
        ("POST", r"^/notes/(?P<b>[^/]+)/(?P<t>[^/]+)/append$", "_append_note"),
        ("POST", r"^/attachments/(?P<b>[^/]+)/(?P<t>[^/]+)/url$", "_attach_url"),
        ("POST", r"^/attachments/(?P<b>[^/]+)/(?P<t>[^/]+)/file$", "_attach_file"),
        ("GET", r"^/attachments/(?P<b>[^/]+)/(?P<a>[^/]+)/metadata$", "_get_attachment"),
        ("DELETE", r"^/attachments/(?P<b>[^/]+)/(?P<a>[^/]+)$", "_delete_attachment"),
    ]

    def _route(self, request: httpx.Request) -> httpx.Response:
        self.version, path = self._split_version(request.url.path)
        for method, pattern, name in self._ROUTES:
            match = re.match(pattern, path)
            if method == request.method and match:
                handler: Callable[..., httpx.Response] = getattr(self, name)
                return handler(request, **match.groupdict())
        return httpx.Response(404, text="")

    # ------------------------------------------------------------------ helpers

    def _json(self, data: Any, status: int = 200) -> httpx.Response:
        return httpx.Response(status, json=self._as_version(data))

    def _as_version(self, data: Any) -> Any:
        """Render stored records the way the requested API version reads them."""
        if isinstance(data, list):
            return [self._as_version(x) for x in data]
        if not isinstance(data, dict):
            return data
        out = {k: self._as_version(v) for k, v in data.items()}
        if "thickness" in out:
            px = out["thickness"]
            if self.version == "v1":
                out["thickness"] = -1 if px is None else round(px * 100)
        if self.version == "v2":
            for k, v in out.items():
                if k.endswith("DateTime") and isinstance(v, str):
                    out[k] = v + "Z"
        return out

    @staticmethod
    def _bad_request() -> httpx.Response:
        return httpx.Response(400, text="Bad Request")

    @staticmethod
    def _ok() -> httpx.Response:
        return httpx.Response(200)

    @staticmethod
    def _missing() -> httpx.Response:
        return httpx.Response(404, text="")

    @staticmethod
    def _query(request: httpx.Request) -> dict[str, str]:
        return {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}

    # ------------------------------------------------------------------ brains

    def _get_brain(self, request: httpx.Request, b: str) -> httpx.Response:
        return self._json({"id": BRAIN_ID, "name": "Fake Brain", "homeThoughtId": HOME_ID})

    def _get_statistics(self, request: httpx.Request, b: str) -> httpx.Response:
        return self._json({"brainId": BRAIN_ID, "brainName": "Fake Brain",
                           "thoughts": len(self.thoughts), "links": len(self.links)})

    def _get_modifications(self, request: httpx.Request, b: str) -> httpx.Response:
        q = self._query(request)
        rows = [m for m in self.modifications
                if (not q.get("startTime") or m["creationDateTime"] >= q["startTime"].rstrip("Z"))
                and (not q.get("endTime") or m["creationDateTime"] <= q["endTime"].rstrip("Z"))]
        rows.reverse()  # newest first
        return self._json(rows[: int(q.get("maxLogs", "100"))])

    # ------------------------------------------------------------------ thoughts

    def _get_types(self, request: httpx.Request, b: str) -> httpx.Response:
        return self._json([t for t in self.thoughts.values() if t["kind"] == 2])

    def _get_tags(self, request: httpx.Request, b: str) -> httpx.Response:
        return self._json([t for t in self.thoughts.values() if t["kind"] == 4])

    def _get_thought(self, request: httpx.Request, b: str, t: str) -> httpx.Response:
        thought = self.thoughts.get(t)
        return self._json(thought) if thought else self._missing()

    def _get_by_name(self, request: httpx.Request, b: str) -> httpx.Response:
        name = self._query(request).get("nameExact", "")
        for thought in self._view(self.index_lag).thoughts.values():
            if thought["name"] == name and thought["id"] not in self.unindexed_names:
                return self._json(thought)  # the API answers the FIRST match only
        return self._missing()

    def _create_thought(self, request: httpx.Request, b: str) -> httpx.Response:
        body = json.loads(request.content)
        source = body.get("sourceThoughtId")
        if source and source not in self.thoughts:
            return self._missing()
        if self.version == "v2" and len(body["name"]) > MAX_NAME_V2:
            return self._bad_request()
        tid = str(uuid.uuid4())
        label = body.get("label")
        # v1: an omitted acType is private; v2: omitted or null is public.
        ac_type = body.get("acType") or 0 if self.version == "v2" else body.get("acType", 1)
        record = self._thought_record(
            tid, html.escape(body["name"]), kind=body.get("kind", 1),
            type_id=body.get("typeId"), ac_type=ac_type,
            label=html.escape(label) if isinstance(label, str) else label,
        )
        self._commit(lambda s: s.thoughts.__setitem__(tid, dict(record)))
        self._log_mod(tid, THOUGHT, CREATED, new=record["name"])
        if source:
            self._add_link(source, tid, body.get("relation") or 1, None)
        return self._json({"id": tid})

    def _patch_thought(self, request: httpx.Request, b: str, t: str) -> httpx.Response:
        thought = self.thoughts.get(t)
        if thought is None:
            return self._missing()
        changes: dict[str, Any] = {}
        for op in json.loads(request.content):
            key = op["path"].lstrip("/")
            if key not in _THOUGHT_PATHS:
                if self.version == "v2":
                    return self._bad_request()  # v2 refuses the patch; nothing applied
                continue  # v1 ignores what it cannot patch
            if key == "typeId" and t in self.refuse_retype:
                continue  # accepted, silently not applied (#187)
            changes[key] = op.get("value")
        stamp = self._stamp()
        self._commit(lambda s: s.thoughts.get(t, {}).update(changes, modificationDateTime=stamp))
        if "name" in changes:
            self._log_mod(t, THOUGHT, CHANGED_NAME, old=thought["name"], new=changes["name"])
            if changes["name"] != thought["name"]:
                self.unindexed_names.discard(t)  # only a real change reaches the index
        if "typeId" in changes:
            self._log_mod(t, THOUGHT, SET_TYPE, new=changes["typeId"])
        return self._ok()

    def _delete_thought(self, request: httpx.Request, b: str, t: str) -> httpx.Response:
        thought = self.thoughts.get(t)
        if thought is None:
            return self._missing()

        def op(s: _State) -> None:
            s.thoughts.pop(t, None)
            for lid in [lid for lid, ln in s.links.items() if t in (ln["thoughtIdA"], ln["thoughtIdB"])]:
                del s.links[lid]

        self._commit(op)
        self._log_mod(t, THOUGHT, DELETED, old=thought["name"])
        return self._ok()

    def _get_graph(self, request: httpx.Request, b: str, t: str) -> httpx.Response:
        view = self._view(self.graph_lag)
        active = view.thoughts.get(t)
        if active is None:
            return self._missing()
        parents, children, jumps = [], [], []
        touching = [ln for ln in view.links.values() if t in (ln["thoughtIdA"], ln["thoughtIdB"])]
        for ln in touching:
            other = ln["thoughtIdB"] if ln["thoughtIdA"] == t else ln["thoughtIdA"]
            outward = ln["thoughtIdA"] == t
            if ln["relation"] == 3:
                bucket = jumps
            elif (ln["relation"] == 1) == outward:
                bucket = children
            else:
                bucket = parents
            if other in view.thoughts:
                bucket.append(view.thoughts[other])
        siblings: list[dict[str, Any]] = []
        if self._query(request).get("includeSiblings") == "true":
            listed = {t, *(x["id"] for x in parents + children + jumps)}
            for parent in parents:
                for ln in view.links.values():
                    if ln["thoughtIdA"] == parent["id"] and ln["relation"] == 1:
                        sib = view.thoughts.get(ln["thoughtIdB"])
                        if sib and sib["id"] not in listed:
                            listed.add(sib["id"])
                            siblings.append(sib)
        type_thought = view.thoughts.get(active["typeId"] or "")
        return self._json({
            "activeThought": active, "parents": parents, "children": children,
            "jumps": jumps, "siblings": siblings, "tags": [], "type": type_thought,
            "links": touching,
            "attachments": [a for a in self.attachments.values() if a["sourceId"] == t]
                           + self._notes_attachment(t),
        })

    def _notes_attachment(self, t: str) -> list[dict[str, Any]]:
        """A thought that has a note carries a Notes.md attachment, as live."""
        if not self.notes.get(t):
            return []
        return [{"id": _notes_id(t), "brainId": BRAIN_ID, "sourceId": t, "sourceType": THOUGHT,
                 "name": None, "type": 1, "location": "Notes.md", "isNotes": True,
                 "dataLength": len(self.notes[t]), "creationDateTime": self._stamp()}]

    def _search(self, request: httpx.Request, b: str) -> httpx.Response:
        q = self._query(request)
        needle = q["queryText"].casefold()
        names_only = q.get("onlySearchThoughtNames") == "true"
        hits = []
        for thought in self._view(self.index_lag).thoughts.values():
            haystack = [thought["name"]] if names_only else [thought["name"], thought["label"] or ""]
            if thought["id"] not in self.unindexed_names and any(
                    needle in text.casefold() for text in haystack):
                hits.append({"searchResultType": 1, "sourceThought": thought,
                             "name": thought["name"], "attachmentId": ZERO_GUID})
            if (not names_only and thought["id"] not in self.unindexed_notes
                    and needle in self.notes.get(thought["id"], "").casefold()):
                hits.append({"searchResultType": 3, "sourceThought": thought,
                             "name": thought["name"], "attachmentId": _notes_id(thought["id"])})
        return self._json(hits[: int(q.get("maxResults", "30"))])

    # ------------------------------------------------------------------ links

    def _add_link(self, a: str, b: str, relation: int, name: str | None) -> str:
        for lid, ln in self.links.items():
            if {ln["thoughtIdA"], ln["thoughtIdB"]} == {a, b}:
                # Two thoughts have at most one link: posting the pair again
                # answers that link's id, changed to the relation and name asked for.
                self._commit(lambda s, lid=lid: s.links[lid].update(
                    thoughtIdA=a, thoughtIdB=b, relation=relation, name=name))
                return lid
        lid = str(uuid.uuid4())
        record = self._link_record(lid, a, b, relation, name)
        self._commit(lambda s: s.links.__setitem__(lid, dict(record)))
        self._log_mod(lid, LINK, CREATED, a=a, b=b)
        return lid

    def _create_link(self, request: httpx.Request, b: str) -> httpx.Response:
        body = json.loads(request.content)
        a, other = body["thoughtIdA"], body["thoughtIdB"]
        if a not in self.thoughts or other not in self.thoughts:
            return self._missing()
        if body["relation"] == 2 and self.thoughts[other]["kind"] == 2:
            # A "type link": sets A's type, replacing the one it had. What id the
            # API answers for it is not documented; this answers a fresh one.
            if a in self.refuse_type_link:
                return self._json({"id": str(uuid.uuid4())})
            stamp = self._stamp()
            self._commit(lambda s: s.thoughts[a].update(typeId=other, modificationDateTime=stamp))
            self._log_mod(a, THOUGHT, SET_TYPE, new=other)
            return self._json({"id": str(uuid.uuid4())})
        return self._json({"id": self._add_link(a, other, body["relation"], body.get("name"))})

    def _get_link(self, request: httpx.Request, b: str, l: str) -> httpx.Response:  # noqa: E741
        link = self.links.get(l)
        return self._json(link) if link else self._missing()

    def _get_link_between(self, request: httpx.Request, b: str, x: str, y: str) -> httpx.Response:
        for link in self.links.values():
            if {link["thoughtIdA"], link["thoughtIdB"]} == {x, y}:
                return self._json(link)
        return self._missing()

    def _patch_link(self, request: httpx.Request, b: str, l: str) -> httpx.Response:  # noqa: E741
        if l not in self.links:
            return self._missing()
        ops = json.loads(request.content)
        paths = [op["path"].lstrip("/") for op in ops]
        if len(_LINK_ENDS.intersection(paths)) > 1:
            return self._bad_request()
        if self.version == "v2" and not _LINK_PATHS.issuperset(paths):
            return self._bad_request()
        changes = {op["path"].lstrip("/"): op.get("value") for op in ops
                   if op["path"].lstrip("/") in _LINK_PATHS}
        for end in ("thoughtIdA", "thoughtIdB"):
            if end in changes and changes[end] not in self.thoughts:
                return self._missing()
            if end in changes and l in self.undeletable_links:
                # Assumed: a desktop-synced link that refuses DELETE refuses a move too.
                return self._bad_request()
        self._commit(lambda s: s.links.get(l, {}).update(changes))
        if {"thoughtIdA", "thoughtIdB"} & changes.keys():
            moved = {**self.links[l]}
            self._log_mod(l, LINK, MOVED_LINK, a=moved["thoughtIdA"], b=moved["thoughtIdB"])
        return self._ok()

    def _delete_link(self, request: httpx.Request, b: str, l: str) -> httpx.Response:  # noqa: E741
        link = self.links.get(l)
        if link is None or l in self.undeletable_links:
            # A gone ("ghost") link and a desktop-synced link both answer 400.
            return httpx.Response(400, text="Bad Request")
        self._commit(lambda s: s.links.pop(l, None))
        self._log_mod(l, LINK, DELETED, a=link["thoughtIdA"], b=link["thoughtIdB"])
        return self._ok()

    # ------------------------------------------------------------------ notes

    def _get_note(self, request: httpx.Request, b: str, t: str) -> httpx.Response:
        if t not in self.thoughts:
            return self._missing()
        return self._json({"brainId": BRAIN_ID, "sourceId": t, "markdown": self.notes.get(t, "")})

    def _update_note(self, request: httpx.Request, b: str, t: str) -> httpx.Response:
        if t not in self.thoughts:
            return self._missing()
        markdown = json.loads(request.content)["markdown"]
        self.notes[t] = markdown.replace("\r\n", "\n") if self.version == "v2" else markdown
        self.unindexed_notes.discard(t)
        return self._ok()

    def _append_note(self, request: httpx.Request, b: str, t: str) -> httpx.Response:
        if t not in self.thoughts:
            return self._missing()
        before, text = self.notes.get(t, ""), json.loads(request.content)["markdown"]
        if self.version == "v2" and before and not text.startswith(("\n", "\r")):
            text = "\n\n" + text  # v2 starts the text on a paragraph of its own
        # v1 adds the text straight after the note's last character.
        self.notes[t] = before + text
        return self._ok()

    # ------------------------------------------------------------------ attachments

    def _new_attachment(self, t: str, name: str, location: str, kind: int) -> httpx.Response:
        if t not in self.thoughts:
            return self._missing()
        aid = str(uuid.uuid4())
        self.attachments[aid] = {
            "id": aid, "brainId": BRAIN_ID, "sourceId": t, "sourceType": THOUGHT,
            "name": name, "type": kind, "location": location,
            "creationDateTime": self._stamp(),
        }
        return self._json({"id": aid} if self.attach_answers_with_id else {})

    def _attach_url(self, request: httpx.Request, b: str, t: str) -> httpx.Response:
        q = self._query(request)
        if self.version == "v2":
            for a in self.attachments.values():
                if a["sourceId"] == t and a["type"] == 3 and _same_url(a["location"], q["url"]):
                    return self._json({"error": "UrlAlreadyAttached", "attachmentId": a["id"]},
                                      status=409)
        # v1 attaches a URL the thought already has again.
        return self._new_attachment(t, q.get("name", q["url"]), q["url"], kind=3)

    def _attach_file(self, request: httpx.Request, b: str, t: str) -> httpx.Response:
        name = re.search(rb'filename="([^"]+)"', request.content)
        return self._new_attachment(t, name.group(1).decode() if name else "file", "", kind=1)

    def _get_attachment(self, request: httpx.Request, b: str, a: str) -> httpx.Response:
        found = self.attachments.get(a)
        return self._json(found) if found else self._missing()

    def _delete_attachment(self, request: httpx.Request, b: str, a: str) -> httpx.Response:
        if self.attachments.pop(a, None) is None:
            return httpx.Response(400, text="Bad Request")
        return self._ok()

    def _list_attachments(self, request: httpx.Request, b: str, t: str) -> httpx.Response:
        return self._json([a for a in self.attachments.values() if a["sourceId"] == t])


def _notes_id(thought_id: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"notes/{thought_id}"))


def _same_url(x: str, y: str) -> bool:
    """URLs equal but for the host's letter case, as v2's duplicate check compares them."""
    px, py = httpx.URL(x), httpx.URL(y)
    return px.copy_with(host=px.host.lower()) == py.copy_with(host=py.host.lower())
