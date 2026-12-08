"""A session reads its own recent writes while TheBrain's index catches up (fake TheBrain)."""

import time

import pytest

from tests.fakes.fake_brain import BRAIN_ID, FakeBrain
from thebrain_mcp.api.client import TheBrainAPI
from thebrain_mcp.api.recent import INDEX_LAG_SECONDS, OVERLAY_TTL_SECONDS, RecentWrites
from thebrain_mcp.tools.thoughts import (
    create_thought_tool,
    delete_thought_tool,
    get_thought_by_name_tool,
    search_thoughts_tool,
    update_thought_tool,
)

OTHER_BRAIN = "00000000-0000-4000-8000-000000000009"


@pytest.fixture
def clock(monkeypatch):
    """Wall-clock seconds the test can move; SessionCache and RecentWrites read time.time."""
    now = [1_000_000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    return now


class TestRecentWrites:
    def test_newest_first_per_brain(self, clock):
        recent = RecentWrites()
        recent.named(BRAIN_ID, "a", "A")
        recent.named(OTHER_BRAIN, "x", "X")
        recent.named(BRAIN_ID, "b", "B")
        recent.named(BRAIN_ID, "a", "A2")

        assert [(e.thought_id, e.name) for e in recent.live(BRAIN_ID)] == [("a", "A2"), ("b", "B")]

    def test_deleted_is_not_live_but_stales_the_index(self, clock):
        recent = RecentWrites()
        recent.named(BRAIN_ID, "a", "A")
        recent.deleted(BRAIN_ID, "a")

        assert recent.live(BRAIN_ID) == []
        assert recent.stale_under(BRAIN_ID, "a", "A") is True

    def test_a_rename_stales_the_old_name_only(self, clock):
        recent = RecentWrites()
        recent.named(BRAIN_ID, "a", "R&D")

        assert recent.stale_under(BRAIN_ID, "a", "Old") is True
        assert recent.stale_under(BRAIN_ID, "a", "R&amp;D") is False
        assert recent.stale_under(BRAIN_ID, "unknown", "Old") is False

    def test_entries_expire(self, clock):
        recent = RecentWrites()
        recent.named(BRAIN_ID, "a", "A")

        clock[0] += INDEX_LAG_SECONDS + 1
        assert recent.wrote_within(BRAIN_ID, INDEX_LAG_SECONDS) is False
        assert len(recent.live(BRAIN_ID)) == 1

        clock[0] += OVERLAY_TTL_SECONDS
        assert recent.live(BRAIN_ID) == []

    def test_oldest_writes_are_evicted_past_the_cap(self, clock):
        recent = RecentWrites(max_entries=2)
        for tid in ("a", "b", "c"):
            recent.named(BRAIN_ID, tid, tid.upper())

        assert [e.thought_id for e in recent.live(BRAIN_ID)] == ["c", "b"]


class TestOverlay:
    async def test_create_then_search_at_once(self, brain_api, fake_brain: FakeBrain):
        fake_brain.index_lag = 15
        made = await create_thought_tool(brain_api, BRAIN_ID, "Fresh idea")

        result = await search_thoughts_tool(brain_api, BRAIN_ID, "fresh")

        assert result["results"] == [{
            "thoughtId": made["thought"]["id"], "name": "Fresh idea", "matchType": "Thought",
            "attachmentId": None, "linkId": None, "source": "session_overlay",
        }]
        assert result["indexLagSeconds"] == INDEX_LAG_SECONDS

    async def test_delete_then_search_and_lookup(self, brain_api, fake_brain: FakeBrain):
        tid = fake_brain.seed_thought("Doomed")
        fake_brain.index_lag = 15
        await delete_thought_tool(brain_api, BRAIN_ID, tid)

        assert (await search_thoughts_tool(brain_api, BRAIN_ID, "Doomed"))["count"] == 0
        assert (await get_thought_by_name_tool(brain_api, BRAIN_ID, "Doomed"))["success"] is False

    async def test_rename_then_lookup_by_either_name(self, brain_api, fake_brain: FakeBrain):
        tid = fake_brain.seed_thought("Before")
        fake_brain.index_lag = 15
        await update_thought_tool(brain_api, BRAIN_ID, tid, name="After")

        new = await get_thought_by_name_tool(brain_api, BRAIN_ID, "After")
        old = await get_thought_by_name_tool(brain_api, BRAIN_ID, "Before")
        searched = await search_thoughts_tool(brain_api, BRAIN_ID, "Before")

        assert new["thought"]["id"] == tid
        assert old["success"] is False
        # The index still matches the old name; the result shows the new one.
        assert [(r["thoughtId"], r["name"]) for r in searched["results"]] == [(tid, "After")]

    async def test_a_thought_deleted_elsewhere_is_dropped_from_the_overlay(
        self, brain_api, fake_brain: FakeBrain
    ):
        fake_brain.index_lag = 15
        made = await create_thought_tool(brain_api, BRAIN_ID, "Short-lived")
        async with TheBrainAPI("k", transport=fake_brain.transport) as other_session:
            await other_session.delete_thought(BRAIN_ID, made["thought"]["id"])

        assert (await search_thoughts_tool(brain_api, BRAIN_ID, "Short"))["count"] == 0
        assert brain_api.recent.live(BRAIN_ID) == []

    async def test_the_overlay_comes_first_and_respects_max_results(
        self, brain_api, fake_brain: FakeBrain
    ):
        fake_brain.seed_thought("Plan A")
        fake_brain.index_lag = 15
        await create_thought_tool(brain_api, BRAIN_ID, "Plan B")

        result = await search_thoughts_tool(brain_api, BRAIN_ID, "Plan", max_results=1)

        assert [r["name"] for r in result["results"]] == ["Plan B"]

    async def test_without_recent_writes_there_is_no_lag_hint(
        self, brain_api, fake_brain: FakeBrain
    ):
        fake_brain.seed_thought("Settled")

        result = await search_thoughts_tool(brain_api, BRAIN_ID, "Settled")

        assert "indexLagSeconds" not in result
        assert "source" not in result["results"][0]

    async def test_an_empty_names_only_search_falls_back_to_the_exact_name(
        self, brain_api, fake_brain: FakeBrain
    ):
        tid = fake_brain.seed_thought("Exactly this")
        fake_brain.inject(
            "GET", r"^/search/", status=200, body="[]",
            headers={"content-type": "application/json"},
        )

        result = await search_thoughts_tool(
            brain_api, BRAIN_ID, "Exactly this", only_search_thought_names=True
        )

        assert result["results"] == [{
            "thoughtId": tid, "name": "Exactly this", "matchType": "Thought",
            "attachmentId": None, "linkId": None, "source": "name_exact",
        }]
