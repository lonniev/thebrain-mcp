"""BrainQuery end to end: the real client over the fake TheBrain.

These run the brain_query pipeline (parse, plan, the real TheBrainAPI) against
tests.fakes.fake_brain, which honours ``includeSiblings`` and
``onlySearchThoughtNames`` the way api.bra.in does, so they see what a mocked
``get_thought_graph`` cannot.
"""

from urllib.parse import parse_qs, urlparse

import pytest

from tests.fakes.fake_brain import BRAIN_ID, EVERY_ATTEMPT, FakeBrain
from tests.test_pinned_composite_tools import bql
from thebrain_mcp.brainquery import planner, regex
from thebrain_mcp.brainquery.planner import INDEX_WARNING

MISSING_ID = "99999999-9999-4999-8999-999999999999"


def _names(result: dict, var: str) -> list[str]:
    return [t["name"] for t in result["results"][var]]


def _row_names(result: dict) -> list[dict[str, str]]:
    return [{var: t["name"] for var, t in row.items()} for row in result["rows"]]


def _writes(result: dict) -> list[tuple[str, str, str, str]]:
    """What a CREATE wrote: (kind, from, to, relation)."""
    return [
        (c["type"], c.get("parent", c.get("from")), c.get("name", c.get("to")), c["relation"])
        for c in result["created"]
    ]


def _params(fake_brain: FakeBrain, path: str) -> list[dict[str, list[str]]]:
    return [parse_qs(urlparse(str(r.url)).query) for r in fake_brain.calls("GET", path)]


def _id(fake_brain: FakeBrain, name: str) -> str:
    return fake_brain.named(name)[0]["id"]


@pytest.fixture
def walsh_brain(fake_brain: FakeBrain) -> FakeBrain:
    """Leadership has three people; one more thought only mentions Walsh in its label."""
    lead = fake_brain.seed_thought("Leadership")
    john = fake_brain.seed_thought(
        "John Walsh", parent_id=lead, label="CEO (current, post-acquisition)"
    )
    fake_brain.seed_thought("Mary Walsh-Ng", parent_id=lead)
    fake_brain.seed_thought("Dave Perrett", parent_id=lead)
    fake_brain.seed_thought("John's Notes", parent_id=john)
    fake_brain.seed_thought("Graphable", label="Walsh's company")
    fake_brain.seed_thought("Graphable — Leadership & Bench")
    return fake_brain


class TestSearchOperators:
    @pytest.mark.parametrize("op", ["CONTAINS", "STARTS WITH", "ENDS WITH"])
    async def test_text_operators_search_names_only(self, brain_api, walsh_brain, op):
        await bql(brain_api, f'MATCH (n) WHERE n.name {op} "Walsh" RETURN n')

        assert _params(walsh_brain, r"^/search/")[0]["onlySearchThoughtNames"] == ["true"]

    async def test_contains_ignores_a_label_mention(self, brain_api, walsh_brain):
        result = await bql(brain_api, 'MATCH (n) WHERE n.name CONTAINS "Walsh" RETURN n')

        assert sorted(_names(result, "n")) == ["John Walsh", "Mary Walsh-Ng"]


class TestRegexOperator:
    async def test_a_regex_matches_whole_names(self, brain_api, walsh_brain):
        result = await bql(brain_api, 'MATCH (n) WHERE n.name =~ ".*Walsh" RETURN n')

        assert _names(result, "n") == ["John Walsh"]
        search = _params(walsh_brain, r"^/search/")
        assert [p["queryText"] for p in search] == [["Walsh"]]
        assert search[0]["onlySearchThoughtNames"] == ["true"]
        assert search[0]["maxResults"] == [str(planner.REGEX_SEARCH_LIMIT)]

    async def test_an_anchored_prefix(self, brain_api, walsh_brain):
        result = await bql(brain_api, 'MATCH (n) WHERE n.name =~ "^Graphable.*" RETURN n')

        assert sorted(_names(result, "n")) == ["Graphable", "Graphable — Leadership & Bench"]

    async def test_a_regex_is_case_sensitive(self, brain_api, walsh_brain):
        result = await bql(brain_api, 'MATCH (n) WHERE n.name =~ ".*walsh" RETURN n')

        assert result["success"] and result["results"]["n"] == []

    async def test_the_i_flag_ignores_case(self, brain_api, walsh_brain):
        result = await bql(brain_api, 'MATCH (n) WHERE n.name =~ "(?i).*walsh" RETURN n')

        assert _names(result, "n") == ["John Walsh"]

    async def test_a_thought_found_twice_is_listed_once_in_search_order(
        self, brain_api, walsh_brain
    ):
        query = 'MATCH (n) WHERE n.name =~ "Mary Walsh-Ng|John Walsh|Mary.*" RETURN n'

        assert _names(await bql(brain_api, query), "n") == ["Mary Walsh-Ng", "John Walsh"]

    async def test_each_alternative_is_searched(self, brain_api, walsh_brain):
        result = await bql(brain_api, 'MATCH (n) WHERE n.name =~ "John .*|Dave .*" RETURN n')

        assert sorted(_names(result, "n")) == ["Dave Perrett", "John Walsh"]
        assert [p["queryText"] for p in _params(walsh_brain, r"^/search/")] == [
            ["John"], ["Dave"]
        ]

    async def test_a_top_level_regex_warns_the_index_can_be_incomplete(
        self, brain_api, walsh_brain
    ):
        result = await bql(brain_api, 'MATCH (n) WHERE n.name =~ ".*Walsh" RETURN n')

        assert result["warnings"] == [INDEX_WARNING]

    async def test_a_full_search_page_warns_matches_may_be_missing(
        self, brain_api, walsh_brain, monkeypatch
    ):
        monkeypatch.setattr(planner, "REGEX_SEARCH_LIMIT", 2)

        result = await bql(brain_api, 'MATCH (n) WHERE n.name =~ ".*Walsh.*" RETURN n')

        assert any("hit its 2-result limit" in w for w in result["warnings"])

    async def test_a_regex_without_a_literal_word_is_refused_before_any_call(
        self, brain_api, walsh_brain
    ):
        result = await bql(brain_api, 'MATCH (n) WHERE n.name =~ "J.*" RETURN n')

        assert not result["success"]
        assert "would scan every thought" in result["errors"][0]
        assert walsh_brain.requests == []

    async def test_a_thought_written_this_session_is_found_inside_the_index_lag(
        self, brain_api, walsh_brain
    ):
        walsh_brain.index_lag = 15
        await brain_api.create_thought(BRAIN_ID, {"name": "Zed Walsh", "kind": 1, "acType": 0})

        result = await bql(brain_api, 'MATCH (n) WHERE n.name =~ ".*Walsh" RETURN n')

        assert sorted(_names(result, "n")) == ["John Walsh", "Zed Walsh"]

    async def test_after_a_traversal_the_regex_filters_the_reached_thoughts(
        self, brain_api, walsh_brain
    ):
        query = 'MATCH (p {name: "Leadership"})-[:CHILD]->(m) WHERE m.name =~ "%s" RETURN m'

        assert _names(await bql(brain_api, query % ".*Walsh"), "m") == ["John Walsh"]
        assert (await bql(brain_api, query % "Walsh"))["results"]["m"] == []
        assert walsh_brain.calls("GET", r"^/search/") == []

    async def test_a_runaway_regex_is_stopped(self, brain_api, fake_brain, monkeypatch):
        monkeypatch.setattr(regex, "REGEX_TIMEOUT_SECONDS", 0.3)
        hub = fake_brain.seed_thought("Hub")
        fake_brain.seed_thought("a" * 200, parent_id=hub)

        result = await bql(
            brain_api,
            'MATCH (p {name: "Hub"})-->(m) WHERE m.name =~ "' + ".*" * 12 + '!" RETURN m',
        )

        assert not result["success"]
        assert "took longer than 0.3 s" in result["errors"][0]


SCOPED = (
    'MATCH (p {name: "Leadership"})-[:CHILD*1..2]->(m) '
    'WHERE m.name =~ "(?i).*[Ww].lsh.*" RETURN m'
)


class TestRegexNeedsAScope:
    """TheBrain searches whole words and word beginnings; a =~ that cannot be searched
    for must be anchored on a known thought, or it would be a scan of the whole brain."""

    async def test_a_literal_from_the_middle_of_a_word_is_a_full_scan(
        self, brain_api, walsh_brain
    ):
        result = await bql(brain_api, 'MATCH (n) WHERE n.name =~ "(?i).*[Ww].lsh.*" RETURN n')

        assert not result["success"] and "results" not in result
        error = result["errors"][0]
        assert 'would scan every thought' in error
        assert walsh_brain.requests == []
        # The way out is built from the caller's own pattern and variable.
        assert (
            'MATCH (p {name: "…"})-[:CHILD*1..3]->(n) '
            'WHERE n.name =~ "(?i).*[Ww].lsh.*" RETURN n'
        ) in error
        assert 'MATCH (p {id: "…"})-[:CHILD*1..3]->(n)' in error

    async def test_the_example_avoids_the_anchor_variable_name(self, brain_api, walsh_brain):
        result = await bql(brain_api, 'MATCH (p) WHERE p.name =~ ".*[Ww].lsh" RETURN p')

        assert 'MATCH (q {name: "…"})-[:CHILD*1..3]->(p)' in result["errors"][0]

    async def test_a_literal_word_after_dot_star_is_searched(self, brain_api, walsh_brain):
        result = await bql(brain_api, 'MATCH (n) WHERE n.name =~ "(?i).*walsh.*" RETURN n')

        assert sorted(_names(result, "n")) == ["John Walsh", "Mary Walsh-Ng"]
        assert [p["queryText"] for p in _params(walsh_brain, r"^/search/")] == [["walsh"]]

    @pytest.mark.parametrize("pattern", [
        r"(?i)Mary\s+walsh.*",
        r"(?i)^mary walsh.*",
        r"(?i).*\bwalsh-ng",
    ])
    async def test_a_word_start_after_space_caret_or_boundary_counts(
        self, brain_api, walsh_brain, pattern
    ):
        result = await bql(brain_api, f'MATCH (n) WHERE n.name =~ "{pattern}" RETURN n')

        assert _names(result, "n") == ["Mary Walsh-Ng"]

    async def test_every_alternative_needs_a_searchable_word(self, brain_api, walsh_brain):
        result = await bql(brain_api, 'MATCH (n) WHERE n.name =~ "John .*|.*[Ww].lsh" RETURN n')

        assert not result["success"] and "would scan every thought" in result["errors"][0]
        assert walsh_brain.requests == []

    async def test_scoped_under_a_known_thought_the_same_pattern_finds_it(
        self, brain_api, walsh_brain
    ):
        result = await bql(brain_api, SCOPED)

        assert sorted(_names(result, "m")) == ["John Walsh", "Mary Walsh-Ng"]
        assert walsh_brain.calls("GET", r"^/search/") == []

    async def test_scoped_by_id(self, brain_api, walsh_brain):
        lead = _id(walsh_brain, "Leadership")
        result = await bql(brain_api, SCOPED.replace('{name: "Leadership"}', f'{{id: "{lead}"}}'))

        assert sorted(_names(result, "m")) == ["John Walsh", "Mary Walsh-Ng"]

    async def test_an_unsearchable_regex_on_an_unanchored_source_is_refused(
        self, brain_api, walsh_brain
    ):
        result = await bql(
            brain_api, 'MATCH (a)-[:CHILD]->(m) WHERE a.name =~ ".*[Ww].lsh" RETURN m'
        )

        assert not result["success"] and "would scan every thought" in result["errors"][0]
        assert walsh_brain.requests == []

    async def test_a_name_anchors_the_node_and_the_regex_confirms_it(
        self, brain_api, walsh_brain
    ):
        query = 'MATCH (n {name: "%s"}) WHERE n.name =~ "(?i).*[Ww].lsh.*" RETURN n'

        assert _names(await bql(brain_api, query % "John Walsh"), "n") == ["John Walsh"]
        assert (await bql(brain_api, query % "Dave Perrett"))["results"]["n"] == []
        assert walsh_brain.calls("GET", r"^/search/") == []

    async def test_an_id_anchors_the_node_and_the_regex_confirms_it(self, brain_api, walsh_brain):
        john = _id(walsh_brain, "John Walsh")
        query = f'MATCH (n {{id: "{john}"}}) WHERE n.name =~ "%s" RETURN n'

        assert _names(await bql(brain_api, query % ".*[Ww].lsh"), "n") == ["John Walsh"]
        assert (await bql(brain_api, query % ".*Perrett"))["results"]["n"] == []

    async def test_a_name_beside_another_operator_is_still_ignored(self, brain_api, walsh_brain):
        result = await bql(
            brain_api,
            'MATCH (n {name: "Dave Perrett"}) WHERE n.name CONTAINS "Walsh" RETURN n',
        )

        assert sorted(_names(result, "n")) == ["John Walsh", "Mary Walsh-Ng"]

    async def test_a_not_regex_only_filters_so_it_needs_no_literal(self, brain_api, walsh_brain):
        result = await bql(
            brain_api,
            'MATCH (p {name: "Leadership"})-[:CHILD]->(m) '
            'WHERE NOT m.name =~ ".*[Ww].lsh.*" RETURN m',
        )

        assert _names(result, "m") == ["Dave Perrett"]

    async def test_a_class_at_a_word_start_is_searched_as_one_word(self, brain_api, walsh_brain):
        result = await bql(brain_api, 'MATCH (n) WHERE n.name =~ ".*[Ww]alsh.*" RETURN n')

        assert sorted(_names(result, "n")) == ["John Walsh", "Mary Walsh-Ng"]
        assert [p["queryText"] for p in _params(walsh_brain, r"^/search/")] == [["Walsh"]]

    async def test_an_alternation_is_searched_word_by_word(self, brain_api, walsh_brain):
        result = await bql(
            brain_api, 'MATCH (n) WHERE n.name =~ ".*(Walsh|Perrett).*" RETURN n'
        )

        assert sorted(_names(result, "n")) == ["Dave Perrett", "John Walsh", "Mary Walsh-Ng"]
        assert [p["queryText"] for p in _params(walsh_brain, r"^/search/")] == [
            ["Walsh"], ["Perrett"]
        ]

    async def test_too_many_searches_is_a_full_scan(self, brain_api, walsh_brain):
        result = await bql(brain_api, 'MATCH (n) WHERE n.name =~ ".*[a-z]alsh.*" RETURN n')

        assert not result["success"] and "would scan every thought" in result["errors"][0]
        assert walsh_brain.requests == []


class TestSimilar:
    async def test_similar_is_the_old_fuzzy_lookup_with_content_hits(
        self, brain_api, walsh_brain
    ):
        result = await bql(brain_api, 'MATCH (n) WHERE n.name SIMILAR "Walsh" RETURN n')

        assert "Graphable" in _names(result, "n")
        assert _params(walsh_brain, r"^/search/")[0]["onlySearchThoughtNames"] == ["false"]


class TestTraversal:
    async def test_sibling_traversal_reads_siblings(self, brain_api, walsh_brain):
        result = await bql(brain_api, 'MATCH (p {name: "John Walsh"})-[:SIBLING]->(s) RETURN s')

        assert sorted(_names(result, "s")) == ["Dave Perrett", "Mary Walsh-Ng"]
        assert _params(walsh_brain, r"/graph$")[0]["includeSiblings"] == ["true"]

    async def test_a_union_includes_siblings(self, brain_api, walsh_brain):
        result = await bql(
            brain_api, 'MATCH (p {name: "John Walsh"})-[:PARENT|SIBLING]->(m) RETURN m'
        )

        assert sorted(_names(result, "m")) == ["Dave Perrett", "Leadership", "Mary Walsh-Ng"]

    async def test_a_left_arrow_reads_the_relation_reversed(self, brain_api, walsh_brain):
        parents = await bql(brain_api, 'MATCH (c {name: "John Walsh"})<-[:CHILD]-(p) RETURN p')
        children = await bql(
            brain_api, 'MATCH (p {name: "Leadership"})<-[:PARENT]-(c) RETURN c'
        )

        assert _names(parents, "p") == ["Leadership"]
        assert sorted(_names(children, "c")) == ["Dave Perrett", "John Walsh", "Mary Walsh-Ng"]

    async def test_an_undirected_relationship_reads_both_ways(self, brain_api, walsh_brain):
        result = await bql(brain_api, 'MATCH (j {name: "John Walsh"})-[:CHILD]-(x) RETURN x')

        assert sorted(_names(result, "x")) == ["John's Notes", "Leadership"]

    async def test_an_undirected_wildcard_reads_every_relation(self, brain_api, walsh_brain):
        result = await bql(brain_api, 'MATCH (j {name: "John Walsh"})-[]-(x) RETURN x')

        assert sorted(_names(result, "x")) == [
            "Dave Perrett", "John's Notes", "Leadership", "Mary Walsh-Ng"
        ]

    async def test_a_graph_thebrain_refuses_reaches_nothing(self, brain_api, walsh_brain):
        walsh_brain.inject(
            "GET", r"/graph$", status=404, times=EVERY_ATTEMPT
        )

        result = await bql(brain_api, 'MATCH (p {name: "Leadership"})-->(c) RETURN c')

        assert result["success"] and result["results"]["c"] == []

    async def test_a_left_arrow_over_two_hops(self, brain_api, walsh_brain):
        result = await bql(
            brain_api, 'MATCH (n {name: "John\'s Notes"})<-[:CHILD*2]-(g) RETURN g'
        )

        assert _names(result, "g") == ["Leadership"]


@pytest.fixture
def jump_brain(fake_brain: FakeBrain) -> FakeBrain:
    """Start jumps to M1 and M2; M1 jumps to E1, M2 to E2."""
    ids = {name: fake_brain.seed_thought(name) for name in ["Start", "M1", "M2", "E1", "E2"]}
    for a, b in [("Start", "M1"), ("Start", "M2"), ("M1", "E1"), ("M2", "E2")]:
        fake_brain.seed_link(ids[a], ids[b], relation=3)
    return fake_brain


class TestTraversalCap:
    @pytest.fixture
    def wide_brain(self, fake_brain: FakeBrain) -> FakeBrain:
        root = fake_brain.seed_thought("Root")
        for i in range(3):
            child = fake_brain.seed_thought(f"Child {i}", parent_id=root)
            for j in range(2):
                fake_brain.seed_thought(f"Grandchild {i}.{j}", parent_id=child)
        return fake_brain

    QUERY = 'MATCH (r {name: "Root"})-[:CHILD*1..2]->(m) RETURN m'

    async def test_a_traversal_within_the_cap_is_whole_and_unwarned(self, brain_api, wide_brain):
        result = await bql(brain_api, self.QUERY)

        assert len(result["results"]["m"]) == 9
        assert "warnings" not in result

    async def test_a_traversal_past_the_cap_stops_and_says_so(
        self, brain_api, wide_brain, monkeypatch
    ):
        monkeypatch.setattr(planner, "MAX_TRAVERSAL_VISITS", 5)

        result = await bql(brain_api, self.QUERY)

        assert result["success"] and len(result["results"]["m"]) == 5
        assert result["warnings"] == [
            "The traversal stopped after visiting 5 thoughts, so the result is truncated. "
            "Narrow the MATCH: a shorter *N..M, one relation type instead of -->, or a "
            "starting thought deeper in the tree."
        ]

    async def test_the_cap_counts_every_hop_of_every_pattern_in_a_query(
        self, brain_api, wide_brain, monkeypatch
    ):
        monkeypatch.setattr(planner, "MAX_TRAVERSAL_VISITS", 5)

        result = await bql(
            brain_api,
            'MATCH (a {name: "Root"})-[:CHILD]->(b), (c {name: "Child 0"})-[:CHILD]->(d) '
            'RETURN b, d',
        )

        assert len(result["results"]["b"]) == 3 and len(result["results"]["d"]) == 2
        assert "warnings" not in result  # 3 + 2 visits: exactly within the cap

        monkeypatch.setattr(planner, "MAX_TRAVERSAL_VISITS", 4)
        result = await bql(
            brain_api,
            'MATCH (a {name: "Root"})-[:CHILD]->(b), (c {name: "Child 0"})-[:CHILD]->(d) '
            'RETURN b, d',
        )

        assert len(result["results"]["b"]) == 3 and len(result["results"]["d"]) == 1
        assert "truncated" in result["warnings"][0]


class TestPairedRows:
    async def test_rows_pair_each_hop_and_never_return_to_the_start(
        self, brain_api, jump_brain
    ):
        result = await bql(
            brain_api, 'MATCH (p {name: "Start"})-[:JUMP]->(m)-[:JUMP]->(x) RETURN m, x'
        )

        assert sorted(_names(result, "m")) == ["M1", "M2"]
        assert sorted(_names(result, "x")) == ["E1", "E2"]
        assert sorted(_row_names(result), key=str) == [
            {"m": "M1", "x": "E1"}, {"m": "M2", "x": "E2"}
        ]

    async def test_each_thought_graph_is_read_once(self, brain_api, jump_brain):
        await bql(brain_api, 'MATCH (p {name: "Start"})-[:JUMP]->(m)-[:JUMP]->(x) RETURN x')

        assert len(jump_brain.calls("GET", r"/graph$")) == 3

    async def test_a_named_target_must_be_reached(self, brain_api, jump_brain):
        query = 'MATCH (a {name: "Start"})-[:JUMP]->(b {name: "%s"}) RETURN b'

        assert _names(await bql(brain_api, query % "M1"), "b") == ["M1"]
        assert (await bql(brain_api, query % "E1"))["results"]["b"] == []

    async def test_a_pattern_can_close_on_its_start(self, brain_api, fake_brain):
        ids = {name: fake_brain.seed_thought(name) for name in ["P", "C1", "C2"]}
        fake_brain.seed_link(ids["P"], ids["C1"], relation=1)
        fake_brain.seed_link(ids["P"], ids["C2"], relation=1)
        fake_brain.seed_link(ids["C1"], ids["P"], relation=3)

        result = await bql(
            brain_api, 'MATCH (a {name: "P"})-[:CHILD]->(c)-[:JUMP]->(a) RETURN a, c'
        )

        assert _row_names(result) == [{"a": "P", "c": "C1"}]

    async def test_separate_patterns_pair_every_combination(self, brain_api, jump_brain):
        result = await bql(
            brain_api, 'MATCH (p {name: "Start"})-[:JUMP]->(m), (e {name: "E1"}) RETURN m, e'
        )

        assert sorted(_row_names(result), key=str) == [
            {"m": "M1", "e": "E1"}, {"m": "M2", "e": "E1"}
        ]

    async def test_an_empty_pattern_leaves_a_separate_one_listed(self, brain_api, jump_brain):
        result = await bql(
            brain_api, 'MATCH (p {name: "E1"})-[:CHILD]->(c), (e {name: "Start"}) RETURN c, e'
        )

        assert result["results"]["c"] == []
        assert _names(result, "e") == ["Start"]
        assert result["rows"] == []

    async def test_rows_past_the_limit_are_cut_with_a_warning(
        self, brain_api, jump_brain, monkeypatch
    ):
        monkeypatch.setattr(planner, "MAX_ROWS", 1)

        result = await bql(brain_api, 'MATCH (p {name: "Start"})-[:JUMP]->(m) RETURN m')

        assert len(result["rows"]) == 1
        assert result["warnings"] == ["Only the first 1 rows are returned; narrow the MATCH."]

    async def test_a_match_without_relationships_has_no_rows(self, brain_api, jump_brain):
        result = await bql(brain_api, 'MATCH (p {name: "Start"}) RETURN p')

        assert "rows" not in result


class TestMatchById:
    async def test_inline_id(self, brain_api, walsh_brain):
        john = _id(walsh_brain, "John Walsh")

        result = await bql(brain_api, f'MATCH (n {{id: "{john}"}}) RETURN n')

        assert result["results"]["n"] == [{
            "id": john, "name": "John Walsh",
            "label": "CEO (current, post-acquisition)", "typeId": None,
        }]

    async def test_where_id_or_id(self, brain_api, walsh_brain):
        john, dave = _id(walsh_brain, "John Walsh"), _id(walsh_brain, "Dave Perrett")

        result = await bql(
            brain_api, f'MATCH (n) WHERE n.id = "{john}" OR n.id = "{dave}" RETURN n'
        )

        assert sorted(_names(result, "n")) == ["Dave Perrett", "John Walsh"]

    async def test_a_missing_id_is_an_error(self, brain_api, walsh_brain):
        result = await bql(brain_api, f'MATCH (n {{id: "{MISSING_ID}"}}) RETURN n')

        assert not result["success"]
        assert result["errors"] == [f"No thought has id '{MISSING_ID}' in this brain."]

    async def test_a_malformed_id_is_an_error(self, brain_api, walsh_brain):
        result = await bql(brain_api, 'MATCH (n) WHERE n.id = "abc" RETURN n')

        assert not result["success"]
        assert "'abc' is not a valid UUID" in result["errors"][0]

    async def test_where_confirms_a_thought_matched_by_id(self, brain_api, walsh_brain):
        john = _id(walsh_brain, "John Walsh")
        query = f'MATCH (n {{id: "{john}"}}) WHERE n.name =~ "%s" RETURN n'

        assert _names(await bql(brain_api, query % ".*Walsh"), "n") == ["John Walsh"]
        assert (await bql(brain_api, query % "Dave.*"))["results"]["n"] == []

    async def test_an_id_and_a_different_name_match_nothing(self, brain_api, walsh_brain):
        john = _id(walsh_brain, "John Walsh")

        result = await bql(brain_api, f'MATCH (n {{id: "{john}", name: "Dave"}}) RETURN n')

        assert result["results"]["n"] == []

    async def test_an_id_on_a_traversal_target(self, brain_api, walsh_brain):
        john, notes = _id(walsh_brain, "John Walsh"), _id(walsh_brain, "John's Notes")
        query = 'MATCH (p {name: "Leadership"})-[:CHILD]->(c {id: "%s"}) RETURN c'

        assert _names(await bql(brain_api, query % john), "c") == ["John Walsh"]
        assert (await bql(brain_api, query % notes))["results"]["c"] == []

    async def test_match_by_id_then_create(self, brain_api, walsh_brain):
        lead = _id(walsh_brain, "Leadership")

        result = await bql(
            brain_api, f'MATCH (p {{id: "{lead}"}}) CREATE (p)-[:CHILD]->(n {{name: "Ann"}})'
        )

        assert result["success"]
        new_id = walsh_brain.named("Ann")[0]["id"]
        assert any(ln["thoughtIdA"] == lead and ln["thoughtIdB"] == new_id
                   for ln in walsh_brain.links.values())


class TestOutput:
    async def test_label_is_returned(self, brain_api, walsh_brain):
        by_name = await bql(brain_api, 'MATCH (n {name: "John Walsh"}) RETURN n')
        traversed = await bql(
            brain_api, 'MATCH (p {name: "Leadership"})-[:CHILD]->(c) RETURN c'
        )

        assert by_name["results"]["n"][0]["label"] == "CEO (current, post-acquisition)"
        assert {t["name"]: t["label"] for t in traversed["results"]["c"]}["John Walsh"] == (
            "CEO (current, post-acquisition)"
        )


class TestWritesUseOnlyTheirOwnRelationships:
    async def test_match_create_does_not_rewrite_the_match_relationship(
        self, brain_api, fake_brain: FakeBrain
    ):
        parent = fake_brain.seed_thought("P")
        fake_brain.seed_thought("C", parent_id=parent)

        result = await bql(
            brain_api,
            'MATCH (p {name: "P"})-[:CHILD]->(c {name: "C"}) CREATE (c)-[:JUMP]->(x {name: "X"})',
        )

        assert _writes(result) == [("thought", "C", "X", "JUMP")]

    async def test_match_create_may_read_with_any_arrow(self, brain_api, fake_brain: FakeBrain):
        parent = fake_brain.seed_thought("P")
        fake_brain.seed_thought("C", parent_id=parent)

        result = await bql(
            brain_api,
            'MATCH (c {name: "C"})<-[:CHILD]-(p) CREATE (p)-[:JUMP]->(x {name: "X"})',
        )

        assert _writes(result) == [("thought", "P", "X", "JUMP")]

    async def test_match_merge_does_not_merge_the_match_relationship(
        self, brain_api, fake_brain: FakeBrain
    ):
        parent = fake_brain.seed_thought("P")
        fake_brain.seed_thought("C", parent_id=parent)

        result = await bql(
            brain_api,
            'MATCH (p {name: "P"})-[:CHILD]->(c) MERGE (c)-[:JUMP]->(x {name: "X"})',
        )

        link_entries = [(c["from"], c["to"]) for c in result["created"] if "link" in c["type"]]
        assert link_entries == [("C", "X")]
