"""Pin today's transport behaviour of TheBrainAPI against the fake TheBrain.

Characterization tests — see tests/test_pinned_thought_tools.py for the convention.
"""

import httpx
import pytest

from tests.fakes.fake_brain import BRAIN_ID, HOME_ID, FakeBrain
from thebrain_mcp.api.client import TheBrainAPIError


async def test_affinity_cookie_is_not_kept(brain_api, fake_brain: FakeBrain):
    """D3, fixed: api.bra.in sets Azure's ARRAffinity cookie on every answer. Replaying
    it pinned every call in the hour-long session to one App Service instance."""
    await brain_api.get_thought(BRAIN_ID, HOME_ID)
    await brain_api.get_thought(BRAIN_ID, HOME_ID)

    assert all("cookie" not in r.headers for r in fake_brain.requests)
    assert len(brain_api.client.cookies) == 0


@pytest.mark.parametrize("fault", [httpx.ReadTimeout, httpx.ConnectError])
async def test_quirk_transport_faults_fail_once_without_retry(
    brain_api, fake_brain: FakeBrain, fault: type[httpx.TransportError]
):
    fake_brain.inject("GET", r"^/thoughts/", raises=fault)

    with pytest.raises(TheBrainAPIError, match=r"^Request failed: simulated transport fault$"):
        await brain_api.get_thought(BRAIN_ID, HOME_ID)

    assert len(fake_brain.requests) == 1


async def test_http_error_keeps_status_and_body_in_the_message(brain_api, fake_brain: FakeBrain):
    fake_brain.inject("GET", r"^/thoughts/", status=503, body="Service Unavailable")

    with pytest.raises(TheBrainAPIError, match=r"^HTTP 503: Service Unavailable$"):
        await brain_api.get_thought(BRAIN_ID, HOME_ID)


async def test_name_lookup_404_is_none_not_an_error(brain_api):
    assert await brain_api.get_thought_by_name(BRAIN_ID, "Nobody") is None
