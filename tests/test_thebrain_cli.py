"""What the scripts share: finding the API key, and outwaiting a rate limit."""

import subprocess

import _thebrain_cli as cli
import pytest

from thebrain_mcp.api.errors import TheBrainRateLimitedError


def _limited() -> TheBrainRateLimitedError:
    return TheBrainRateLimitedError(
        "slow down", retry_after=None, status=429, method="GET", endpoint="/x")


def test_the_environment_wins_over_the_keychain():
    assert cli.resolve_api_key({"THEBRAIN_API_KEY": "env-key"}, lambda: "keychain-key") == "env-key"


def test_the_keychain_is_the_fallback():
    assert cli.resolve_api_key({}, lambda: "keychain-key") == "keychain-key"
    assert cli.resolve_api_key({"THEBRAIN_API_KEY": ""}, lambda: "keychain-key") == "keychain-key"


def test_no_key_anywhere_is_none():
    assert cli.resolve_api_key({}, lambda: None) is None


def test_the_keychain_item_is_read_by_service_name(monkeypatch):
    seen = {}

    def run(cmd, **kwargs):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout="the-key\n", stderr="")

    monkeypatch.setattr(cli.subprocess, "run", run)

    assert cli.keychain_password() == "the-key"
    assert seen["cmd"] == ["security", "find-generic-password", "-s", "thebrain-api", "-w"]


@pytest.mark.parametrize("outcome", [
    subprocess.CompletedProcess([], 44, stdout="", stderr="not found"),  # no such item
    FileNotFoundError(),  # not a Mac
    subprocess.TimeoutExpired("security", 15),
])
def test_a_missing_keychain_item_or_tool_is_no_key(monkeypatch, outcome):
    def run(cmd, **kwargs):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(cli.subprocess, "run", run)

    assert cli.keychain_password() is None


async def test_a_rate_limit_is_waited_out_then_the_call_goes_through():
    slept, attempts = [], []

    async def sleep(seconds):
        slept.append(seconds)

    async def call():
        attempts.append(1)
        if len(attempts) < 3:
            raise _limited()
        return "done"

    assert await cli.outwait_rate_limit(call, sleep) == "done"
    assert slept == [cli.RATE_LIMIT_PAUSE_SECONDS] * 2


async def test_a_rate_limit_that_never_lifts_is_raised_after_the_pauses():
    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    async def call():
        raise _limited()

    with pytest.raises(TheBrainRateLimitedError):
        await cli.outwait_rate_limit(call, sleep)
    assert len(slept) == cli.RATE_LIMIT_PAUSES - 1
