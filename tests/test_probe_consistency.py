"""The consistency probe (scripts/probe_consistency.py), run against the fake TheBrain.

The fake's lags are known, so the probe must measure them back; and it must
refuse any brain but the named scratch brain before writing anything.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

from tests.fakes.fake_brain import BRAIN_ID, EVERY_ATTEMPT, HOME_ID, FakeBrain
from thebrain_mcp.api.client import TheBrainAPI
from thebrain_mcp.api.retry import RetryPolicy

_spec = importlib.util.spec_from_file_location(
    "probe_consistency", Path(__file__).parent.parent / "scripts" / "probe_consistency.py"
)
probe_consistency = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = probe_consistency  # dataclasses resolve annotations through it
_spec.loader.exec_module(probe_consistency)

SCRATCH = "Fake Brain"


def _client(fake: FakeBrain) -> TheBrainAPI:
    return TheBrainAPI("k", transport=fake.transport, retry_policy=RetryPolicy(sleep=fake.sleep))


def _clock(fake: FakeBrain) -> "probe_consistency.Clock":
    return probe_consistency.Clock(now=lambda: fake.now, sleep=fake.sleep, timeout=30)


async def _run(fake: FakeBrain, **kwargs):
    async with _client(fake) as writer, _client(fake) as reader:
        return await probe_consistency.probe(
            writer, reader, BRAIN_ID, kwargs.pop("name", SCRATCH), clock=_clock(fake), **kwargs
        )


async def test_measures_the_fakes_lags_and_cleans_up():
    fake = FakeBrain(graph_lag=0.5, index_lag=15)

    summary = (await _run(fake, rounds=2)).summary()

    lags = summary["lag_seconds"]
    assert lags["create"]["by_id"]["max"] == 0
    assert lags["create"]["change_log"]["max"] == 0
    assert lags["create"]["graph"]["median"] == 0.5
    assert lags["create"]["name_exact"]["median"] == 15
    assert lags["create"]["search"]["median"] == 15
    assert lags["rename"]["name_exact_old_gone"]["median"] == 15
    assert lags["delete"]["graph"]["median"] == 0.5
    assert lags["delete"]["search"]["median"] == 15
    assert lags["link"]["by_pair"]["max"] == 0
    assert all(s["n"] == 2 and s["missed"] == 0 for p in lags.values() for s in p.values())
    assert summary["delete_missing_thought"] == {"status": 404, "body": ""}
    assert summary["api_version"] == "v2"
    assert all(r.url.path.startswith("/v2/") for r in fake.requests)
    assert summary["cleanup_failures"] == []
    assert list(fake.thoughts) == [HOME_ID]


async def test_a_path_that_never_shows_the_write_is_a_miss():
    fake = FakeBrain(index_lag=1000)

    lags = (await _run(fake, rounds=1)).summary()["lag_seconds"]

    assert lags["create"]["search"] == {"n": 1, "missed": 1, "min": None, "median": None, "max": None}


async def test_refuses_a_brain_with_another_name_before_writing():
    fake = FakeBrain()

    with pytest.raises(probe_consistency.ProbeRefusedError, match="not 'My Scratch'"):
        await _run(fake, name="My Scratch")

    assert [r for r in fake.requests if r.method != "GET"] == []


async def test_refuses_a_big_brain_before_writing():
    fake = FakeBrain()
    for n in range(5):
        fake.seed_thought(f"Real thought {n}")

    with pytest.raises(probe_consistency.ProbeRefusedError, match="not a scratch brain"):
        await _run(fake, max_thoughts=3)

    assert [r for r in fake.requests if r.method != "GET"] == []


async def test_cleans_up_when_a_round_fails():
    fake = FakeBrain()
    fake.inject("POST", r"^/links/", status=400, body="no", times=10)

    with pytest.raises(Exception, match="HTTP 400"):
        await _run(fake, rounds=1)

    assert list(fake.thoughts) == [HOME_ID]


def test_markdown_table():
    results = probe_consistency.Results()
    results.add("create", {"graph": 0.5, "search": None})

    assert results.markdown().splitlines()[2:] == [
        "| create | graph | 1 | 0 | 0.50 | 0.50 | 0.50 |",
        "| create | search | 1 | 1 | — | — | — |",
        "",
        "Deleting a missing thought answered: {}",
    ]


async def test_every_thought_it_creates_carries_the_prefix():
    fake = FakeBrain()

    await _run(fake, rounds=2)

    created = [m["newValue"] for m in fake.modifications
               if m["modType"] == 101 and m["sourceType"] == 2]
    assert len(created) == 1 + 2 * 2  # the root, then two thoughts per round
    assert all(name.startswith(probe_consistency.NAME_PREFIX) for name in created)


async def test_cleanup_outwaits_a_rate_limit():
    fake = FakeBrain()
    fake.inject("POST", r"^/links/", status=400, body="no", times=10)  # fail the round
    fake.inject("DELETE", r"^/thoughts/", status=429, times=EVERY_ATTEMPT + 1)

    with pytest.raises(Exception, match="HTTP 400"):
        await _run(fake, rounds=1)

    assert list(fake.thoughts) == [HOME_ID]
    assert probe_consistency.RATE_LIMIT_PAUSE_SECONDS in fake.slept


async def test_a_delete_that_stays_rate_limited_is_reported_by_hand():
    fake = FakeBrain()
    fake.inject("DELETE", r"^/thoughts/", status=429, times=1000)
    results = probe_consistency.Results()
    async with _client(fake) as writer:
        stray = await writer.create_thought(BRAIN_ID, {"name": "stray", "kind": 1})
        await probe_consistency._clean_up(writer, BRAIN_ID, stray["id"], results, _clock(fake))

    assert results.cleanup_failures == [f"{stray['id']}: rate limited"]
    assert "CLEANUP FAILED" in results.markdown()


async def test_a_rate_limited_missing_delete_is_asked_again():
    fake = FakeBrain()
    fake.inject("DELETE", r"^/thoughts/", status=429, body="Too many requests", times=2)
    async with _client(fake) as writer:
        answer = await probe_consistency._delete_missing(writer, BRAIN_ID, _clock(fake))

    assert answer["status"] == 404
    assert len(fake.calls("DELETE", r"^/thoughts/")) == 3
