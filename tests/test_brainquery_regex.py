"""The =~ regex guard: validation, search terms, and the time-limited matcher."""

import pytest

from thebrain_mcp.brainquery import regex
from thebrain_mcp.brainquery.regex import (
    MAX_PATTERN_LENGTH,
    MAX_SEARCH_TERMS,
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

    @pytest.mark.parametrize(("pattern", "terms"), [
        (r"\bWalsh\b", ("Walsh",)),
        (r"John\sWalsh", ("Walsh",)),
        (r"John\s+Walsh", ("Walsh",)),
        ("(?i).*walsh.*", ("walsh",)),
        (".* Walsh", ("Walsh",)),
        (".*?Walsh", ("Walsh",)),
        ("^Walsh", ("Walsh",)),
        ("[Ww]alsh|Perrett", ("Walsh", "Perrett")),
    ])
    def test_the_literal_starts_a_word(self, pattern, terms):
        assert compile_name_regex(pattern).search_terms == terms

    @pytest.mark.parametrize("pattern", [
        ".*[Ww].lsh.*",
        "(?i).*[Ww].lsh.*",
        "J.hn W.lsh",
        ".?Walsh",
        ".+Walsh",
        r"[^x]alsh",
        r"\wWalsh",
    ])
    def test_a_fragment_from_the_middle_of_a_word_is_not_searchable(self, pattern):
        assert compile_name_regex(pattern).search_terms == ()

    def test_a_later_word_of_a_run_that_starts_mid_word_counts(self):
        assert compile_name_regex(".*[Ww].lsh Perrett.*").search_terms == ("Perrett",)
        assert compile_name_regex(".*[Ww].lsh.*").search_terms == ()


class TestExpandedSearchWords:
    @pytest.mark.parametrize(("pattern", "terms"), [
        ("[Ww]alsh", ("Walsh",)),                 # case-only class: one search
        ("[Mm]ary [Ww]alsh", ("Mary Walsh",)),
        ("(Walsh|Perrett).*", ("Walsh", "Perrett")),
        ("(?i)(Mary|John) .*", ("Mary", "John")),
        ("[Jj]ohn|[Mm]ary", ("John", "Mary")),
        ("[bd]ob.*", ("bob", "dob")),
        ("[Ww]a(l|r)sh", ("Walsh", "Warsh")),
    ])
    def test_a_small_class_or_alternation_becomes_search_words(self, pattern, terms):
        assert compile_name_regex(pattern).search_terms == terms

    def test_plain_literals_are_preferred_to_expansion(self):
        assert compile_name_regex("(?:John|Mary) Walsh.*").search_terms == ("Walsh",)
        # "Wa" is searchable as it stands, so it is not expanded into Walsh and Warsh.
        assert compile_name_regex("Wa(l|r)sh").search_terms == ("Wa",)

    @pytest.mark.parametrize("pattern", [
        "[a-z]alsh",                      # 26 spellings
        "[a-c][a-c]alsh",                 # 9 spellings
        "(a|b|c)(d|e|f)(g|h|i)xx",
        "[^x]alsh",
        r"\dalsh",
        "[Ww](a.)lsh",                    # a group that is not plain text
        "[Ww](a|b.)lsh",                  # an alternative that is not plain text
        "(?:ab)*walsh",                   # a repeat of more than one item opens no word
    ])
    def test_a_wide_class_gives_no_search_words(self, pattern):
        assert compile_name_regex(pattern).search_terms == ()

    def test_eight_searches_are_the_most(self):
        eight = "alpha|bravo|charlie|delta|echo|foxtrot|golf|hotel"
        nine = f"{eight}|india"

        assert len(compile_name_regex(eight).search_terms) == MAX_SEARCH_TERMS
        assert compile_name_regex(nine).search_terms == ()


class TestMisplacedFlags:
    def test_the_message_shows_the_fixed_pattern(self):
        with pytest.raises(RegexError) as info:
            compile_name_regex(".*walsh.*(?i)")
        assert str(info.value) == (
            'Put (?i) at the start of the pattern: use "(?i).*walsh.*" '
            'instead of ".*walsh.*(?i)".'
        )

    def test_other_syntax_errors_keep_their_wording(self):
        with pytest.raises(RegexError, match=r"^Invalid regex '\(\[': "):
            compile_name_regex("([")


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
