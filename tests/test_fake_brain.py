"""The fake TheBrain models the vendor behaviour the pinning tests depend on."""

import httpx
import pytest

from tests.fakes.fake_brain import BRAIN_ID, EVERY_ATTEMPT, HOME_ID, FakeBrain
from thebrain_mcp.api.client import TheBrainAPI, TheBrainAPIError


async def test_reads_by_id_are_never_stale(fake_brain: FakeBrain):
    fake_brain.graph_lag = fake_brain.index_lag = 60
    async with TheBrainAPI("k", transport=fake_brain.transport) as api:
        created = await api.create_thought(BRAIN_ID, {"name": "Now", "kind": 1, "acType": 0})
        thought = await api.get_thought(BRAIN_ID, created["id"])

    assert thought.name == "Now"


async def test_graph_and_index_catch_up_independently():
    fake = FakeBrain(graph_lag=0.5, index_lag=15)
    async with TheBrainAPI("k", transport=fake.transport) as api:
        # Written around the client, so its session overlay doesn't hide the lag.
        await api.client.post(
            f"/thoughts/{BRAIN_ID}",
            json={"name": "Kid", "kind": 1, "acType": 0, "sourceThoughtId": HOME_ID, "relation": 1},
        )
        fake.advance(1)
        graph = await api.get_thought_graph(BRAIN_ID, HOME_ID)
        unindexed = await api.search_thoughts(BRAIN_ID, "Kid")
        fake.settle()
        indexed = await api.search_thoughts(BRAIN_ID, "Kid")

    assert [c.name for c in graph.children or []] == ["Kid"]
    assert unindexed == []
    assert [r.name for r in indexed] == ["Kid"]


async def test_create_escapes_html_entities_and_omitted_actype_is_private(brain_api, fake_brain):
    created = await brain_api.client.post(f"/thoughts/{BRAIN_ID}", json={"name": "A & B"})

    record = fake_brain.thoughts[created.json()["id"]]
    assert record["name"] == "A &amp; B"
    assert record["acType"] == 1


async def test_fault_before_commit_writes_nothing(brain_api, fake_brain: FakeBrain):
    fake_brain.inject("POST", r"^/thoughts/", raises=httpx.ConnectError, times=EVERY_ATTEMPT)

    with pytest.raises(TheBrainAPIError):
        await brain_api.create_thought(BRAIN_ID, {"name": "Never", "kind": 1, "acType": 0})

    assert fake_brain.named("Never") == []


async def test_fault_is_spent_after_its_times(brain_api, fake_brain: FakeBrain):
    fake_brain.inject("GET", r"^/thoughts/", status=400, times=2)

    for _ in range(2):
        with pytest.raises(TheBrainAPIError):
            await brain_api.get_thought(BRAIN_ID, HOME_ID)
    thought = await brain_api.get_thought(BRAIN_ID, HOME_ID)

    assert thought.id == HOME_ID


async def test_change_log_records_writes_newest_first(brain_api, fake_brain: FakeBrain):
    created = await brain_api.create_thought(BRAIN_ID, {"name": "Logged", "kind": 1, "acType": 0})
    await brain_api.delete_thought(BRAIN_ID, created["id"])

    mods = await brain_api.get_brain_modifications(BRAIN_ID, max_logs=10)

    assert [(m.mod_type, m.source_id) for m in mods] == [
        (102, created["id"]), (101, created["id"]),
    ]
