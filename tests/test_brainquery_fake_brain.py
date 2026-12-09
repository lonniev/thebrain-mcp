"""BrainQuery end to end: the real client over the fake TheBrain.

These run the brain_query pipeline (parse, plan, the real TheBrainAPI) against
tests.fakes.fake_brain, which honours ``includeSiblings`` and
``onlySearchThoughtNames`` the way api.bra.in does, so they see what a mocked
``get_thought_graph`` cannot.
"""

from urllib.parse import parse_qs, urlparse

import pytest

from tests.fakes.fake_brain import FakeBrain
from tests.test_pinned_composite_tools import bql


def _names(result: dict, var: str) -> list[str]:
    return [t["name"] for t in result["results"][var]]


def _search_params(fake_brain: FakeBrain) -> list[dict[str, list[str]]]:
    return [parse_qs(urlparse(str(r.url)).query) for r in fake_brain.calls("GET", r"^/search/")]


@pytest.fixture
def walsh_brain(fake_brain: FakeBrain) -> FakeBrain:
    """Leadership has three people; one more thought only mentions Walsh in its label."""
    lead = fake_brain.seed_thought("Leadership")
    fake_brain.seed_thought("John Walsh", parent_id=lead, label="CEO (current, post-acquisition)")
    fake_brain.seed_thought("Mary Walsh-Ng", parent_id=lead)
    fake_brain.seed_thought("Dave Perrett", parent_id=lead)
    fake_brain.seed_thought("Graphable", label="Walsh's company")
    return fake_brain


class TestSearchOperators:
    async def test_contains_searches_names_only(self, brain_api, walsh_brain):
        result = await bql(brain_api, 'MATCH (n) WHERE n.name CONTAINS "Walsh" RETURN n')

        assert sorted(_names(result, "n")) == ["John Walsh", "Mary Walsh-Ng"]
        assert _search_params(walsh_brain)[0]["onlySearchThoughtNames"] == ["false"]


class TestRegexOperator:
    async def test_a_regex_pattern_is_searched_literally(self, brain_api, walsh_brain):
        result = await bql(brain_api, 'MATCH (n) WHERE n.name =~ ".*Walsh" RETURN n')

        assert result["results"]["n"] == []

    async def test_a_plain_word_is_a_fuzzy_lookup_with_content_hits(self, brain_api, walsh_brain):
        result = await bql(brain_api, 'MATCH (n) WHERE n.name =~ "Walsh" RETURN n')

        assert "Graphable" in _names(result, "n")


class TestTraversal:
    async def test_sibling_traversal_finds_nothing(self, brain_api, walsh_brain):
        result = await bql(brain_api, 'MATCH (p {name: "John Walsh"})-[:SIBLING]->(s) RETURN s')

        assert result["results"]["s"] == []

    async def test_two_jump_hops_come_back_to_the_start(self, brain_api, fake_brain: FakeBrain):
        start = fake_brain.seed_thought("Start")
        mid = fake_brain.seed_thought("Mid")
        end = fake_brain.seed_thought("End")
        fake_brain.seed_link(start, mid, relation=3)
        fake_brain.seed_link(mid, end, relation=3)

        result = await bql(
            brain_api, 'MATCH (p {name: "Start"})-[:JUMP]->(m)-[:JUMP]->(x) RETURN m, x'
        )

        assert _names(result, "m") == ["Mid"]
        assert sorted(_names(result, "x")) == ["End", "Start"]
        assert "rows" not in result

    async def test_a_named_target_is_returned_without_checking_the_link(
        self, brain_api, fake_brain: FakeBrain
    ):
        fake_brain.seed_thought("A")
        fake_brain.seed_thought("B")

        result = await bql(brain_api, 'MATCH (a {name: "A"})-[:CHILD]->(b {name: "B"}) RETURN b')

        assert _names(result, "b") == ["B"]


class TestOutput:
    async def test_label_is_not_returned(self, brain_api, walsh_brain):
        result = await bql(brain_api, 'MATCH (n {name: "John Walsh"}) RETURN n')

        assert result["results"]["n"][0]["label"] is None


class TestMatchCreate:
    async def test_the_match_relationship_is_written_again(self, brain_api, fake_brain: FakeBrain):
        parent = fake_brain.seed_thought("P")
        fake_brain.seed_thought("C", parent_id=parent)

        result = await bql(
            brain_api,
            'MATCH (p {name: "P"})-[:CHILD]->(c {name: "C"}) CREATE (c)-[:JUMP]->(x {name: "X"})',
        )

        links = [(c["from"], c["to"], c["relation"]) for c in result["created"] if c["type"] == "link"]
        assert ("P", "C", "CHILD") in links
