"""TheBrainAPI raises typed errors whose messages are the ones callers always saw."""

import httpx
import pytest

from tests.fakes.fake_brain import BRAIN_ID, EVERY_ATTEMPT, HOME_ID, FakeBrain
from thebrain_mcp.api.client import (
    TheBrainAPIError,
    TheBrainHTTPError,
    TheBrainNotFoundError,
    TheBrainRateLimitedError,
    TheBrainTransportError,
    TheBrainUpstreamError,
    _retry_after_seconds,
)

MISSING = "99999999-9999-4999-8999-999999999999"


async def test_404_is_not_found_with_todays_message(brain_api):
    with pytest.raises(TheBrainNotFoundError) as caught:
        await brain_api.delete_thought(BRAIN_ID, MISSING)

    err = caught.value
    assert str(err) == f"HTTP 404: (empty body) for DELETE /thoughts/{BRAIN_ID}/{MISSING}"
    assert (err.status, err.method, err.endpoint) == (
        404, "DELETE", f"/thoughts/{BRAIN_ID}/{MISSING}",
    )


async def test_5xx_is_upstream_and_keeps_the_self_describing_message(
    brain_api, fake_brain: FakeBrain
):
    fake_brain.inject("GET", r"^/search/", status=500, times=EVERY_ATTEMPT)

    with pytest.raises(TheBrainUpstreamError, match="upstream fault in TheBrain") as caught:
        await brain_api.search_thoughts(BRAIN_ID, "x")

    assert caught.value.status == 500


async def test_429_carries_retry_after(brain_api, fake_brain: FakeBrain):
    fake_brain.inject("GET", r"^/search/", status=429, headers={"Retry-After": "7"},
                      times=EVERY_ATTEMPT)

    with pytest.raises(TheBrainRateLimitedError, match=r"^HTTP 429: \(empty body\)") as caught:
        await brain_api.search_thoughts(BRAIN_ID, "x")

    assert caught.value.retry_after == 7.0


async def test_other_statuses_are_plain_http_errors(brain_api, fake_brain: FakeBrain):
    fake_brain.inject("PATCH", r"^/thoughts/", status=400, body="Bad Request")

    with pytest.raises(TheBrainHTTPError, match=r"^HTTP 400: Bad Request$") as caught:
        await brain_api.update_thought(BRAIN_ID, HOME_ID, {"label": "x"})

    assert type(caught.value) is TheBrainHTTPError
    assert caught.value.status == 400


async def test_name_lookup_errors_keep_the_name_exact_label(brain_api, fake_brain: FakeBrain):
    fake_brain.inject("GET", r"^/thoughts/[^/]+$", status=503, body="busy",
                      times=EVERY_ATTEMPT)

    with pytest.raises(TheBrainUpstreamError, match=r"^HTTP 503: busy$") as caught:
        await brain_api.get_thoughts_by_name(BRAIN_ID, "Home")

    assert caught.value.endpoint == f"/thoughts/{BRAIN_ID}?nameExact"


@pytest.mark.parametrize(
    ("fault", "maybe_sent"),
    [
        (httpx.ConnectError, False),
        (httpx.ConnectTimeout, False),
        (httpx.PoolTimeout, False),
        (httpx.ReadTimeout, True),
        (httpx.WriteTimeout, True),
        (httpx.RemoteProtocolError, True),
    ],
)
async def test_transport_faults_say_whether_the_request_may_have_been_sent(
    brain_api, fake_brain: FakeBrain, fault: type[httpx.TransportError], maybe_sent: bool
):
    fake_brain.inject("POST", r"^/thoughts/", raises=fault, times=EVERY_ATTEMPT)

    with pytest.raises(TheBrainTransportError, match=r"^Request failed: ") as caught:
        await brain_api.create_thought(BRAIN_ID, {"name": "X", "kind": 1, "acType": 0})

    assert caught.value.maybe_sent is maybe_sent


async def test_unparseable_answer_is_a_plain_api_error(brain_api, fake_brain: FakeBrain):
    fake_brain.inject(
        "GET", r"^/thoughts/", status=200, body="{not json",
        headers={"content-type": "application/json"},
    )

    with pytest.raises(TheBrainAPIError, match=r"^Request failed: ") as caught:
        await brain_api.get_thought(BRAIN_ID, HOME_ID)

    assert type(caught.value) is TheBrainAPIError


@pytest.mark.parametrize(
    ("header", "seconds"),
    [(None, None), ("", None), ("12", 12.0), ("soon", None),
     ("Wed, 21 Oct 2015 07:28:00 GMT", 0.0)],
)
def test_retry_after_parsing(header: str | None, seconds: float | None):
    assert _retry_after_seconds(header) == seconds


def test_retry_after_http_date_in_the_future():
    from datetime import UTC, datetime, timedelta
    from email.utils import format_datetime

    when = format_datetime(datetime.now(UTC) + timedelta(seconds=30), usegmt=True)

    assert 25 < _retry_after_seconds(when) <= 30
