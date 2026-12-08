"""The reindex script (scripts/reindex_brain.py), run against the fake TheBrain.

The fake can hold thoughts and notes out of its index (``unindexed_names`` /
``unindexed_notes``), as the live brain does; a real write brings one back. So the
script must find exactly those, rename-and-revert or re-save them, and leave
everything else as it was.
"""

import asyncio
import json
from pathlib import Path

import pytest
import reindex_brain
from _thebrain_cli import RATE_LIMIT_PAUSE_SECONDS
from reindex_brain import Settings

from tests.fakes.fake_brain import BRAIN_ID, EVERY_ATTEMPT, HOME_ID, FakeBrain
from thebrain_mcp.api.client import TheBrainAPI, TheBrainAPIError
from thebrain_mcp.api.retry import RetryPolicy


class SimulatedCrash(BaseException):
    """Not an Exception: nothing in the script may catch it, as with a kill."""


def _client(fake: FakeBrain) -> TheBrainAPI:
    return TheBrainAPI("k", transport=fake.transport, retry_policy=RetryPolicy(sleep=fake.sleep))


def settings(tmp_path: Path, **kwargs) -> Settings:
    kwargs.setdefault("rate", 0.0)
    kwargs.setdefault("log", lambda line: None)
    return Settings(brain_id=BRAIN_ID, state_dir=tmp_path / "state", **kwargs)


async def run(fake: FakeBrain, tmp_path: Path, *, break_writer=None, **kwargs):
    async with _client(fake) as reader, _client(fake) as writer:
        if break_writer:
            break_writer(writer)
        return await reindex_brain.reindex(reader, writer, settings(tmp_path, **kwargs),
                                           sleep=fake.sleep)


def writes(fake: FakeBrain):
    return [r for r in fake.requests if r.method != "GET"]


def patched_names(fake: FakeBrain) -> list[str]:
    return [json.loads(r.content)[0]["value"] for r in fake.calls("PATCH", "^/thoughts/")]


def state(tmp_path: Path) -> Path:
    return tmp_path / "state" / BRAIN_ID


def crash_on_call(writer: TheBrainAPI, method: str, nth: int) -> None:
    """Make the nth call to writer.<method> raise SimulatedCrash instead of reaching TheBrain."""
    real, calls = getattr(writer, method), []

    async def wrapper(*args, **kwargs):
        calls.append(args)
        if len(calls) == nth:
            raise SimulatedCrash
        return await real(*args, **kwargs)

    setattr(writer, method, wrapper)


@pytest.fixture
def fake() -> FakeBrain:
    """Home -> Projects -> (Alpha, Beta -> Gamma); Home -> Ideas; Delta is only a jump from Beta."""
    fake = FakeBrain()
    fake.ids = {}
    for name, parent in [("Projects", HOME_ID), ("Ideas", HOME_ID), ("Alpha", "Projects"),
                         ("Beta", "Projects"), ("Gamma", "Beta")]:
        parent_id = fake.ids.get(parent, parent)
        fake.ids[name] = fake.seed_thought(name, parent_id=parent_id)
    fake.ids["Delta"] = fake.seed_thought("Delta")
    fake.seed_link(fake.ids["Beta"], fake.ids["Delta"], relation=3)
    return fake


# ------------------------------------------------------------------- the walk


async def test_walks_every_thought_reachable_through_children_parents_and_jumps(fake, tmp_path):
    summary = await run(fake, tmp_path)

    assert summary.counts["crawled"] == 7  # Home, Projects, Ideas, Alpha, Beta, Gamma, Delta
    assert summary.stopped == "complete"
    assert "not_reachable_from_home" not in summary.counts
    graphs = {r.url.path.split("/")[-2] for r in fake.calls("GET", "/graph$")}
    assert graphs == {HOME_ID, *fake.ids.values()}
    assert len(fake.calls("GET", "/graph$")) == 7  # each thought once


async def test_reaches_a_thought_only_through_its_child(fake, tmp_path):
    """A thought linked only as somebody's parent is reached from the child."""
    ancestor = fake.seed_thought("Ancestor")
    fake.seed_link(ancestor, fake.ids["Alpha"], relation=1)  # Alpha is Ancestor's child too

    summary = await run(fake, tmp_path)

    assert summary.counts["crawled"] == 8


async def test_says_how_many_thoughts_home_cannot_reach(fake, tmp_path):
    fake.seed_thought("Orphan")

    summary = await run(fake, tmp_path)

    assert summary.counts["not_reachable_from_home"] == 1


async def test_checks_each_thought_with_the_exact_name_lookup(fake, tmp_path):
    await run(fake, tmp_path)

    asked = {r.url.params["nameExact"] for r in fake.calls("GET", "^/thoughts/[^/]+$")}
    assert asked == {"Home", "Projects", "Ideas", "Alpha", "Beta", "Gamma", "Delta"}


# ------------------------------------------------------------- names: tickling


async def test_skips_thoughts_the_index_already_finds(fake, tmp_path):
    summary = await run(fake, tmp_path)

    assert summary.counts["name_indexed"] == 7
    assert writes(fake) == []


async def test_renames_and_reverts_only_the_thoughts_the_index_lost(fake, tmp_path):
    fake.unindexed_names = {fake.ids["Alpha"], fake.ids["Gamma"]}

    summary = await run(fake, tmp_path)

    assert summary.counts["name_tickled"] == 2
    assert sorted(patched_names(fake)) == sorted(["Mr Alpha", "Alpha", "Mr Gamma", "Gamma"])
    assert fake.thoughts[fake.ids["Alpha"]]["name"] == "Alpha"
    assert fake.thoughts[fake.ids["Gamma"]]["name"] == "Gamma"
    assert fake.unindexed_names == set()
    assert not summary.failed


async def test_a_thoughts_rename_comes_before_its_revert_and_each_is_read_back(fake, tmp_path):
    fake.unindexed_names = {fake.ids["Alpha"]}

    await run(fake, tmp_path)

    sequence = [(r.method, json.loads(r.content)[0]["value"] if r.method == "PATCH" else "")
                for r in fake.requests
                if fake.ids["Alpha"] in r.url.path and not r.url.path.endswith("/graph")]
    assert sequence == [("PATCH", "Mr Alpha"), ("GET", ""), ("PATCH", "Alpha"), ("GET", "")]


async def test_afterwards_confirms_the_names_are_findable(fake, tmp_path):
    fake.unindexed_names = {fake.ids["Beta"]}

    summary = await run(fake, tmp_path)

    assert summary.counts["verify_name_findable"] == 1
    assert fake.slept.count(reindex_brain.INDEX_SETTLE_SECONDS) == 1


async def test_reports_a_name_that_is_still_missing_after_the_tickle(fake, tmp_path):
    class Stuck(set):
        def discard(self, item):
            """The write doesn't help."""

    fake.unindexed_names = Stuck({fake.ids["Beta"]})

    summary = await run(fake, tmp_path)

    assert summary.counts["verify_still_missing"] == 1
    assert summary.failed


async def test_no_verify_skips_the_closing_check(fake, tmp_path):
    fake.unindexed_names = {fake.ids["Beta"]}

    summary = await run(fake, tmp_path, verify=False)

    assert not [k for k in summary.counts if k.startswith("verify")]
    assert reindex_brain.INDEX_SETTLE_SECONDS not in fake.slept


async def test_a_same_named_thought_that_shadows_a_lost_one_does_not_hide_it(fake, tmp_path):
    """nameExact answers the first match, so a lost twin must be told apart by search."""
    twin = fake.seed_thought("Alpha", parent_id=fake.ids["Projects"])
    fake.unindexed_names = {twin}

    summary = await run(fake, tmp_path)

    assert summary.counts["name_tickled"] == 1
    assert fake.unindexed_names == set()


async def test_a_same_named_thought_that_is_indexed_behind_another_is_left_alone(fake, tmp_path):
    fake.seed_thought("Alpha", parent_id=fake.ids["Projects"])

    summary = await run(fake, tmp_path)

    assert summary.counts["name_indexed"] == 8
    assert writes(fake) == []


# ------------------------------------------------------------- names: odd names


def test_a_temporary_name_is_a_real_change_that_can_be_undone():
    assert reindex_brain.temporary_name("John Walsh") == "Mr John Walsh"
    assert reindex_brain.temporary_name("") is None
    longest = "x" * 1024
    assert reindex_brain.temporary_name(longest) == "x" * 1023
    assert reindex_brain.temporary_name("x" * 1021) == "Mr " + "x" * 1021  # just fits: 1024
    assert reindex_brain.temporary_name("x" * 1022) == "x" * 1021  # the prefix no longer fits


async def test_a_name_with_no_room_for_the_prefix_loses_a_character_and_gets_it_back(
        fake, tmp_path):
    long_name = "y" * 1024
    long_id = fake.seed_thought(long_name, parent_id=HOME_ID)
    fake.unindexed_names = {long_id}

    summary = await run(fake, tmp_path)

    assert summary.counts["name_tickled"] == 1
    assert patched_names(fake) == ["y" * 1023, long_name]
    assert fake.thoughts[long_id]["name"] == long_name


async def test_an_empty_name_is_skipped_and_counted(fake, tmp_path):
    fake.seed_thought("", parent_id=HOME_ID)

    summary = await run(fake, tmp_path)

    assert summary.counts["name_skipped_empty"] == 1
    assert writes(fake) == []


async def test_a_name_with_markup_and_unicode_comes_back_byte_for_byte(fake, tmp_path):
    odd = fake.seed_thought("R&D <b>plans</b> — café \"quoted\" 100%", parent_id=HOME_ID)
    fake.unindexed_names = {odd}

    await run(fake, tmp_path)

    assert fake.thoughts[odd]["name"] == "R&D <b>plans</b> — café \"quoted\" 100%"


# ------------------------------------------------------------ crash safety


async def test_the_original_name_is_journaled_before_the_first_write(fake, tmp_path):
    fake.unindexed_names = {fake.ids["Alpha"]}

    def check(writer):
        real = writer.update_thought

        async def wrapper(*args, **kwargs):
            entries = [json.loads(line) for line in
                       (state(tmp_path) / "journal.jsonl").read_text().splitlines()]
            assert entries[-1]["state"] == "pending"
            assert entries[-1]["original"] == "Alpha"
            assert entries[-1]["temp"] == "Mr Alpha"
            return await real(*args, **kwargs)

        writer.update_thought = wrapper

    await run(fake, tmp_path, break_writer=check)

    closed = [json.loads(line) for line in
              (state(tmp_path) / "journal.jsonl").read_text().splitlines()]
    assert [e["state"] for e in closed] == ["pending", "restored"]


async def test_a_crash_between_the_rename_and_the_revert_is_undone_before_anything_else(
        fake, tmp_path):
    alpha = fake.ids["Alpha"]
    fake.unindexed_names = {alpha}
    with pytest.raises(SimulatedCrash):
        await run(fake, tmp_path, break_writer=lambda w: crash_on_call(w, "update_thought", 2))
    assert fake.thoughts[alpha]["name"] == "Mr Alpha"  # the crash left it renamed
    before = len(fake.requests)

    summary = await run(fake, tmp_path)

    first_after = fake.requests[before:before + 3]
    assert [(r.method, r.url.path.rsplit("/", 1)[-1]) for r in first_after][:1] == [("GET", alpha)]
    assert [r.method for r in first_after] == ["GET", "PATCH", "GET"]
    assert json.loads(first_after[1].content)[0]["value"] == "Alpha"
    assert summary.counts["recovered"] == 1
    assert fake.thoughts[alpha]["name"] == "Alpha"
    journal = reindex_brain.Journal(state(tmp_path) / "journal.jsonl")
    assert journal.pending() == []


@pytest.mark.parametrize("what, expect", [
    ("original", "unchanged"), ("temp", "restored"), ("other", "changed-elsewhere"),
])
async def test_recovery_reads_the_thought_before_touching_it(fake, tmp_path, what, expect):
    alpha = fake.ids["Alpha"]
    journal = reindex_brain.Journal(state(tmp_path) / "journal.jsonl")
    journal.begin("name", alpha, original="Alpha", temp="Mr Alpha")
    journal.close()
    now = {"original": "Alpha", "temp": "Mr Alpha", "other": "Renamed by hand"}[what]
    if now != "Alpha":
        async with _client(fake) as api:
            await api.update_thought(BRAIN_ID, alpha, {"name": now})

    summary = await run(fake, tmp_path)

    assert summary.counts["recovered"] == 1
    assert reindex_brain.Journal(state(tmp_path) / "journal.jsonl").pending() == []
    expected = now if expect == "changed-elsewhere" else "Alpha"
    assert fake.thoughts[alpha]["name"] == expected


async def test_recovery_closes_an_entry_for_a_thought_that_is_gone(fake, tmp_path):
    journal = reindex_brain.Journal(state(tmp_path) / "journal.jsonl")
    journal.begin("name", "99999999-9999-4999-8999-999999999999", original="Lost", temp="Mr Lost")
    journal.close()

    await run(fake, tmp_path)

    assert reindex_brain.Journal(state(tmp_path) / "journal.jsonl").pending() == []


async def test_a_revert_that_cannot_be_made_stops_the_run_and_leaves_the_entry_open(
        fake, tmp_path):
    alpha = fake.ids["Alpha"]
    fake.unindexed_names = {alpha, fake.ids["Gamma"]}

    def revert_fails(writer):
        real, calls = writer.update_thought, []

        async def wrapper(*args, **kwargs):
            calls.append(args)
            if len(calls) >= 2:
                raise TheBrainAPIError("down")
            return await real(*args, **kwargs)

        writer.update_thought = wrapper

    summary = await run(fake, tmp_path, break_writer=revert_fails)

    assert summary.stopped == "aborted"
    assert summary.counts["restore_failed"] == 1
    assert summary.failed
    assert len(reindex_brain.Journal(state(tmp_path) / "journal.jsonl").pending()) == 1
    # It stopped: nothing else was touched.
    assert summary.counts["name_tickled"] == 0
    assert len(fake.calls("PATCH", "^/thoughts/")) == 1


async def test_ctrl_c_between_the_rename_and_the_revert_puts_the_name_back_and_still_summarises(
        fake, tmp_path):
    alpha = fake.ids["Alpha"]
    fake.unindexed_names = {alpha}

    def cancel_on_revert(writer):
        real, calls = writer.update_thought, []

        async def wrapper(*args, **kwargs):
            calls.append(args)
            if len(calls) == 2:
                raise asyncio.CancelledError
            return await real(*args, **kwargs)

        writer.update_thought = wrapper

    summary = await run(fake, tmp_path, break_writer=cancel_on_revert)

    assert summary.stopped == "interrupted"
    assert summary.counts["recovered"] == 1
    assert fake.thoughts[alpha]["name"] == "Alpha"
    assert reindex_brain.Journal(state(tmp_path) / "journal.jsonl").pending() == []


async def test_a_rename_that_fails_is_still_checked_and_left_as_found(fake, tmp_path):
    fake.unindexed_names = {fake.ids["Alpha"]}
    fake.inject("PATCH", "^/thoughts/", status=500, times=EVERY_ATTEMPT)

    summary = await run(fake, tmp_path)

    assert summary.counts["failed"] == 1
    assert fake.thoughts[fake.ids["Alpha"]]["name"] == "Alpha"
    assert reindex_brain.Journal(state(tmp_path) / "journal.jsonl").pending() == []


def test_a_line_torn_by_a_crash_is_ignored(tmp_path):
    path = tmp_path / "log.jsonl"
    path.write_text('{"a": 1}\n{"b": ')

    assert list(reindex_brain.JsonlLog(path).records()) == [{"a": 1}]


# --------------------------------------------------------- dry run and limit


async def test_a_dry_run_lists_what_it_would_do_and_writes_nothing(fake, tmp_path):
    fake.unindexed_names = {fake.ids["Alpha"], fake.ids["Gamma"]}
    seen: list[str] = []

    summary = await run(fake, tmp_path, dry_run=True, log=seen.append)

    assert summary.counts["name_would_tickle"] == 2
    assert "name_tickled" not in summary.counts
    assert writes(fake) == []
    assert not (tmp_path / "state").exists()
    assert sorted(line.split()[-1] for line in seen if line.startswith("would")) == [
        "'Alpha'", "'Gamma'"]
    assert fake.unindexed_names == {fake.ids["Alpha"], fake.ids["Gamma"]}


async def test_a_dry_run_reports_an_unfinished_journal_entry_and_does_not_fix_it(fake, tmp_path):
    journal = reindex_brain.Journal(state(tmp_path) / "journal.jsonl")
    journal.begin("name", fake.ids["Alpha"], original="Alpha", temp="Mr Alpha")
    journal.close()
    async with _client(fake) as api:
        await api.update_thought(BRAIN_ID, fake.ids["Alpha"], {"name": "Mr Alpha"})
    before = len(fake.calls("PATCH", "^/thoughts/"))

    summary = await run(fake, tmp_path, dry_run=True)

    assert summary.counts["recovery_pending"] == 1
    assert len(fake.calls("PATCH", "^/thoughts/")) == before


async def test_limit_caps_the_tickles_and_says_it_stopped_for_that(fake, tmp_path):
    fake.unindexed_names = {fake.ids[n] for n in ("Alpha", "Beta", "Gamma", "Delta")}

    summary = await run(fake, tmp_path, limit=2)

    assert summary.counts["name_tickled"] == 2
    assert summary.stopped == "limit"
    assert len(fake.unindexed_names) == 2


async def test_limit_counts_only_tickles_not_thoughts_checked(fake, tmp_path):
    fake.unindexed_names = {fake.ids["Delta"]}

    summary = await run(fake, tmp_path, limit=1)

    assert summary.counts["crawled"] == 7  # checked them all to find the one
    assert summary.counts["name_tickled"] == 1


async def test_a_dry_run_limit_counts_the_would_be_tickles(fake, tmp_path):
    fake.unindexed_names = {fake.ids[n] for n in ("Alpha", "Beta", "Gamma")}

    summary = await run(fake, tmp_path, dry_run=True, limit=2)

    assert summary.counts["name_would_tickle"] == 2
    assert summary.stopped == "limit"


# ------------------------------------------------------------------- resume


async def test_resume_continues_the_walk_without_revisiting_what_was_done(fake, tmp_path):
    fake.unindexed_names = {fake.ids[n] for n in ("Alpha", "Beta", "Gamma", "Delta")}
    first = await run(fake, tmp_path, limit=2)
    done = {json.loads(line)["id"]
            for line in (state(tmp_path) / "progress.jsonl").read_text().splitlines()}
    fake.requests.clear()

    second = await run(fake, tmp_path, resume=True)

    revisited = {r.url.path.split("/")[-2] for r in fake.calls("GET", "/graph$")} & done
    assert revisited == set()
    assert second.counts["already_done"] == len(done)
    assert second.counts["crawled"] + len(done) == 7
    assert first.counts["name_tickled"] + second.counts["name_tickled"] == 4
    assert fake.unindexed_names == set()
    assert second.stopped == "complete"


async def test_without_resume_a_finished_walk_is_set_aside_and_started_again(fake, tmp_path):
    await run(fake, tmp_path)
    fake.requests.clear()

    summary = await run(fake, tmp_path)

    assert summary.counts["crawled"] == 7
    old = list(state(tmp_path).glob("progress-*.jsonl"))
    assert len(old) == 1
    assert len(old[0].read_text().splitlines()) == 7


async def test_resume_retries_a_thought_whose_check_failed(fake, tmp_path):
    fake.inject("GET", f"/{fake.ids['Gamma']}/graph$", status=500, times=EVERY_ATTEMPT)
    first = await run(fake, tmp_path)
    assert first.counts["failed"] == 1
    assert first.stopped == "incomplete" and first.failed
    fake.requests.clear()

    second = await run(fake, tmp_path, resume=True)

    assert second.counts["crawled"] == 1
    assert second.counts["failed"] == 0


async def test_five_failures_in_a_row_stop_the_run(fake, tmp_path):
    fake.inject("GET", f"^/thoughts/[^/]+/(?!{HOME_ID})[^/]+/graph$", status=500,
                times=EVERY_ATTEMPT * 20)
    for i in range(6):
        fake.seed_thought(f"extra {i}", parent_id=HOME_ID)

    summary = await run(fake, tmp_path)

    assert summary.stopped == "aborted"
    assert summary.counts["failed"] == reindex_brain.MAX_CONSECUTIVE_FAILURES
    assert summary.failed


# ---------------------------------------------------------------- pacing


async def test_waits_the_rate_before_every_call(fake, tmp_path):
    await run(fake, tmp_path, rate=2.5)

    assert fake.slept.count(2.5) == len(fake.requests)


async def test_a_429_that_outlasts_the_client_is_waited_out(fake, tmp_path):
    fake.inject("GET", f"/{fake.ids['Alpha']}/graph$", status=429,
                headers={"Retry-After": "1"}, times=EVERY_ATTEMPT)

    summary = await run(fake, tmp_path)

    assert RATE_LIMIT_PAUSE_SECONDS in fake.slept
    assert summary.counts["failed"] == 0
    assert summary.counts["crawled"] == 7


# ------------------------------------------------------------------- notes


def note(fake: FakeBrain, name: str, text: str, *, lost: bool = False) -> str:
    tid = fake.ids[name]
    fake.notes[tid] = text
    if lost:
        fake.unindexed_notes.add(tid)
    return tid


async def test_without_notes_the_notes_are_left_alone(fake, tmp_path):
    note(fake, "Alpha", "Overwintering geraniums needs patience", lost=True)

    await run(fake, tmp_path)

    assert fake.calls("GET", "^/notes/") == []
    assert fake.calls("POST", "^/notes/") == []


async def test_resaves_a_note_the_full_text_index_lost_and_only_that_one(fake, tmp_path):
    lost = note(fake, "Alpha", "Overwintering geraniums needs patience", lost=True)
    note(fake, "Beta", "Compostable seedlings thrive indoors")

    summary = await run(fake, tmp_path, notes=True)

    assert summary.counts["note_resaved"] == 1
    assert summary.counts["note_indexed"] == 1
    saves = fake.calls("POST", "^/notes/.*/update$")
    assert [r.url.path.split("/")[-2] for r in saves] == [lost]
    assert json.loads(saves[0].content)["markdown"] == "Overwintering geraniums needs patience"
    assert fake.unindexed_notes == set()
    assert summary.counts["verify_note_findable"] == 1
    assert not summary.failed


async def test_a_resaved_note_reads_the_same_but_for_line_endings(fake, tmp_path):
    lost = note(fake, "Alpha", "Overwintering geraniums\r\nneeds patience\r\n", lost=True)

    await run(fake, tmp_path, notes=True)

    assert fake.notes[lost] == "Overwintering geraniums\nneeds patience\n"  # v2 turns CRLF into LF
    assert not list((state(tmp_path) / "note-backups").iterdir())  # the backup is dropped


async def test_notes_are_not_touched_by_a_dry_run(fake, tmp_path):
    note(fake, "Alpha", "Overwintering geraniums needs patience", lost=True)

    summary = await run(fake, tmp_path, notes=True, dry_run=True)

    assert summary.counts["note_would_resave"] == 1
    assert writes(fake) == []


async def test_limit_counts_note_resaves_and_a_resumed_run_finishes_the_notes(fake, tmp_path):
    for name, text in [("Alpha", "Overwintering geraniums needs patience"),
                       ("Beta", "Compostable seedlings thrive indoors")]:
        note(fake, name, text, lost=True)
    fake.unindexed_names = {fake.ids["Alpha"]}

    first = await run(fake, tmp_path, notes=True, limit=1)
    assert first.counts["name_tickled"] == 1 and first.counts["note_resaved"] == 0
    second = await run(fake, tmp_path, notes=True, resume=True)

    assert second.counts["note_resaved"] == 2
    assert fake.unindexed_notes == set()


async def test_a_note_with_no_distinctive_word_is_skipped(fake, tmp_path):
    note(fake, "Alpha", "see also: a b c 1234", lost=True)

    summary = await run(fake, tmp_path, notes=True)

    assert summary.counts["note_no_distinctive_word"] == 1
    assert fake.calls("POST", "^/notes/") == []


def test_distinctive_words_are_long_single_and_not_in_the_name_or_a_link():
    markdown = (
        "Alpha planning. Rhododendron cuttings: rhododendron again.\n"
        "See [the guide](https://example.com/horticulturalencyclopedia) and "
        "https://example.org/stratification <span>pollination</span>.\n"
        "Because stratification, germination, and Alpha-ish tomatoes; propagation; cat dog."
    )

    words = reindex_brain.distinctive_words(markdown, "Alpha")

    assert words == ["stratification", "germination", "pollination"]
    assert "rhododendron" not in words  # twice: likely common in this note
    assert "horticulturalencyclopedia" not in words  # a link target
    assert "because" not in words and "alpha" not in words


async def test_a_note_hit_only_counts_when_it_is_that_thoughts_note(fake, tmp_path):
    """The word is in Beta's name, so a name hit must not make Alpha's note look indexed."""
    async with _client(fake) as api:
        s = reindex_brain.Session(api, api, settings(tmp_path), sleep=fake.sleep)
        note(fake, "Alpha", "Overwintering geraniums", lost=True)
        fake.seed_thought("Overwintering plans", parent_id=HOME_ID)

        status = await reindex_brain.note_status(s, fake.ids["Alpha"], ["overwintering"])

    assert status == "missing"


async def test_a_search_that_came_back_full_cannot_say_the_note_is_missing(fake, tmp_path):
    for i in range(reindex_brain.SEARCH_CAP):
        fake.seed_thought(f"filler {i}", parent_id=HOME_ID)
    note(fake, "Alpha", "Zymurgy is fun", lost=True)
    async with _client(fake) as api:
        s = reindex_brain.Session(api, api, settings(tmp_path), sleep=fake.sleep)
        for tid in [t["id"] for t in fake.thoughts.values() if t["name"].startswith("filler")]:
            fake.notes[tid] = "zymurgy too"

        status = await reindex_brain.note_status(s, fake.ids["Alpha"], ["zymurgy"])
        roomy = await reindex_brain.note_status(s, fake.ids["Alpha"], ["zymurgy", "nonesuch"])

    assert status == "inconclusive"
    assert roomy == "missing"  # a second word whose search had room settles it


async def test_a_note_that_comes_back_different_is_rewritten_from_its_backup(fake, tmp_path):
    lost = note(fake, "Alpha", "Overwintering geraniums needs patience", lost=True)

    def garble_once(writer):
        real, calls = writer.create_or_update_note, []

        async def wrapper(brain_id, thought_id, markdown):
            calls.append(markdown)
            return await real(brain_id, thought_id, "garbled" if len(calls) == 1 else markdown)

        writer.create_or_update_note = wrapper

    summary = await run(fake, tmp_path, notes=True, break_writer=garble_once)

    assert fake.notes[lost] == "Overwintering geraniums needs patience"
    assert not summary.failed
    assert [json.loads(r.content)["markdown"] for r in fake.calls("POST", "^/notes/.*/update$")] \
        == ["garbled", "Overwintering geraniums needs patience"]


async def test_a_note_that_will_not_come_back_stops_the_run_and_keeps_the_backup(fake, tmp_path):
    lost = note(fake, "Alpha", "Overwintering geraniums needs patience", lost=True)

    def always_garble(writer):
        real = writer.create_or_update_note

        async def wrapper(brain_id, thought_id, markdown):
            return await real(brain_id, thought_id, "garbled")

        writer.create_or_update_note = wrapper

    summary = await run(fake, tmp_path, notes=True, break_writer=always_garble)

    assert summary.stopped == "aborted" and summary.counts["restore_failed"] == 1
    assert (state(tmp_path) / "note-backups" / f"{lost}.md").read_text() \
        == "Overwintering geraniums needs patience"
    assert len(reindex_brain.Journal(state(tmp_path) / "journal.jsonl").pending()) == 1


@pytest.mark.parametrize("current, expect_note, outcome", [
    ("Overwintering geraniums needs patience", "Overwintering geraniums needs patience", "unchanged"),
    ("", "Overwintering geraniums needs patience", "restored"),
    ("I edited this since", "I edited this since", "changed-elsewhere"),
])
async def test_recovery_after_a_crash_mid_note_save(fake, tmp_path, current, expect_note, outcome):
    lost = note(fake, "Alpha", "Overwintering geraniums needs patience", lost=True)
    with pytest.raises(SimulatedCrash):
        await run(fake, tmp_path, notes=True,
                  break_writer=lambda w: crash_on_call(w, "create_or_update_note", 1))
    fake.notes[lost] = current
    assert len(reindex_brain.Journal(state(tmp_path) / "journal.jsonl").pending()) == 1

    summary = await run(fake, tmp_path)

    assert summary.counts["recovered"] == 1
    assert fake.notes[lost] == expect_note
    assert reindex_brain.Journal(state(tmp_path) / "journal.jsonl").pending() == []
    backup = state(tmp_path) / "note-backups" / f"{lost}.md"
    assert backup.exists() == (outcome == "changed-elsewhere")


# ---------------------------------------------------------------------- CLI


def test_exclusive_refuses_a_second_run_in_the_same_state_directory(tmp_path):
    with reindex_brain.exclusive(tmp_path), pytest.raises(SystemExit) as refused:
        with reindex_brain.exclusive(tmp_path):
            pass
    assert "another run" in str(refused.value)
    with reindex_brain.exclusive(tmp_path):
        pass  # released


async def test_the_only_brain_is_the_default_and_several_are_ambiguous():
    class Api:
        def __init__(self, brains):
            self.brains = brains

        async def list_brains(self):
            return self.brains

    class B:
        def __init__(self, id, name):
            self.id, self.name = id, name

    assert await reindex_brain.only_brain(Api([B("one", "Main")])) == "one"
    with pytest.raises(SystemExit, match="--brain-id"):
        await reindex_brain.only_brain(Api([B("one", "Main"), B("two", "Scratch")]))


def test_main_without_a_key_stops_and_says_where_to_put_it(monkeypatch, capsys, tmp_path):
    monkeypatch.delenv("THEBRAIN_API_KEY", raising=False)
    monkeypatch.setattr(reindex_brain, "resolve_api_key", lambda: None)

    code = reindex_brain.main(["--brain-id", BRAIN_ID, "--state-dir", str(tmp_path)])

    assert code == 2
    err = capsys.readouterr().err
    assert "THEBRAIN_API_KEY" in err and "thebrain-api" in err


def test_main_runs_end_to_end_and_never_prints_the_key(fake, monkeypatch, capsys, tmp_path):
    fake.unindexed_names = {fake.ids["Alpha"]}
    monkeypatch.setattr(reindex_brain, "resolve_api_key", lambda: "SECRET-KEY-VALUE")
    monkeypatch.setattr(
        reindex_brain, "TheBrainAPI",
        lambda key, api_version: TheBrainAPI(
            key, api_version=api_version, transport=fake.transport,
            retry_policy=RetryPolicy(sleep=fake.sleep)),
    )

    monkeypatch.setattr(reindex_brain, "INDEX_SETTLE_SECONDS", 0.0)

    code = reindex_brain.main(["--brain-id", BRAIN_ID, "--rate", "0",
                               "--state-dir", str(tmp_path / "s")])

    out = capsys.readouterr()
    assert code == 0
    assert "name_tickled: 1" in out.out
    assert "SECRET-KEY-VALUE" not in out.out + out.err
    assert fake.thoughts[fake.ids["Alpha"]]["name"] == "Alpha"
