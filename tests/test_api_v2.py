"""API v2: the client speaks v2 by default, and keeps v1's outputs where they differ.

Behaviour is checked against the fake TheBrain, which answers both versions
(v1 at the unversioned paths, v2 under /v2/) as docs-v2.json describes them.
"""

import json

import httpx
import pytest

from tests.fakes.fake_brain import BRAIN_ID, HOME_ID, MOVED_LINK, FakeBrain
from thebrain_mcp.api.client import TheBrainAPI
from thebrain_mcp.api.errors import TheBrainHTTPError
from thebrain_mcp.brainquery import execute, parse
from thebrain_mcp.tools.attachments import add_url_attachment_tool
from thebrain_mcp.tools.links import get_link_tool
from thebrain_mcp.tools.morpher import morpher_tool
from thebrain_mcp.tools.thoughts import create_thought_tool, get_thought_tool, update_thought_tool


class TestVersionedPaths:
    async def test_v2_is_the_default_and_v1_stays_unprefixed(
        self, brain_api, brain_api_v1, fake_brain: FakeBrain
    ):
        await brain_api.get_thought(BRAIN_ID, HOME_ID)
        await brain_api_v1.get_thought(BRAIN_ID, HOME_ID)

        paths = [r.url.path for r in fake_brain.requests]
        assert paths == [f"/v2/thoughts/{BRAIN_ID}/{HOME_ID}", f"/thoughts/{BRAIN_ID}/{HOME_ID}"]

    async def test_messages_name_the_unversioned_endpoint(
        self, brain_api, fake_brain: FakeBrain
    ):
        fake_brain.inject("GET", r"^/thoughts/", status=400, body="nope")

        with pytest.raises(TheBrainHTTPError) as caught:
            await brain_api.get_thought(BRAIN_ID, HOME_ID)

        assert caught.value.endpoint == f"/thoughts/{BRAIN_ID}/{HOME_ID}"
        assert "/v2/" not in str(caught.value)


class TestCompatibleReads:
    async def test_times_read_the_same_in_both_versions(
        self, brain_api, brain_api_v1, fake_brain: FakeBrain
    ):
        v2 = await brain_api.get_thought(BRAIN_ID, HOME_ID)
        v1 = await brain_api_v1.get_thought(BRAIN_ID, HOME_ID)

        assert v2.creation_date_time == v1.creation_date_time
        assert v2.creation_date_time.tzinfo is None

    async def test_tool_output_times_keep_v1_form(
        self, brain_api, brain_api_v1, fake_brain: FakeBrain
    ):
        v2 = await get_thought_tool(brain_api, BRAIN_ID, HOME_ID)
        v1 = await get_thought_tool(brain_api_v1, BRAIN_ID, HOME_ID)

        assert v2 == v1

    async def test_link_thickness_reads_in_each_versions_units(
        self, brain_api, brain_api_v1, fake_brain: FakeBrain
    ):
        """Flagged: v2 reads thickness in pixels (null: default); v1 in hundredths (-1)."""
        thick = fake_brain.seed_link(HOME_ID, fake_brain.seed_thought("A"), relation=3)
        plain = fake_brain.seed_link(HOME_ID, fake_brain.seed_thought("B"), relation=3)
        await brain_api.update_link(BRAIN_ID, thick, {"thickness": 4.5})

        v2 = [(await get_link_tool(brain_api, BRAIN_ID, lid))["link"]["thickness"]
              for lid in (thick, plain)]
        v1 = [(await get_link_tool(brain_api_v1, BRAIN_ID, lid))["link"]["thickness"]
              for lid in (thick, plain)]

        assert v2 == [4.5, None]
        assert v1 == [450, -1]


class TestCreates:
    async def test_a_create_naming_no_access_type_stays_private(
        self, brain_api, fake_brain: FakeBrain
    ):
        bare = await brain_api.client.post(
            brain_api.path(f"/thoughts/{BRAIN_ID}"), json={"name": "Bare"}
        )
        created = await brain_api.create_thought(BRAIN_ID, {"name": "Kept"})

        assert fake_brain.thoughts[bare.json()["id"]]["acType"] == 0  # v2's own default
        assert fake_brain.thoughts[created["id"]]["acType"] == 1  # v1's default, sent

    async def test_a_name_over_1024_characters_is_refused(
        self, brain_api, fake_brain: FakeBrain
    ):
        """Flagged: v1 accepted (and shortened) it; v2 answers 400 and nothing is created."""
        result = await create_thought_tool(brain_api, BRAIN_ID, "x" * 1025)

        assert result["success"] is False
        assert "400" in result["error"]
        assert fake_brain.named("x" * 1025) == []


class TestPatches:
    async def test_v2_refuses_a_patch_with_a_path_it_cannot_patch(
        self, brain_api, brain_api_v1, fake_brain: FakeBrain
    ):
        tid = fake_brain.seed_thought("Old")

        with pytest.raises(TheBrainHTTPError) as caught:
            await brain_api.update_thought(BRAIN_ID, tid, {"name": "New", "bogus": 1})
        assert caught.value.status == 400
        assert fake_brain.thoughts[tid]["name"] == "Old"

        await brain_api_v1.update_thought(BRAIN_ID, tid, {"name": "New", "bogus": 1})
        assert fake_brain.thoughts[tid]["name"] == "New"  # v1 applies what it can


class TestUrlAttachments:
    async def test_a_409_that_is_not_a_duplicate_url_is_an_error(
        self, brain_api, fake_brain: FakeBrain
    ):
        tid = fake_brain.seed_thought("Full")
        fake_brain.inject("POST", r"/url$", status=409,
                          body=json.dumps({"error": "CloudCapacityExceeded"}))

        result = await add_url_attachment_tool(brain_api, BRAIN_ID, tid, "https://x.test")

        assert result["success"] is False
        assert "409" in result["error"]
        assert fake_brain.attachments == {}


class TestOnePatchMove:
    async def test_a_single_parent_link_is_moved_in_place(
        self, brain_api, fake_brain: FakeBrain
    ):
        old, new = fake_brain.seed_thought("Old"), fake_brain.seed_thought("New")
        tid = fake_brain.seed_thought("Child")
        lid = fake_brain.seed_link(old, tid, relation=1)

        result = await morpher_tool(brain_api, BRAIN_ID, tid, new_parent_id=new, confirm=True)

        assert result["success"] is True
        assert result["status"] == "confirmed"
        assert result["reparent"] == {
            "old_parents": [{"id": old, "name": "Old"}], "new_parent_id": new,
            "deleted_links": [], "created_link_id": None, "moved_link_id": lid,
        }
        assert list(fake_brain.links) == [lid]
        assert fake_brain.links[lid]["thoughtIdA"] == new
        assert result["confirmation"]["reparent"]["confirmed"] is True
        assert fake_brain.modifications[-1]["modType"] == MOVED_LINK
        assert fake_brain.calls("DELETE", r"^/links/") == []

    async def test_a_refused_move_falls_back_to_replacing_the_link(
        self, brain_api, fake_brain: FakeBrain
    ):
        old, new = fake_brain.seed_thought("Old"), fake_brain.seed_thought("New")
        tid = fake_brain.seed_thought("Child")
        lid = fake_brain.seed_link(old, tid, relation=1)
        fake_brain.inject("PATCH", r"^/links/", status=400)

        result = await update_thought_tool(brain_api, BRAIN_ID, tid, new_parent_id=new)

        assert result["success"] is True
        assert result["reparent"]["deleted_links"] == [lid]
        assert result["reparent"]["moved_link_id"] is None
        (link,) = fake_brain.links.values()
        assert (link["thoughtIdA"], link["thoughtIdB"], link["relation"]) == (new, tid, 1)

    async def test_two_parents_are_replaced_by_one(self, brain_api, fake_brain: FakeBrain):
        p1, p2, new = (fake_brain.seed_thought(n) for n in ("P1", "P2", "New"))
        tid = fake_brain.seed_thought("Child", parent_id=p1)
        fake_brain.seed_link(p2, tid, relation=1)

        result = await morpher_tool(brain_api, BRAIN_ID, tid, new_parent_id=new)

        assert result["success"] is True
        assert len(result["reparent"]["deleted_links"]) == 2
        assert fake_brain.calls("PATCH", r"^/links/") == []
        (link,) = fake_brain.links.values()
        assert link["thoughtIdA"] == new


class TestTypeLinkRetype:
    """A PATCH retype TheBrain refuses (#187) is retried as a relation-2 type link."""

    @pytest.fixture
    def refused(self, fake_brain: FakeBrain) -> tuple[str, str]:
        tid = fake_brain.seed_thought("Ada")
        type_id = fake_brain.seed_thought("Person", kind=2)
        fake_brain.refuse_retype.add(tid)
        return tid, type_id

    def _type_links(self, fake_brain: FakeBrain, tid: str, type_id: str) -> list[httpx.Request]:
        return [r for r in fake_brain.calls("POST", r"^/links/")
                if json.loads(r.content) == {"thoughtIdA": tid, "thoughtIdB": type_id,
                                             "relation": 2}]

    async def test_morpher(self, brain_api, fake_brain: FakeBrain, refused):
        tid, type_id = refused

        result = await morpher_tool(brain_api, BRAIN_ID, tid, new_type_id=type_id)

        assert result["success"] is True
        assert result["status"] == "confirmed"
        assert result["retype"] == {"old_type_id": None, "new_type_id": type_id,
                                    "persisted": True, "via": "type_link"}
        assert fake_brain.thoughts[tid]["typeId"] == type_id
        assert len(self._type_links(fake_brain, tid, type_id)) == 1

    async def test_update_thought(self, brain_api, fake_brain: FakeBrain, refused):
        tid, type_id = refused

        result = await update_thought_tool(brain_api, BRAIN_ID, tid, name="Ada L", type_id=type_id)

        assert result["success"] is True
        assert result["status"] == "confirmed"
        assert result["typeChangePersisted"] is True
        assert result["typeChangeVia"] == "type_link"
        assert fake_brain.thoughts[tid]["typeId"] == type_id

    async def test_brainquery_set(self, brain_api, fake_brain: FakeBrain, refused):
        tid, type_id = refused

        result = await execute(
            brain_api, BRAIN_ID, parse('MATCH (p {name: "Ada"}) SET p:Person RETURN p')
        )

        (entry,) = result.created
        assert entry["typeChangePersisted"] is True
        assert entry["typeChangeVia"] == "type_link"
        assert entry["status"] == "confirmed"
        assert result.errors == []
        assert fake_brain.thoughts[tid]["typeId"] == type_id

    async def test_a_retype_the_patch_applies_sends_no_type_link(
        self, brain_api, fake_brain: FakeBrain
    ):
        tid = fake_brain.seed_thought("Ada")
        type_id = fake_brain.seed_thought("Person", kind=2)

        result = await morpher_tool(brain_api, BRAIN_ID, tid, new_type_id=type_id)

        assert "via" not in result["retype"]
        assert self._type_links(fake_brain, tid, type_id) == []


def test_the_version_is_checked():
    with pytest.raises(ValueError, match="Unknown TheBrain API version 'v3'"):
        TheBrainAPI("k", api_version="v3")  # type: ignore[arg-type]
