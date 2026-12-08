"""Safe retries: what is resent, how long it waits, and what is never resent."""

import httpx
import pytest

from tests.fakes.fake_brain import BRAIN_ID, EVERY_ATTEMPT, HOME_ID, FakeBrain
from thebrain_mcp.api.client import TheBrainAPIError, TheBrainNotFoundError
from thebrain_mcp.api.errors import (
    TheBrainHTTPError,
    TheBrainRateLimitedError,
    TheBrainTransportError,
    TheBrainUpstreamError,
)
from thebrain_mcp.api.retry import Replay, RetryPolicy, replay_for
from thebrain_mcp.tools.attachments import add_file_attachment_tool
from thebrain_mcp.tools.links import delete_link_tool
from thebrain_mcp.tools.notes import append_to_note_tool
from thebrain_mcp.tools.thoughts import create_thought_tool, delete_thought_tool

WHERE = {"method": "GET", "endpoint": "/x"}


def upstream(status: int = 503) -> TheBrainUpstreamError:
    return TheBrainUpstreamError("busy", status=status, **WHERE)


def rate_limited(retry_after: float | None) -> TheBrainRateLimitedError:
    return TheBrainRateLimitedError("slow down", retry_after=retry_after, status=429, **WHERE)


def transport(maybe_sent: bool) -> TheBrainTransportError:
    return TheBrainTransportError("Request failed: x", maybe_sent=maybe_sent)


# ---------------------------------------------------------------------------
# Which requests may be resent
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "endpoint", "multipart", "replay"),
    [
        ("GET", f"/search/{BRAIN_ID}", False, Replay.ALWAYS),
        ("PATCH", f"/thoughts/{BRAIN_ID}/t", False, Replay.ALWAYS),
        ("DELETE", f"/thoughts/{BRAIN_ID}/t", False, Replay.ALWAYS),
        ("POST", f"/links/{BRAIN_ID}", False, Replay.ALWAYS),
        ("POST", f"/thoughts/{BRAIN_ID}", False, Replay.IF_UNSENT),
        ("POST", f"/notes/{BRAIN_ID}/t/append", False, Replay.IF_UNSENT),
        ("POST", f"/notes/{BRAIN_ID}/t/update", False, Replay.IF_UNSENT),
        ("POST", f"/attachments/{BRAIN_ID}/t/url", False, Replay.IF_UNSENT),
        ("POST", f"/attachments/{BRAIN_ID}/t/file", True, Replay.NEVER),
    ],
)
def test_replay_classification(method: str, endpoint: str, multipart: bool, replay: Replay):
    assert replay_for(method, endpoint, multipart=multipart) is replay


@pytest.mark.parametrize(
    ("error", "replay", "retried"),
    [
        (upstream(500), Replay.ALWAYS, True),
        (upstream(502), Replay.ALWAYS, True),
        (upstream(504), Replay.ALWAYS, True),
        (upstream(501), Replay.ALWAYS, False),
        (upstream(503), Replay.IF_UNSENT, False),
        (rate_limited(None), Replay.IF_UNSENT, True),
        (transport(maybe_sent=True), Replay.ALWAYS, True),
        (transport(maybe_sent=True), Replay.IF_UNSENT, False),
        (transport(maybe_sent=False), Replay.IF_UNSENT, True),
        (transport(maybe_sent=False), Replay.NEVER, False),
        (rate_limited(None), Replay.NEVER, False),
        (TheBrainHTTPError("HTTP 400: no", status=400, **WHERE), Replay.ALWAYS, False),
        (TheBrainAPIError("Request failed: bad json"), Replay.ALWAYS, False),
    ],
)
def test_what_is_retried(error: TheBrainAPIError, replay: Replay, retried: bool):
    delay = RetryPolicy().delay_before_retry(error, attempt=1, replay=replay, waited=0)

    assert (delay is not None) is retried


# ---------------------------------------------------------------------------
# How long it waits
# ---------------------------------------------------------------------------


def test_backoff_ceiling_doubles_up_to_the_cap_with_full_jitter():
    policy = RetryPolicy(max_attempts=10, base_delay=0.25, max_delay=2.0, jitter=lambda: 0.5)

    delays = [
        policy.delay_before_retry(upstream(), attempt=n, replay=Replay.ALWAYS, waited=0)
        for n in range(1, 6)
    ]

    assert delays == [0.125, 0.25, 0.5, 1.0, 1.0]


def test_gives_up_after_max_attempts():
    policy = RetryPolicy(max_attempts=3)

    assert policy.delay_before_retry(upstream(), attempt=2, replay=Replay.ALWAYS, waited=0)
    assert policy.delay_before_retry(
        upstream(), attempt=3, replay=Replay.ALWAYS, waited=0
    ) is None


def test_retry_after_is_honoured_up_to_its_cap():
    policy = RetryPolicy(max_retry_after=10)

    assert policy.delay_before_retry(
        rate_limited(4), attempt=1, replay=Replay.ALWAYS, waited=0
    ) == 4
    assert policy.delay_before_retry(
        rate_limited(11), attempt=1, replay=Replay.ALWAYS, waited=0
    ) is None


def test_a_429_without_retry_after_backs_off():
    policy = RetryPolicy(jitter=lambda: 1.0)

    assert policy.delay_before_retry(
        rate_limited(None), attempt=1, replay=Replay.ALWAYS, waited=0
    ) == 0.25


def test_total_wait_stays_inside_the_budget():
    policy = RetryPolicy(budget=5)

    assert policy.delay_before_retry(
        rate_limited(3), attempt=2, replay=Replay.ALWAYS, waited=2
    ) == 3
    assert policy.delay_before_retry(
        rate_limited(3), attempt=2, replay=Replay.ALWAYS, waited=2.5
    ) is None


async def test_a_long_retry_after_fails_at_once(brain_api, fake_brain: FakeBrain):
    fake_brain.inject("GET", r"^/thoughts/", status=429, headers={"Retry-After": "120"})

    with pytest.raises(TheBrainRateLimitedError, match=r"^HTTP 429: "):
        await brain_api.get_thought(BRAIN_ID, HOME_ID)

    assert fake_brain.slept == []


# ---------------------------------------------------------------------------
# Writes through the real client and tools
# ---------------------------------------------------------------------------


async def test_a_create_that_never_left_is_sent_again(brain_api, fake_brain: FakeBrain):
    fake_brain.inject("POST", r"^/thoughts/", raises=httpx.ConnectError)

    result = await create_thought_tool(brain_api, BRAIN_ID, "Second try")

    assert result["success"] is True
    assert len(fake_brain.named("Second try")) == 1


@pytest.mark.parametrize(
    "fault",
    [
        {"status": 503},
        {"status": 500, "commit": True},
        {"raises": httpx.ReadTimeout, "commit": True},
    ],
)
async def test_a_create_that_may_have_landed_is_looked_for_before_any_resend(
    brain_api, fake_brain: FakeBrain, fault: dict
):
    """Landed: it is found and not resent. Not landed (the change log says so):
    it is sent once more. Either way there is exactly one thought."""
    fake_brain.inject("POST", r"^/thoughts/", **fault)

    result = await create_thought_tool(brain_api, BRAIN_ID, "Once only")

    assert result["success"] is True
    assert len(fake_brain.named("Once only")) == 1
    assert len(fake_brain.calls("POST", r"^/thoughts/")) == (1 if fault.get("commit") else 2)
    assert result.get("deduplicated", False) is bool(fault.get("commit"))


async def test_a_create_rate_limited_before_it_ran_is_sent_again(
    brain_api, fake_brain: FakeBrain
):
    fake_brain.inject("POST", r"^/thoughts/", status=429, headers={"Retry-After": "2"})

    result = await create_thought_tool(brain_api, BRAIN_ID, "Throttled")

    assert result["success"] is True
    assert fake_brain.slept == [2.0]
    assert len(fake_brain.named("Throttled")) == 1


async def test_an_append_whose_answer_was_lost_is_not_resent(brain_api, fake_brain: FakeBrain):
    tid = fake_brain.seed_thought("Noted")
    fake_brain.inject("POST", r"/append$", raises=httpx.ReadTimeout, commit=True)

    result = await append_to_note_tool(brain_api, BRAIN_ID, tid, "Once.")

    assert result["success"] is True
    assert fake_brain.notes[tid] == "Once."
    assert len(fake_brain.calls("POST", r"/append$")) == 1


async def test_an_append_that_did_not_land_is_sent_again(brain_api, fake_brain: FakeBrain):
    tid = fake_brain.seed_thought("Noted")
    fake_brain.notes[tid] = "Before."
    fake_brain.inject("POST", r"/append$", status=502)

    result = await append_to_note_tool(brain_api, BRAIN_ID, tid, "Once.")

    assert result["success"] is True
    assert fake_brain.notes[tid] == "Before.\n\nOnce."
    assert len(fake_brain.calls("POST", r"/append$")) == 2


async def test_an_append_that_cannot_be_checked_is_not_resent(
    brain_api, fake_brain: FakeBrain, monkeypatch
):
    """The note was read before the append, but every read after it fails: whether
    the append landed is unknown, so it is not sent again."""
    tid = fake_brain.seed_thought("Noted")
    fake_brain.inject("POST", r"/append$", status=502)
    read_note = brain_api.get_note
    reads = 0

    async def get_note(*args, **kwargs):
        nonlocal reads
        reads += 1
        if reads > 1:
            raise TheBrainUpstreamError("HTTP 503", status=503, method="GET", endpoint="/notes")
        return await read_note(*args, **kwargs)

    monkeypatch.setattr(brain_api, "get_note", get_note)

    result = await append_to_note_tool(brain_api, BRAIN_ID, tid, "Once.")

    assert result["success"] is False
    assert len(fake_brain.calls("POST", r"/append$")) == 1


async def test_a_link_create_is_resent_and_upserts_one_link(brain_api, fake_brain: FakeBrain):
    a, b = fake_brain.seed_thought("A"), fake_brain.seed_thought("B")
    fake_brain.inject("POST", r"^/links/", status=502, commit=True)

    created = await brain_api.create_link(
        BRAIN_ID, {"thoughtIdA": a, "thoughtIdB": b, "relation": 3}
    )

    assert len(fake_brain.calls("POST", r"^/links/")) == 2
    assert list(fake_brain.links) == [created["id"]]


async def test_a_file_upload_is_never_resent(brain_api, fake_brain: FakeBrain, tmp_path):
    tid = fake_brain.seed_thought("Has file")
    path = tmp_path / "notes.txt"
    path.write_text("hello")
    fake_brain.inject("POST", r"/file$", raises=httpx.ConnectError)

    result = await add_file_attachment_tool(brain_api, BRAIN_ID, tid, str(path))

    assert result["success"] is False
    assert len(fake_brain.calls("POST", r"/file$")) == 1


class TestDeleteAfterARetry:
    async def test_404_after_a_send_that_landed_is_success(
        self, brain_api, fake_brain: FakeBrain
    ):
        tid = fake_brain.seed_thought("Doomed")
        fake_brain.inject("DELETE", r"^/thoughts/", raises=httpx.ReadTimeout, commit=True)

        result = await brain_api.delete_thought(BRAIN_ID, tid)

        assert result == {"success": True, "already_absent": True}
        assert len(fake_brain.calls("DELETE", r"^/thoughts/")) == 2

    async def test_the_tool_still_confirms_from_the_change_log(
        self, brain_api, fake_brain: FakeBrain
    ):
        tid = fake_brain.seed_thought("Doomed")
        fake_brain.inject("DELETE", r"^/thoughts/", status=503, commit=True)

        result = await delete_thought_tool(brain_api, BRAIN_ID, tid, confirm=True)

        assert result["success"] is True
        assert result["confirmation"]["confirmed"] is True
        assert tid not in fake_brain.thoughts

    async def test_404_after_a_send_that_never_left_is_still_not_found(
        self, brain_api, fake_brain: FakeBrain
    ):
        missing = "99999999-9999-4999-8999-999999999999"
        fake_brain.inject("DELETE", r"^/thoughts/", raises=httpx.ConnectError)

        with pytest.raises(TheBrainNotFoundError):
            await brain_api.delete_thought(BRAIN_ID, missing)

    async def test_404_after_a_429_is_still_not_found(self, brain_api, fake_brain: FakeBrain):
        missing = "99999999-9999-4999-8999-999999999999"
        fake_brain.inject("DELETE", r"^/thoughts/", status=429)

        with pytest.raises(TheBrainNotFoundError):
            await brain_api.delete_thought(BRAIN_ID, missing)

    async def test_a_link_delete_that_landed_reads_as_a_ghost(
        self, brain_api, fake_brain: FakeBrain
    ):
        """TheBrain answers 400 (not 404) for a link that is already gone, so a
        retried link DELETE ends in delete_link_verified's ghost check."""
        a, b = fake_brain.seed_thought("A"), fake_brain.seed_thought("B")
        lid = fake_brain.seed_link(a, b, relation=1)
        fake_brain.inject("DELETE", r"^/links/", status=504, commit=True)

        result = await delete_link_tool(brain_api, BRAIN_ID, lid)

        assert result["success"] is True
        assert lid not in fake_brain.links


async def test_retries_are_logged(brain_api, fake_brain: FakeBrain, caplog):
    fake_brain.inject("GET", r"^/thoughts/", status=503, times=EVERY_ATTEMPT - 1)

    await brain_api.get_thought(BRAIN_ID, HOME_ID)

    retries = [r for r in caplog.records if "retry" in r.getMessage()]
    assert [r.levelname for r in retries] == ["WARNING"] * (EVERY_ATTEMPT - 1)
