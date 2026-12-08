"""Tests for session management (vault.py)."""

import asyncio
import time

import pytest

from thebrain_mcp import vault
from thebrain_mcp.vault import (
    SESSION_TTL_SECONDS,
    UserSession,
    _sessions,
    clear_session,
    get_session,
    set_session,
)

# ---------------------------------------------------------------------------
# Session store
# ---------------------------------------------------------------------------


class TestSessionStore:
    def setup_method(self) -> None:
        _sessions.clear_all()

    def test_set_and_get(self) -> None:
        session = set_session("user1", "key", "brain")
        assert session.brain_id == "brain"
        assert session.active_brain_id == "brain"
        retrieved = get_session("user1")
        assert retrieved is session

    def test_sessions_speak_api_v2(self, monkeypatch) -> None:
        monkeypatch.delenv("THEBRAIN_API_VERSION", raising=False)
        assert set_session("user1", "key", "brain").api_client.api_version == "v2"

    def test_api_version_falls_back_to_v1_by_setting(self, monkeypatch) -> None:
        monkeypatch.setenv("THEBRAIN_API_VERSION", "v1")
        assert set_session("user1", "key", "brain").api_client.api_version == "v1"

    def test_get_missing(self) -> None:
        assert get_session("nonexistent") is None

    def test_expired_session_returns_none(self) -> None:
        set_session("user1", "key", "brain")
        # Backdate the cache entry to force expiry
        session, _ = _sessions._entries["user1"]
        _sessions._entries["user1"] = (session, time.time() - SESSION_TTL_SECONDS - 1)
        assert get_session("user1") is None
        assert "user1" not in _sessions

    def test_clear_session(self) -> None:
        set_session("user1", "key", "brain")
        clear_session("user1")
        assert get_session("user1") is None

    def test_clear_nonexistent_no_error(self) -> None:
        clear_session("nonexistent")  # should not raise


class TestUserSession:
    def test_repr_redacts_api_key(self) -> None:
        from thebrain_mcp.api.client import TheBrainAPI

        session = UserSession(
            api_key="super-secret-key",
            brain_id="brain-123",
            api_client=TheBrainAPI("super-secret-key"),
        )
        r = repr(session)
        assert "super-secret-key" not in r
        assert "<redacted>" in r
        assert "brain-123" in r

    def test_is_expired(self) -> None:
        from thebrain_mcp.api.client import TheBrainAPI

        session = UserSession(
            api_key="key",
            brain_id="brain",
            api_client=TheBrainAPI("key"),
        )
        assert not session.is_expired
        session.created_at = time.time() - SESSION_TTL_SECONDS - 1
        assert session.is_expired

    def test_age_seconds(self) -> None:
        from thebrain_mcp.api.client import TheBrainAPI

        session = UserSession(
            api_key="key",
            brain_id="brain",
            api_client=TheBrainAPI("key"),
            created_at=time.time() - 42,
        )
        assert 41 <= session.age_seconds <= 43


# ---------------------------------------------------------------------------
# Client lifecycle: a session's client is closed once nothing should use it
# ---------------------------------------------------------------------------


def _expire(user_id: str) -> None:
    session, _ = _sessions._entries[user_id]
    _sessions._entries[user_id] = (session, time.time() - SESSION_TTL_SECONDS - 1)


def _closed(session: UserSession) -> bool:
    return session.api_client.client.is_closed


class TestClientLifecycle:
    def setup_method(self) -> None:
        for user_id in list(vault._clients):
            clear_session(user_id)
        _sessions.clear_all()

    def test_replacing_a_session_closes_the_old_client(self) -> None:
        old = set_session("user1", "key", "brain")
        new = set_session("user1", "key2", "brain")

        assert _closed(old)
        assert not _closed(new)

    def test_clearing_a_session_closes_its_client(self) -> None:
        session = set_session("user1", "key", "brain")
        clear_session("user1")

        assert _closed(session)

    def test_an_expired_session_closes_its_client_when_next_looked_up(self) -> None:
        session = set_session("user1", "key", "brain")
        _expire("user1")

        assert get_session("user1") is None
        assert _closed(session)

    def test_a_new_session_closes_other_users_expired_clients(self) -> None:
        stale = set_session("user1", "key", "brain")
        _expire("user1")

        fresh = set_session("user2", "key", "brain")

        assert _closed(stale)
        assert not _closed(fresh)

    async def test_inside_the_event_loop_the_close_waits_out_the_grace_period(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(vault, "CLIENT_CLOSE_GRACE_SECONDS", 0.05)
        old = set_session("user1", "key", "brain")
        set_session("user1", "key2", "brain")

        assert not _closed(old), "a call that fetched the old client may still be running"
        await asyncio.sleep(0.1)
        await asyncio.gather(*vault._closing)

        assert _closed(old)
