"""Pytest configuration and fixtures."""

import pytest

from tests.fakes.fake_brain import FakeBrain
from thebrain_mcp.api.client import TheBrainAPI
from thebrain_mcp.api.retry import RetryPolicy


@pytest.fixture
def mock_api_key() -> str:
    """Provide a mock API key for testing."""
    return "test_api_key_123"


@pytest.fixture
def api_client(mock_api_key: str) -> TheBrainAPI:
    """Provide a TheBrain API client for testing."""
    return TheBrainAPI(mock_api_key)


@pytest.fixture
def fake_brain() -> FakeBrain:
    """An in-memory TheBrain API with no lag; tests set lags and faults as needed."""
    return FakeBrain()


@pytest.fixture
async def brain_api(fake_brain: FakeBrain):
    """The real TheBrainAPI client wired to the fake TheBrain; retry waits move its clock."""
    api = TheBrainAPI(
        "fake-key",
        transport=fake_brain.transport,
        retry_policy=RetryPolicy(sleep=fake_brain.sleep),
    )
    yield api
    await api.close()


@pytest.fixture
async def brain_api_v1(fake_brain: FakeBrain):
    """``brain_api`` speaking API v1, for behaviour that differs between versions."""
    api = TheBrainAPI(
        "fake-key",
        transport=fake_brain.transport,
        retry_policy=RetryPolicy(sleep=fake_brain.sleep),
        api_version="v1",
    )
    yield api
    await api.close()
