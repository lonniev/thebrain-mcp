"""The =~ regex guard: validation, search terms, and the time-limited matcher."""

import pytest

from thebrain_mcp.brainquery import regex
from thebrain_mcp.brainquery.regex import (
    MAX_PATTERN_LENGTH,
    RegexError,
    compile_name_regex,
    fullmatch_names,
)


class TestSearchTerms:
    @pytest.mark.parametrize(("pattern", "terms"), [
        (".*Walsh", ("Walsh",)),
        ("^Graphable.*", ("Graphable",)),
        ("(?i)walsh|perrett", ("walsh", "perrett")),
        ("(?:John|Mary) Walsh.*", ("Walsh",)),
        ("(Walsh)+ & Co", ("Walsh",)),
        (r"v1\.2.*", ("v1.2",)),
    ])
    def test_the_literal_every_match_contains(self, pattern, terms):
        assert compile_name_regex(pattern).search_terms == terms

    @pytest.mark.parametrize("pattern", [".*", "[A-Z].*", "J.*", "Walsh|J.*", "(Walsh)?x"])
    def test_no_usable_literal(self, pattern):
        assert compile_name_regex(pattern).search_terms == ()


class TestRefused:
    @pytest.mark.parametrize(("pattern", "reason"), [
        ("(a+)+", "Nested quantifiers"),
        ("(?>a+)+", "Nested quantifiers"),
        (r"(\w+\s?)*", "Nested quantifiers"),
        (r"(a)\1", "Backreferences"),
        ("(?P<x>a)(?P=x)", "Backreferences"),
        ("(?=Walsh).*", "Lookahead and lookbehind"),
        ("(?<!Mr )Walsh", "Lookahead and lookbehind"),
        ("([", "Invalid regex"),
        ("W" * (MAX_PATTERN_LENGTH + 1), "the limit is 200"),
    ])
    def test_unsafe_or_malformed(self, pattern, reason):
        with pytest.raises(RegexError, match=reason):
            compile_name_regex(pattern)

    def test_a_bounded_repeat_alone_is_fine(self):
        assert compile_name_regex("Walsh{1,3}").search_terms == ("Wals",)


class TestFullmatchNames:
    async def test_the_whole_name_must_match(self):
        names = ["John Walsh", "Walsh-Ng", "WALSH", "x walsh"]

        assert await fullmatch_names(compile_name_regex(".*Walsh"), names) == [
            True, False, False, False
        ]
        assert await fullmatch_names(compile_name_regex("(?i).*walsh"), names) == [
            True, False, True, True
        ]

    async def test_no_names_needs_no_worker(self, monkeypatch):
        async def refuse(*args, **kwargs):
            raise AssertionError("spawned a worker for nothing")

        monkeypatch.setattr(regex.asyncio, "create_subprocess_exec", refuse)

        assert await fullmatch_names(compile_name_regex(".*Walsh"), []) == []

    async def test_a_match_past_the_time_limit_is_killed(self, monkeypatch):
        monkeypatch.setattr(regex, "REGEX_TIMEOUT_SECONDS", 0.3)

        with pytest.raises(RegexError, match="took longer than 0.3 s"):
            await fullmatch_names(compile_name_regex(".*" * 12 + "!"), ["a" * 200])

    async def test_a_failed_worker_is_reported(self, monkeypatch):
        monkeypatch.setattr(regex.sys, "executable", "/bin/false")

        with pytest.raises(RuntimeError, match="Regex worker failed"):
            await fullmatch_names(compile_name_regex(".*Walsh"), ["John Walsh"])
