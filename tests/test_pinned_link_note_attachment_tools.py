"""Pin today's behaviour of the link, note, attachment and morph tools (fake TheBrain).

Characterization tests — see tests/test_pinned_thought_tools.py for the convention.
"""

from tests.fakes.fake_brain import BRAIN_ID, EVERY_ATTEMPT, HOME_ID, FakeBrain
from thebrain_mcp.tools.attachments import (
    add_file_attachment_tool,
    add_url_attachment_tool,
    delete_attachment_tool,
)
from thebrain_mcp.tools.links import create_link_tool, delete_link_tool, update_link_tool
from thebrain_mcp.tools.morpher import morpher_tool
from thebrain_mcp.tools.notes import append_to_note_tool, create_or_update_note_tool


class TestCreateLink:
    async def test_creates_and_echoes(self, brain_api, fake_brain: FakeBrain):
        a, b = fake_brain.seed_thought("A"), fake_brain.seed_thought("B")

        result = await create_link_tool(brain_api, BRAIN_ID, a, b, 3, name="knows")

        assert result["success"] is True
        assert fake_brain.links[result["link"]["id"]]["name"] == "knows"
        assert result["link"]["relationName"] == "Jump"

    async def test_posting_the_pair_again_answers_the_same_link(
        self, brain_api, fake_brain: FakeBrain
    ):
        a, b = fake_brain.seed_thought("A"), fake_brain.seed_thought("B")

        first = await create_link_tool(brain_api, BRAIN_ID, a, b, 3)
        second = await create_link_tool(brain_api, BRAIN_ID, a, b, 1)

        assert first["link"]["id"] == second["link"]["id"]
        assert len(fake_brain.links) == 1
        assert fake_brain.links[first["link"]["id"]]["relation"] == 1

    async def test_failed_visual_patch_keeps_the_link_id(
        self, brain_api, fake_brain: FakeBrain
    ):
        """D1 fixed for links: the link exists, so the failure carries its id."""
        a, b = fake_brain.seed_thought("A"), fake_brain.seed_thought("B")
        fake_brain.inject(
            "PATCH", r"^/links/", status=502, body="bad gateway", times=EVERY_ATTEMPT
        )

        result = await create_link_tool(brain_api, BRAIN_ID, a, b, 3, color="#123456")

        (lid,) = fake_brain.links
        assert result == {
            "success": False,
            "error": f"Link {lid} was created, but setting its color failed: HTTP 502: "
                     "bad gateway. It exists: do not create it again; update it by id instead.",
            "link": {"id": lid},
            "pending": ["color"],
        }


class TestUpdateLink:
    async def test_patches_fields(self, brain_api, fake_brain: FakeBrain):
        a, b = fake_brain.seed_thought("A"), fake_brain.seed_thought("B")
        lid = fake_brain.seed_link(a, b, relation=3)

        result = await update_link_tool(brain_api, BRAIN_ID, lid, name="mentors", thickness=4)

        assert result == {
            "success": True, "status": "confirmed",
            "message": f"Link {lid} updated successfully",
            "updates": {"name": "mentors", "thickness": 4},
        }
        assert fake_brain.links[lid]["name"] == "mentors"


class TestDeleteLink:
    async def test_deletes(self, brain_api, fake_brain: FakeBrain):
        a, b = fake_brain.seed_thought("A"), fake_brain.seed_thought("B")
        lid = fake_brain.seed_link(a, b, relation=3)

        result = await delete_link_tool(brain_api, BRAIN_ID, lid)

        assert result == {
            "success": True, "status": "confirmed",
            "message": f"Link {lid} deleted successfully",
        }
        assert lid not in fake_brain.links

    async def test_gone_link_is_a_ghost_success(self, brain_api, fake_brain: FakeBrain):
        gone = "33333333-3333-4333-8333-333333333333"

        result = await delete_link_tool(brain_api, BRAIN_ID, gone)

        assert result == {
            "success": True, "status": "confirmed",
            "message": f"Link {gone} deleted successfully (was a stale cached reference)",
        }

    async def test_desktop_link_refusal_is_a_failure(self, brain_api, fake_brain: FakeBrain):
        a, b = fake_brain.seed_thought("A"), fake_brain.seed_thought("B")
        lid = fake_brain.seed_link(a, b, relation=1)
        fake_brain.undeletable_links.add(lid)

        result = await delete_link_tool(brain_api, BRAIN_ID, lid)

        assert result["success"] is False
        assert "desktop" in result["error"]
        assert lid in fake_brain.links

    async def test_read_back_fault_is_not_a_ghost(self, brain_api, fake_brain: FakeBrain):
        """D7 fixed: DELETE refused (400), then the verifying GET hits a 500 —
        the delete is unproven, so it is reported as failed."""
        a, b = fake_brain.seed_thought("A"), fake_brain.seed_thought("B")
        lid = fake_brain.seed_link(a, b, relation=1)
        fake_brain.undeletable_links.add(lid)
        fake_brain.inject("GET", r"^/links/", status=500, times=EVERY_ATTEMPT)

        result = await delete_link_tool(brain_api, BRAIN_ID, lid)

        assert result["success"] is False
        assert "reading it back" in result["error"]
        assert lid in fake_brain.links


class TestNotes:
    async def test_create_then_append(self, brain_api, fake_brain: FakeBrain):
        tid = fake_brain.seed_thought("Noted")

        created = await create_or_update_note_tool(brain_api, BRAIN_ID, tid, "First.")
        appended = await append_to_note_tool(brain_api, BRAIN_ID, tid, "Second.")

        assert created == {
            "success": True, "status": "confirmed",
            "message": f"Note for thought {tid} updated successfully",
            "thoughtId": tid,
        }
        assert appended == {
            "success": True, "status": "confirmed",
            "message": f"Content appended to note for thought {tid}",
            "thoughtId": tid,
        }
        assert fake_brain.notes[tid] == "First.\n\nSecond."  # v2: a paragraph of its own

    async def test_v1_append_has_no_separator(self, brain_api_v1, fake_brain: FakeBrain):
        tid = fake_brain.seed_thought("Noted")

        await create_or_update_note_tool(brain_api_v1, BRAIN_ID, tid, "First.")
        await append_to_note_tool(brain_api_v1, BRAIN_ID, tid, "Second.")

        assert fake_brain.notes[tid] == "First.Second."

    async def test_append_starting_with_a_line_break_adds_no_paragraph(
        self, brain_api, fake_brain: FakeBrain
    ):
        tid = fake_brain.seed_thought("Noted")
        fake_brain.notes[tid] = "First."

        await append_to_note_tool(brain_api, BRAIN_ID, tid, "\nSecond.")

        assert fake_brain.notes[tid] == "First.\nSecond."

    async def test_append_after_lost_answer_is_not_doubled(
        self, brain_api, fake_brain: FakeBrain
    ):
        """D12 fixed: the append whose answer was lost is found in the note, so it
        succeeds and the caller has no reason to retry it."""
        tid = fake_brain.seed_thought("Twice")
        fake_brain.inject("POST", r"/append$", status=504, commit=True)

        first = await append_to_note_tool(brain_api, BRAIN_ID, tid, "Once.")

        assert first["success"] is True
        assert first["status"] == "confirmed"
        assert fake_brain.notes[tid] == "Once."
        assert len(fake_brain.calls("POST", r"/append$")) == 1


class TestAttachments:
    async def test_url_attach_returns_the_attachment_id(
        self, brain_api, fake_brain: FakeBrain
    ):
        """D11 fixed: the new attachment's id is returned."""
        tid = fake_brain.seed_thought("Linked")

        result = await add_url_attachment_tool(brain_api, BRAIN_ID, tid, "https://x.test", "X")

        (aid,) = fake_brain.attachments
        assert result == {
            "success": True, "status": "confirmed",
            "message": f"URL 'https://x.test' attached to thought {tid}",
            "attachment": {"id": aid, "url": "https://x.test", "name": "X", "thoughtId": tid},
        }

    async def test_quirk_v1_same_url_twice_attaches_twice(
        self, brain_api_v1, fake_brain: FakeBrain
    ):
        tid = fake_brain.seed_thought("Linked")

        await add_url_attachment_tool(brain_api_v1, BRAIN_ID, tid, "https://x.test")
        await add_url_attachment_tool(brain_api_v1, BRAIN_ID, tid, "https://x.test")

        assert len(fake_brain.attachments) == 2

    async def test_same_url_twice_answers_the_attachment_it_has(
        self, brain_api, fake_brain: FakeBrain
    ):
        tid = fake_brain.seed_thought("Linked")

        first = await add_url_attachment_tool(brain_api, BRAIN_ID, tid, "https://x.test/p")
        again = await add_url_attachment_tool(brain_api, BRAIN_ID, tid, "https://X.TEST/p")

        (aid,) = fake_brain.attachments
        assert first["attachment"]["id"] == again["attachment"]["id"] == aid
        assert "alreadyAttached" not in first
        assert again["alreadyAttached"] is True
        assert again["status"] == "confirmed"

    async def test_file_attach_and_delete(self, brain_api, fake_brain: FakeBrain, tmp_path):
        tid = fake_brain.seed_thought("Filed")
        doc = tmp_path / "doc.txt"
        doc.write_text("hello")

        added = await add_file_attachment_tool(brain_api, BRAIN_ID, tid, str(doc))
        (aid,) = fake_brain.attachments
        deleted = await delete_attachment_tool(brain_api, BRAIN_ID, aid)

        assert added["attachment"] == {
            "id": aid, "fileName": "doc.txt", "filePath": str(doc), "size": 5, "thoughtId": tid,
        }
        assert added["status"] == "confirmed"
        assert deleted == {
            "success": True, "status": "confirmed",
            "message": f"Attachment {aid} deleted successfully",
        }
        assert fake_brain.attachments == {}


class TestMorph:
    async def test_reparent_moves_the_child_link(self, brain_api, fake_brain: FakeBrain):
        old = fake_brain.seed_thought("Old parent", parent_id=HOME_ID)
        new = fake_brain.seed_thought("New parent", parent_id=HOME_ID)
        tid = fake_brain.seed_thought("Mover", parent_id=old)

        result = await morpher_tool(brain_api, BRAIN_ID, tid, new_parent_id=new)

        assert result["success"] is True
        parents = {ln["thoughtIdA"] for ln in fake_brain.links.values()
                   if ln["thoughtIdB"] == tid and ln["relation"] == 1}
        assert parents == {new}

    async def test_undeletable_parent_link_aborts_and_restores(
        self, brain_api, fake_brain: FakeBrain
    ):
        old = fake_brain.seed_thought("Desktop parent")
        new = fake_brain.seed_thought("Target")
        tid = fake_brain.seed_thought("Pinned")
        lid = fake_brain.seed_link(old, tid, relation=1)
        fake_brain.undeletable_links.add(lid)

        result = await morpher_tool(brain_api, BRAIN_ID, tid, new_parent_id=new)

        assert result["success"] is False
        assert result["error"].startswith("Reparent aborted")
        assert {ln["thoughtIdA"] for ln in fake_brain.links.values()
                if ln["thoughtIdB"] == tid} == {old}
