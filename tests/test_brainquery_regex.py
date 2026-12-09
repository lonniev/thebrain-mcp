"""The =~ regex: full ``re`` syntax, checked up front, matched under a clock."""

import pytest

from thebrain_mcp.brainquery import regex
from thebrain_mcp.brainquery.regex import (
    MAX_PATTERN_LENGTH,
    RegexError,
    check_name_regex,
    fullmatch_names,
)


class TestAnyRegexSyntaxIsAccepted:
    @pytest.mark.parametrize("pattern", [
        ".*Walsh",
        "(?i).*[Ww].lsh.*",
        "(a+)+",                    # nested quantifiers
        r"(\w+\s?)*",
        r"(\w)\1",                  # a backreference
        "(?P<x>a)(?P=x)",
        "(?=Walsh).*",              # lookarounds
        "(?<!Mr )Walsh",
        "(?<=John )Walsh",
        "(?!x).*",
        "[A-Z].*",
        "J.*|.*h",
        "^$",
        "(?i:walsh)",
        "a{2,5}b*?c++",
    ])
    def test_nothing_is_restricted(self, pattern):
        check_name_regex(pattern)


class TestRefused:
    @pytest.mark.parametrize(("pattern", "reason"), [
        ("([", "^Invalid regex '\\(\\[': "),
        ("(?P<x", "^Invalid regex"),
        ("W" * (MAX_PATTERN_LENGTH + 1), f"the limit is {MAX_PATTERN_LENGTH}"),
        ("a{99999999999}", "repetition count that is too large"),
    ])
    def test_malformed_or_oversized(self, pattern, reason):
        with pytest.raises(RegexError, match=reason):
            check_name_regex(pattern)

    def test_the_cap_is_512(self):
        assert MAX_PATTERN_LENGTH == 512

    def test_exactly_512_characters_is_accepted(self):
        check_name_regex("W" * 512)

    def test_513_characters_is_refused_plainly(self):
        with pytest.raises(RegexError) as info:
            check_name_regex("W" * 513)
        assert str(info.value) == "Regex is 513 characters; the limit is 512."

    def test_a_long_bad_pattern_is_not_echoed_whole(self):
        with pytest.raises(RegexError) as info:
            check_name_regex("x" * 500 + "(")
        assert len(str(info.value)) < 200


class TestMisplacedFlags:
    def test_the_message_shows_the_fixed_pattern(self):
        with pytest.raises(RegexError) as info:
            check_name_regex(".*walsh.*(?i)")
        assert str(info.value) == (
            'Put (?i) at the start of the pattern: use "(?i).*walsh.*" '
            'instead of ".*walsh.*(?i)".'
        )

    def test_several_flags_are_gathered(self):
        with pytest.raises(RegexError, match=r"Put \(\?is\) at the start"):
            check_name_regex("walsh(?i)(?s)")


class TestFullmatchNames:
    async def test_the_whole_name_must_match(self):
        names = ["John Walsh", "Walsh-Ng", "WALSH", "x walsh"]

        assert await fullmatch_names(".*Walsh", names) == [True, False, False, False]
        assert await fullmatch_names("(?i).*walsh", names) == [True, False, True, True]

    async def test_lookarounds_and_backreferences_match(self):
        names = ["John Walsh", "Mr Walsh", "abab", "abba"]

        assert await fullmatch_names("(?<!Mr )(?:John )?Walsh", names) == [
            True, False, False, False
        ]
        assert await fullmatch_names(r"(ab)\1", names) == [False, False, True, False]

    async def test_no_names_needs_no_worker(self, monkeypatch):
        async def refuse(*args, **kwargs):
            raise AssertionError("spawned a worker for nothing")

        monkeypatch.setattr(regex.asyncio, "create_subprocess_exec", refuse)

        assert await fullmatch_names(".*Walsh", []) == []

    async def test_a_runaway_pattern_is_killed_at_the_time_limit(self, monkeypatch):
        monkeypatch.setattr(regex, "REGEX_TIMEOUT_SECONDS", 0.3)

        with pytest.raises(RegexError, match="took longer than 0.3 s"):
            await fullmatch_names("(a+)+$", ["a" * 40 + "!"])

    async def test_a_failed_worker_is_reported(self, monkeypatch):
        monkeypatch.setattr(regex.sys, "executable", "/bin/false")

        with pytest.raises(RuntimeError, match="Regex worker failed"):
            await fullmatch_names(".*Walsh", ["John Walsh"])
