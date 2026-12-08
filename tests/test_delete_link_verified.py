"""Tests for TheBrainAPI.delete_link_verified() — verify-after-failure pattern."""

from unittest.mock import AsyncMock

import pytest

from thebrain_mcp.api.client import (
    TheBrainAPI,
    TheBrainAPIError,
    TheBrainHTTPError,
    TheBrainNotFoundError,
    TheBrainUpstreamError,
)
from thebrain_mcp.api.models import Link

BRAIN = "00000000-0000-0000-0000-000000000001"
LINK = "00000000-0000-0000-0000-000000000002"


def _http(cls: type[TheBrainHTTPError], status: int, method: str = "DELETE") -> TheBrainHTTPError:
    return cls(f"HTTP {status}", status=status, method=method, endpoint=f"/links/{BRAIN}/{LINK}")


def _make_api() -> TheBrainAPI:
    """Create a TheBrainAPI with mocked HTTP client."""
    api = TheBrainAPI.__new__(TheBrainAPI)
    api.api_key = "test"
    api.base_url = "https://api.bra.in"
    api.client = AsyncMock()
    return api


class TestDeleteLinkVerifiedNormalSuccess:
    @pytest.mark.asyncio
    async def test_200_returns_success(self):
        """Normal delete (200) passes through directly."""
        api = _make_api()
        api.delete_link = AsyncMock(return_value={"success": True})

        result = await api.delete_link_verified(BRAIN, LINK)

        assert result == {"success": True}
        api.delete_link.assert_called_once_with(BRAIN, LINK)


class TestDeleteLinkVerifiedGhostLink:
    @pytest.mark.asyncio
    async def test_400_then_get_404_returns_ghost(self):
        """400 on delete + link not found = ghost link, tolerated."""
        api = _make_api()
        api.delete_link = AsyncMock(
            side_effect=_http(TheBrainHTTPError, 400)
        )
        api.get_link = AsyncMock(
            side_effect=_http(TheBrainNotFoundError, 404, "GET")
        )

        result = await api.delete_link_verified(BRAIN, LINK)

        assert result["success"] is True
        assert result["ghost"] is True
        api.get_link.assert_called_once_with(BRAIN, LINK)


class TestDeleteLinkVerifiedAPIRefusal:
    @pytest.mark.asyncio
    async def test_400_then_get_200_raises_with_desktop_message(self):
        """400 on delete + link still exists = API refuses, clear error."""
        api = _make_api()
        api.delete_link = AsyncMock(
            side_effect=_http(TheBrainHTTPError, 400)
        )
        link = Link.model_validate({
            "id": LINK, "brainId": BRAIN,
            "thoughtIdA": "00000000-0000-0000-0000-000000000003",
            "thoughtIdB": "00000000-0000-0000-0000-000000000004",
            "relation": 1,
        })
        api.get_link = AsyncMock(return_value=link)

        with pytest.raises(TheBrainAPIError, match="desktop"):
            await api.delete_link_verified(BRAIN, LINK)

        api.get_link.assert_called_once_with(BRAIN, LINK)


class TestDeleteLinkVerifiedNon400Propagates:
    @pytest.mark.asyncio
    async def test_500_error_propagates(self):
        """Non-400 errors pass through without verification."""
        api = _make_api()
        api.delete_link = AsyncMock(
            side_effect=_http(TheBrainUpstreamError, 500)
        )
        api.get_link = AsyncMock()

        with pytest.raises(TheBrainAPIError, match="500"):
            await api.delete_link_verified(BRAIN, LINK)

        # Should NOT attempt get_link for non-400
        api.get_link.assert_not_called()

    @pytest.mark.asyncio
    async def test_403_error_propagates(self):
        """403 errors pass through without verification."""
        api = _make_api()
        api.delete_link = AsyncMock(
            side_effect=_http(TheBrainHTTPError, 403)
        )

        with pytest.raises(TheBrainAPIError, match="403"):
            await api.delete_link_verified(BRAIN, LINK)


class TestDeleteLinkVerifiedReadBackFault:
    @pytest.mark.asyncio
    async def test_400_then_read_back_fault_is_not_a_ghost(self):
        """A read-back that fails proves nothing, so the delete is not reported done."""
        api = _make_api()
        api.delete_link = AsyncMock(side_effect=_http(TheBrainHTTPError, 400))
        api.get_link = AsyncMock(side_effect=_http(TheBrainUpstreamError, 503, "GET"))

        with pytest.raises(TheBrainAPIError, match="reading it back .* failed"):
            await api.delete_link_verified(BRAIN, LINK)

    @pytest.mark.asyncio
    async def test_400_in_a_message_is_not_a_400_status(self):
        """Only the HTTP status decides; "400" in an error's text does not."""
        api = _make_api()
        api.delete_link = AsyncMock(
            side_effect=TheBrainAPIError("Request timed out after 400 ms")
        )
        api.get_link = AsyncMock()

        with pytest.raises(TheBrainAPIError, match="timed out"):
            await api.delete_link_verified(BRAIN, LINK)
        api.get_link.assert_not_called()
