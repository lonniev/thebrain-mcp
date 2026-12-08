"""Put thoughts and notes that TheBrain's cloud search index has lost back into it.

On a large brain the cloud index has lasting holes: whole days of thoughts that
``nameExact``, name search and note search never find (docs/upstream-limitations.md,
"The index has holes"). A real write to a thought gets it indexed, and an identical
write is a no-op that does not. So this script walks the brain and, for each thought the
index can't find:

* **name**: renames it to a temporary name, then back to exactly the original, and reads
  it back by id to confirm;
* **note** (with ``--notes``): re-saves the note's markdown unchanged.

Ctrl-C stops cleanly: it puts back anything in flight and prints the summary.

It talks to the TheBrain API directly (not through the MCP server), is meant to run for
hours on your own machine, and is safe to interrupt (Ctrl-C puts back anything in
flight and still prints the summary). Usage::

    uv run python scripts/reindex_brain.py --dry-run --limit 20     # look first: no writes
    uv run python scripts/reindex_brain.py --notes                  # do it
    uv run python scripts/reindex_brain.py --notes --resume         # after an interruption

The key comes from ``THEBRAIN_API_KEY``, else from the macOS Keychain item named
``thebrain-api`` (see scripts/_thebrain_cli.py). It is never printed.

**How it finds thoughts.** A breadth-first walk from the brain's home thought over each
thought's parents, children, jumps, tags and type (siblings are reached through the
parents), so it covers what is reachable from home. A thought linked to nothing that is
reachable is not visited; the summary compares the count with the brain's own.

**Crash safety.** Before the first write to a thought, its original name (or the path of
a backup of its note) is appended to ``journal.jsonl`` and fsynced. At start-up, before
anything else, every entry not marked restored is put right. So killing the script,
or losing the network, between the rename and the revert leaves nothing renamed.

**How it decides a note is missing from the index.** It takes up to three distinctive
words from the note (see ``distinctive_words``) and searches the brain's full text for
each. If any search returns this thought's note, it is indexed. If none does, and at
least one of those searches came back with room to spare (fewer results than the cap),
the note is missing. If every search was full (a common word can push a thought out
of the capped results) it is "inconclusive" and left alone.

State lives in ``--state-dir/<brain-id>/``: ``journal.jsonl``, ``progress.jsonl`` (one
line per thought handled, which is what ``--resume`` continues from) and ``note-backups/``.
A dry run writes nothing, there or in the brain.
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import re
import sys
import time
from collections import Counter, deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, TypeVar

from _thebrain_cli import NO_KEY_MESSAGE, outwait_rate_limit, resolve_api_key

from thebrain_mcp.api.client import TheBrainAPI, TheBrainAPIError, TheBrainNotFoundError
from thebrain_mcp.api.models import Thought, ThoughtGraph
from thebrain_mcp.utils.constants import SearchResultType

T = TypeVar("T")
Sleep = Callable[[float], Awaitable[None]]

# The marker put in front of a name for the moment of the temporary rename. A trailing
# space would be stripped by TheBrain, so it goes in front; "Mr " was proven live.
TEMP_PREFIX = "Mr "
MAX_NAME_LENGTH = 1024  # v2 answers 400 for a longer name
SEARCH_CAP = 100  # results asked for; a search that returns this many may have been cut off
WORDS_PER_NOTE = 3
MIN_WORD_LENGTH = 7
INDEX_SETTLE_SECONDS = 15.0  # let the index catch up before checking what was just written
MAX_CONSECUTIVE_FAILURES = 5
PROGRESS_EVERY = 100

STOP_WORDS = frozenset(
    """because through between however another without something nothing everything
    anything whatever whether different important following including probably actually
    together sometimes against becomes before during example support problem perhaps
    thought thoughts""".split()
)


class RestoreFailedError(Exception):
    """A name or note could not be put back. The journal entry stays open; the run stops."""


class RunAbortedError(Exception):
    """The run stopped because TheBrain kept failing."""


# ----------------------------------------------------------------------- files


class JsonlLog:
    """An append-only JSON-lines file whose every line is flushed to disk before ``append`` returns."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._file: IO[str] | None = None

    def records(self) -> Iterator[dict[str, Any]]:
        """Every complete line. A line torn by a crash is skipped: it was never acted on."""
        if not self.path.exists():
            return
        for line in self.path.read_text().splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                yield record

    def append(self, record: dict[str, Any]) -> None:
        if self._file is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._file = self.path.open("a")
        self._file.write(json.dumps(record) + "\n")
        self._file.flush()
        os.fsync(self._file.fileno())

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Journal(JsonlLog):
    """What is in flight: a thought is renamed, or a note is being re-saved, until restored."""

    def begin(self, kind: str, thought_id: str, **fields: Any) -> int:
        seq = max((r.get("seq", 0) for r in self.records()), default=0) + 1
        self.append({"seq": seq, "state": "pending", "kind": kind, "thought_id": thought_id,
                     "at": _now(), **fields})
        return seq

    def finish(self, seq: int, outcome: str) -> None:
        self.append({"seq": seq, "state": "restored", "outcome": outcome, "at": _now()})

    def pending(self) -> list[dict[str, Any]]:
        open_entries: dict[int, dict[str, Any]] = {}
        for record in self.records():
            if record.get("state") == "pending":
                open_entries[record["seq"]] = record
            elif record.get("state") == "restored":
                open_entries.pop(record["seq"], None)
        return [open_entries[seq] for seq in sorted(open_entries)]


# ------------------------------------------------------------------- settings


@dataclass
class Settings:
    brain_id: str
    state_dir: Path
    dry_run: bool = False
    notes: bool = False
    resume: bool = False
    verify: bool = True
    limit: int | None = None
    rate: float = 1.0
    log: Callable[[str], None] = lambda line: print(line, file=sys.stderr, flush=True)

    @property
    def brain_dir(self) -> Path:
        return self.state_dir / self.brain_id


@dataclass
class Summary:
    counts: Counter[str] = field(default_factory=Counter)
    stopped: str = "complete"

    def add(self, key: str, n: int = 1) -> None:
        self.counts[key] += n

    @property
    def failed(self) -> bool:
        return bool(self.counts["failed"] or self.counts["restore_failed"]
                    or self.counts["verify_still_missing"] or self.stopped == "aborted")

    def lines(self) -> list[str]:
        out = [f"stopped: {self.stopped}"]
        out += [f"{key}: {self.counts[key]}" for key in sorted(self.counts)]
        return out


class Session:
    """The two clients, the brain, and the pacing. Every API call goes through ``call``.

    The reader never writes, so this server's recent-writes overlay (see api.recent) can't
    make a thought look indexed that isn't."""

    def __init__(self, reader: TheBrainAPI, writer: TheBrainAPI, settings: Settings,
                 sleep: Sleep = asyncio.sleep) -> None:
        self.reader, self.writer, self.settings, self.sleep = reader, writer, settings, sleep
        self.brain_id = settings.brain_id
        self.journal = Journal(settings.brain_dir / "journal.jsonl")
        self.summary = Summary()

    async def call(self, method: Callable[..., Awaitable[T]], *args: Any, **kwargs: Any) -> T:
        await self.sleep(self.settings.rate)
        return await outwait_rate_limit(lambda: method(*args, **kwargs), self.sleep)

    def tickles_left(self) -> int | None:
        """How many more tickles ``--limit`` allows; None without a limit."""
        if self.settings.limit is None:
            return None
        return max(self.settings.limit - self.summary.counts["tickles_used"], 0)

    @property
    def backups(self) -> Path:
        return self.settings.brain_dir / "note-backups"


# ------------------------------------------------------------------ the names


def temporary_name(name: str) -> str | None:
    """A different name to hold for a moment; None when the name can't safely be changed.

    An empty name can't be searched for, so it's left alone. A name too long for the
    prefix loses its last character instead (a real change, undone from the journal)."""
    if not name:
        return None
    if len(TEMP_PREFIX) + len(name) <= MAX_NAME_LENGTH:
        return TEMP_PREFIX + name
    return name[:-1]


async def name_is_indexed(s: Session, thought: Thought) -> bool:
    """Does nameExact (or, when a same-named thought shadows it, name search) find it?

    nameExact answers the first match only, so when it answers a different thought of the
    same name, ours may be indexed behind it; names-only search can tell."""
    hits = await s.call(s.reader.get_thoughts_by_name, s.brain_id, thought.name)
    if any(hit.id == thought.id for hit in hits):
        return True
    if not hits:
        return False
    found = await s.call(
        s.reader.search_thoughts, s.brain_id, thought.name, SEARCH_CAP, True
    )
    return any(r.source_thought and r.source_thought.id == thought.id for r in found)


async def restore_name(s: Session, entry: dict[str, Any]) -> str:
    """Put a journaled thought's name back, confirm it by id, and close the entry.

    Used both right after a rename and at start-up for an entry a crash left open.
    A thought renamed by someone else meanwhile (neither the original nor our temporary
    name) is left as it is."""
    thought_id, original = entry["thought_id"], entry["original"]
    try:
        try:
            current = await s.call(s.writer.get_thought, s.brain_id, thought_id)
        except TheBrainNotFoundError:
            s.journal.finish(entry["seq"], "gone")
            return "gone"
        if current.name == original:
            outcome = "unchanged"
        elif current.name != entry["temp"]:
            s.settings.log(f"{thought_id}: renamed by someone else since; left as is")
            outcome = "changed-elsewhere"
        else:
            await s.call(s.writer.update_thought, s.brain_id, thought_id, {"name": original})
            confirmed = await s.call(s.writer.get_thought, s.brain_id, thought_id)
            if confirmed.name != original:
                raise RestoreFailedError(f"{thought_id}: name did not come back")
            outcome = "restored"
    except TheBrainAPIError as e:
        raise RestoreFailedError(f"{thought_id}: {e}") from e
    s.journal.finish(entry["seq"], outcome)
    return outcome


async def tickle_name(s: Session, thought: Thought) -> bool:
    """Rename and revert. True when the name was changed and put back; False when it wasn't changed."""
    temp = temporary_name(thought.name)
    assert temp is not None  # callers skip names that can't be changed
    seq = s.journal.begin("name", thought.id, original=thought.name, temp=temp)
    failure: TheBrainAPIError | None = None
    try:
        await s.call(s.writer.update_thought, s.brain_id, thought.id, {"name": temp})
    except TheBrainAPIError as e:
        failure = e
    entry = {"seq": seq, "thought_id": thought.id, "original": thought.name, "temp": temp}
    outcome = await restore_name(s, entry)  # whatever happened, leave it as found
    if failure is not None:
        raise failure
    return outcome == "restored"


# ------------------------------------------------------------------ the notes


def _normalized(markdown: str) -> str:
    """Line endings and the ends of the text, which TheBrain's note save may change."""
    return markdown.replace("\r\n", "\n").replace("\r", "\n").strip()


def distinctive_words(markdown: str, name: str) -> list[str]:
    """Up to ``WORDS_PER_NOTE`` words of the note to search for.

    A word that is rare brain-wide is found in few notes, so the search is not capped
    before it reaches this one. We can't count brain-wide, so we pick what is likely to be
    rare: long words (at least ``MIN_WORD_LENGTH`` letters) that occur once in the note,
    are not common long words, and are not in the thought's name (a name hit would not
    show the note is indexed). Link targets, URLs and HTML are removed first. The longest
    come first; ties go alphabetically, so the choice is repeatable."""
    text = re.sub(r"https?://\S+|\]\([^)]*\)|<[^>]+>", " ", markdown)
    words = re.findall(r"[^\W\d_]+", text.casefold())
    seen = Counter(words)
    in_name = set(re.findall(r"[^\W\d_]+", name.casefold()))
    candidates = [w for w, n in seen.items()
                  if n == 1 and len(w) >= MIN_WORD_LENGTH
                  and w not in STOP_WORDS and w not in in_name]
    return sorted(candidates, key=lambda w: (-len(w), w))[:WORDS_PER_NOTE]


async def note_status(s: Session, thought_id: str, words: list[str]) -> str:
    """"indexed", "missing", or "inconclusive" (see the module docstring)."""
    room_to_spare = False
    for word in words:
        results = await s.call(s.reader.search_thoughts, s.brain_id, word, SEARCH_CAP, False)
        if any(
            r.source_thought and r.source_thought.id == thought_id
            and r.search_result_type in (SearchResultType.ATTACHMENT, SearchResultType.NOTE)
            for r in results
        ):
            return "indexed"
        room_to_spare = room_to_spare or len(results) < SEARCH_CAP
    return "missing" if room_to_spare else "inconclusive"


async def resave_note(s: Session, thought_id: str, markdown: str) -> None:
    """Save the note's markdown unchanged, then confirm what is stored reads the same.

    The original goes to a backup file first (fsynced); if the stored note comes back
    different it is written again from the backup, and if that fails too the run stops."""
    s.backups.mkdir(parents=True, exist_ok=True)
    backup = s.backups / f"{thought_id}.md"
    with backup.open("w") as f:
        f.write(markdown)
        f.flush()
        os.fsync(f.fileno())
    seq = s.journal.begin("note", thought_id, backup=str(backup))
    failure: TheBrainAPIError | None = None
    try:
        await s.call(s.writer.create_or_update_note, s.brain_id, thought_id, markdown)
    except TheBrainAPIError as e:
        failure = e
    await restore_note(s, {"seq": seq, "thought_id": thought_id, "backup": str(backup)},
                       ours=True)
    if failure is not None:
        raise failure


async def restore_note(s: Session, entry: dict[str, Any], *, ours: bool) -> str:
    """Make sure a journaled note reads as its backup, then close the entry.

    ``ours``: we have just written it, so a different note is our doing and is rewritten.
    At start-up (not ours) a note that differs from the backup is kept as someone's edit,
    unless it is empty, which is rewritten."""
    thought_id, backup = entry["thought_id"], Path(entry["backup"])
    original = backup.read_text()
    try:
        try:
            current = (await s.call(s.writer.get_note, s.brain_id, thought_id)).markdown or ""
        except TheBrainNotFoundError:
            s.journal.finish(entry["seq"], "gone")
            return "gone"
        if _normalized(current) == _normalized(original):
            outcome = "unchanged"
        elif current.strip() and not ours:
            s.settings.log(f"{thought_id}: note edited since; left as is (backup kept: {backup})")
            s.journal.finish(entry["seq"], "changed-elsewhere")
            return "changed-elsewhere"
        else:
            await s.call(s.writer.create_or_update_note, s.brain_id, thought_id, original)
            again = (await s.call(s.writer.get_note, s.brain_id, thought_id)).markdown or ""
            if _normalized(again) != _normalized(original):
                raise RestoreFailedError(f"{thought_id}: note differs from its backup {backup}")
            outcome = "restored"
    except TheBrainAPIError as e:
        raise RestoreFailedError(f"{thought_id}: {e}") from e
    backup.unlink(missing_ok=True)
    s.journal.finish(entry["seq"], outcome)
    return outcome


# ----------------------------------------------------------------- recovery


async def recover(s: Session) -> None:
    """Put right every journal entry a previous run left open, before anything else."""
    for entry in s.journal.pending():
        if s.settings.dry_run:
            s.settings.log(f"would restore {entry['kind']} of {entry['thought_id']} (left open)")
            s.summary.add("recovery_pending")
            continue
        if entry["kind"] == "name":
            await restore_name(s, entry)
        else:
            await restore_note(s, entry, ours=False)
        s.summary.add("recovered")


# -------------------------------------------------------------------- the walk


def neighbours(graph: ThoughtGraph) -> list[str]:
    related = [*(graph.parents or []), *(graph.children or []), *(graph.jumps or []),
               *(graph.tags or []), *([graph.type] if graph.type else [])]
    return list(dict.fromkeys(t.id for t in related))


def has_note(graph: ThoughtGraph) -> bool:
    return any(a.is_notes or a.location == "Notes.md" for a in graph.attachments or [])


@dataclass
class Walk:
    """Which thoughts are done and which are queued; rebuilt from progress.jsonl on resume."""

    queue: deque[str] = field(default_factory=deque)
    queued: set[str] = field(default_factory=set)
    done: set[str] = field(default_factory=set)

    def push(self, thought_id: str) -> None:
        if thought_id not in self.queued:
            self.queued.add(thought_id)
            self.queue.append(thought_id)

    @classmethod
    def resumed(cls, records: list[dict[str, Any]], home: str) -> Walk:
        walk = cls()
        walk.push(home)
        for record in records:
            walk.push(record["id"])
            for other in record["neighbors"]:
                walk.push(other)
            if not record.get("retry"):
                walk.done.add(record["id"])
        return walk


@dataclass
class Tickled:
    thought: Thought
    words: list[str]


async def handle(s: Session, thought_id: str, walk: Walk, tickled: list[Tickled]) -> dict[str, Any]:
    """Check one thought, tickle what the index lacks, and return its progress record.

    Raises when TheBrain fails; the record then isn't kept and the thought is retried."""
    graph = await s.call(s.reader.get_thought_graph, s.brain_id, thought_id)
    thought = graph.active_thought
    others = neighbours(graph)
    record: dict[str, Any] = {"id": thought_id, "neighbors": others}
    for other in others:
        walk.push(other)
    s.summary.add("crawled")

    record["name"] = await handle_name(s, thought, tickled)
    if s.settings.notes and has_note(graph):
        if s.tickles_left() == 0:
            record["retry"] = True  # the limit came first: a resumed run checks this note
        else:
            record["note"] = await handle_note(s, thought, tickled)
    return record


def spend(s: Session, key: str) -> None:
    s.summary.add(key)
    s.summary.add("tickles_used")


async def handle_name(s: Session, thought: Thought, tickled: list[Tickled]) -> str:
    if temporary_name(thought.name) is None:
        s.summary.add("name_skipped_empty")
        return "skipped-empty"
    if await name_is_indexed(s, thought):
        s.summary.add("name_indexed")
        return "indexed"
    s.summary.add("name_missing")
    if s.settings.dry_run:
        s.settings.log(f"would rename and revert {thought.id} {thought.name[:60]!r}")
        spend(s, "name_would_tickle")
        return "would-tickle"
    if await tickle_name(s, thought):
        spend(s, "name_tickled")
        tickled.append(Tickled(thought, []))
        return "tickled"
    s.summary.add("name_unchanged")
    return "unchanged"


async def handle_note(s: Session, thought: Thought, tickled: list[Tickled]) -> str:
    markdown = (await s.call(s.reader.get_note, s.brain_id, thought.id)).markdown or ""
    words = distinctive_words(markdown, thought.name)
    if not words:
        s.summary.add("note_no_distinctive_word")
        return "no-word"
    status = await note_status(s, thought.id, words)
    s.summary.add(f"note_{status}")
    if status != "missing":
        return status
    if s.settings.dry_run:
        s.settings.log(f"would re-save the note of {thought.id}")
        spend(s, "note_would_resave")
        return "would-resave"
    await resave_note(s, thought.id, markdown)
    spend(s, "note_resaved")
    tickled.append(Tickled(thought, words))
    return "resaved"


async def verify(s: Session, tickled: list[Tickled]) -> None:
    """Ask the index again about what this run wrote, once it has had time to catch up."""
    if not tickled:
        return
    await s.sleep(INDEX_SETTLE_SECONDS)
    for item in tickled:
        if item.words:
            ok = await note_status(s, item.thought.id, item.words) == "indexed"
            key = "verify_note"
        else:
            ok = await name_is_indexed(s, item.thought)
            key = "verify_name"
        s.summary.add(f"{key}_findable" if ok else "verify_still_missing")


async def walk_brain(s: Session) -> None:
    settings = s.settings
    brain = await s.call(s.reader.get_brain, s.brain_id)
    progress = JsonlLog(settings.brain_dir / "progress.jsonl")
    if not settings.dry_run and not settings.resume and progress.path.exists():
        progress.path.rename(progress.path.with_name(f"progress-{_now().replace(':', '')}.jsonl"))
    records = list(progress.records()) if settings.resume else []
    walk = Walk.resumed(records, brain.home_thought_id)
    s.summary.add("already_done", len(walk.done))
    tickled: list[Tickled] = []

    failures_in_a_row = 0
    try:
        while walk.queue:
            if s.tickles_left() == 0:
                s.summary.stopped = "limit"
                break
            thought_id = walk.queue.popleft()
            if thought_id in walk.done:
                continue
            try:
                record = await handle(s, thought_id, walk, tickled)
            except RestoreFailedError:
                raise
            except TheBrainAPIError as e:
                s.summary.add("failed")
                settings.log(f"{thought_id}: {e}")
                failures_in_a_row += 1
                if failures_in_a_row >= MAX_CONSECUTIVE_FAILURES:
                    raise RunAbortedError(f"{failures_in_a_row} failures in a row") from e
                continue
            failures_in_a_row = 0
            walk.done.add(thought_id)
            if not settings.dry_run:
                progress.append(record)
            if s.summary.counts["crawled"] % PROGRESS_EVERY == 0:
                settings.log(f"{s.summary.counts['crawled']} thoughts checked; "
                             f"{len(walk.queue)} queued; {dict(s.summary.counts)}")
        else:
            if s.summary.counts["failed"]:
                s.summary.stopped = "incomplete"  # --resume tries the thoughts that failed again
            await report_unreached(s)
        if settings.verify and not settings.dry_run:
            await verify(s, tickled)
    finally:
        progress.close()


async def report_unreached(s: Session) -> None:
    """A walk that ran to the end checked what is reachable from home; say what that missed."""
    stats = await s.call(s.reader.get_brain_stats, s.brain_id)
    seen = s.summary.counts["crawled"] + s.summary.counts["already_done"]
    if stats.thoughts is not None and seen < stats.thoughts:
        s.summary.add("not_reachable_from_home", stats.thoughts - seen)


async def reindex(reader: TheBrainAPI, writer: TheBrainAPI, settings: Settings,
                  sleep: Sleep = asyncio.sleep) -> Summary:
    s = Session(reader, writer, settings, sleep)
    try:
        await recover(s)
        await walk_brain(s)
    except RestoreFailedError as e:
        s.summary.add("restore_failed")
        s.summary.stopped = "aborted"
        settings.log(f"STOPPED, journal entry left open: {e}")
    except RunAbortedError as e:
        s.summary.stopped = "aborted"
        settings.log(f"STOPPED: {e}")
    except asyncio.CancelledError:
        # Ctrl-C: put right whatever was in flight now (a second Ctrl-C leaves it to the
        # next start-up), and still print the summary.
        s.summary.stopped = "interrupted"
        try:
            await recover(s)
        except RestoreFailedError as e:
            s.summary.add("restore_failed")
            settings.log(f"STOPPED, journal entry left open: {e}")
    finally:
        s.journal.close()
    return s.summary


# ------------------------------------------------------------------------ CLI


@contextmanager
def exclusive(directory: Path) -> Iterator[None]:
    """One run per state directory: two would each rename the same thoughts."""
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(f"another run is using {directory}") from None
        yield


async def only_brain(api: TheBrainAPI) -> str:
    """The brain to use when none is named: the one the key can see, if it sees just one."""
    brains = await api.list_brains()
    if len(brains) != 1:
        listing = "; ".join(f"{b.id} ({b.name})" for b in brains)
        raise SystemExit(f"pass --brain-id (or set THEBRAIN_BRAIN_ID); the key sees: {listing}")
    return brains[0].id


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--brain-id", default=os.environ.get("THEBRAIN_BRAIN_ID"),
                        help="default: THEBRAIN_BRAIN_ID, else the only brain the key can see")
    parser.add_argument("--dry-run", action="store_true",
                        help="list what would be changed; write nothing, here or in the brain")
    parser.add_argument("--notes", action="store_true",
                        help="also re-save notes the full-text index can't find")
    parser.add_argument("--limit", type=int, help="stop after this many tickles (renames + re-saves)")
    parser.add_argument("--rate", type=float, default=1.0,
                        help="seconds to wait before each API call (default 1)")
    parser.add_argument("--state-dir", type=Path, default=Path.home() / ".thebrain-reindex")
    parser.add_argument("--resume", action="store_true",
                        help="continue the walk saved in the state directory")
    parser.add_argument("--no-verify", dest="verify", action="store_false",
                        help="skip the closing check that what was written is now findable")
    parser.add_argument("--api-version", choices=("v1", "v2"), default="v2")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    api_key = resolve_api_key()
    if not api_key:
        print(NO_KEY_MESSAGE, file=sys.stderr)
        return 2

    async def run() -> Summary:
        async with (TheBrainAPI(api_key, api_version=args.api_version) as reader,
                    TheBrainAPI(api_key, api_version=args.api_version) as writer):
            brain_id = args.brain_id or await only_brain(reader)
            settings = Settings(
                brain_id=brain_id, state_dir=args.state_dir, dry_run=args.dry_run,
                notes=args.notes, resume=args.resume, verify=args.verify,
                limit=args.limit, rate=args.rate,
            )
            if args.dry_run:
                return await reindex(reader, writer, settings)
            with exclusive(settings.brain_dir):
                return await reindex(reader, writer, settings)

    started = time.monotonic()
    summary = asyncio.run(run())
    print("\n".join(summary.lines()))
    print(f"elapsed: {time.monotonic() - started:.0f}s")
    return 1 if summary.failed else 0


if __name__ == "__main__":
    sys.exit(main())
