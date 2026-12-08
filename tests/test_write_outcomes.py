"""Write tools report ``status``: "confirmed" once a read by id shows the
write, "accepted_pending" when TheBrain accepted it but no read showed it
within the polling budget (fake TheBrain)."""

from tests.fakes.fake_brain import BRAIN_ID, EVERY_ATTEMPT, HOME_ID, FakeBrain
from thebrain_mcp.brainquery import execute, parse
from thebrain_mcp.tools.attachments import add_url_attachment_tool, delete_attachment_tool
from thebrain_mcp.tools.links import create_link_tool, delete_link_tool
from thebrain_mcp.tools.morpher import morpher_tool
from thebrain_mcp.tools.notes import append_to_note_tool
from thebrain_mcp.tools.outcome import POLL_DELAYS
from thebrain_mcp.tools.thoughts import (
    create_thought_tool,
    delete_thought_tool,
    update_thought_tool,
)

# Every read of a thought, link, note or attachment by id fails, on every retry.
READS_BY_ID = r"^/(thoughts/[^/]+/[^/]+|links/[^/]+/[^/]+|notes/.*|attachments/.*/metadata)$"
READ_BACKS = 1 + len(POLL_DELAYS)


def _fail_reads(fake_brain: FakeBrain, path: str = READS_BY_ID) -> None:
    fake_brain.inject("GET", path, status=503, times=READ_BACKS * EVERY_ATTEMPT)


class TestPolling:
    async def test_a_write_that_shows_late_is_confirmed(self, brain_api, fake_brain: FakeBrain):
        tid = fake_brain.seed_thought("Slow")
        fake_brain.inject("GET", rf"^/thoughts/{BRAIN_ID}/{tid}$", status=404)

        result = await update_thought_tool(brain_api, BRAIN_ID, tid, name="Quick")

        assert result["status"] == "confirmed"
        assert fake_brain.slept == [POLL_DELAYS[0]]

    async def test_a_write_never_read_back_is_accepted_pending(
        self, brain_api, fake_brain: FakeBrain
    ):
        tid = fake_brain.seed_thought("Hidden")
        _fail_reads(fake_brain, rf"^/thoughts/{BRAIN_ID}/{tid}$")

        result = await update_thought_tool(brain_api, BRAIN_ID, tid, label="Note")

        assert result["success"] is True
        assert result["status"] == "accepted_pending"
        assert fake_brain.thoughts[tid]["label"] == "Note"
        assert len(fake_brain.calls("GET", rf"^/thoughts/{BRAIN_ID}/{tid}$")) == (
            READ_BACKS * EVERY_ATTEMPT
        )

    async def test_a_refused_retype_fails_without_a_status(
        self, brain_api, fake_brain: FakeBrain
    ):
        """v1 answers 200 to a retype it silently drops (#187): that is a failure, not pending."""
        tid = fake_brain.seed_thought("Visible")
        fake_brain.refuse_retype.add(tid)
        fake_brain.refuse_type_link.add(tid)
        type_id = fake_brain.seed_thought("Person", kind=2)

        result = await update_thought_tool(brain_api, BRAIN_ID, tid, name="Seen", type_id=type_id)

        assert result["success"] is False
        assert "status" not in result
        assert fake_brain.thoughts[tid]["name"] == "Seen"

    async def test_a_retype_that_cannot_be_read_back_is_an_error(
        self, brain_api, fake_brain: FakeBrain
    ):
        tid = fake_brain.seed_thought("Unread")
        type_id = fake_brain.seed_thought("Person", kind=2)
        _fail_reads(fake_brain, rf"^/thoughts/{BRAIN_ID}/{tid}$")

        result = await update_thought_tool(brain_api, BRAIN_ID, tid, type_id=type_id)

        assert result == {
            "success": False,
            "error": f"Could not read thought {tid} back to check its type change.",
        }


class TestThoughts:
    async def test_create_is_confirmed(self, brain_api, fake_brain: FakeBrain):
        result = await create_thought_tool(
            brain_api, BRAIN_ID, "Fresh", source_thought_id=HOME_ID, relation=1,
            foreground_color="#ABCDEF",
        )

        assert result["status"] == "confirmed"
        assert fake_brain.thoughts[result["thought"]["id"]]["foregroundColor"] == "#ABCDEF"

    async def test_create_unread_is_accepted_pending(self, brain_api, fake_brain: FakeBrain):
        _fail_reads(fake_brain)

        result = await create_thought_tool(brain_api, BRAIN_ID, "Fresh")

        assert result["success"] is True
        assert result["status"] == "accepted_pending"
        assert result["thought"]["id"] in fake_brain.thoughts

    async def test_delete_is_confirmed_once_the_read_answers_404(
        self, brain_api, fake_brain: FakeBrain
    ):
        tid = fake_brain.seed_thought("Doomed")

        result = await delete_thought_tool(brain_api, BRAIN_ID, tid)

        assert result["status"] == "confirmed"

    async def test_delete_unread_is_accepted_pending(self, brain_api, fake_brain: FakeBrain):
        tid = fake_brain.seed_thought("Doomed")
        _fail_reads(fake_brain)

        result = await delete_thought_tool(brain_api, BRAIN_ID, tid)

        assert result["success"] is True
        assert result["status"] == "accepted_pending"

    async def test_reparent_is_confirmed(self, brain_api, fake_brain: FakeBrain):
        old = fake_brain.seed_thought("Old", parent_id=HOME_ID)
        new = fake_brain.seed_thought("New", parent_id=HOME_ID)
        tid = fake_brain.seed_thought("Mover", parent_id=old)

        via_update = await update_thought_tool(brain_api, BRAIN_ID, tid, new_parent_id=new)
        via_morph = await morpher_tool(brain_api, BRAIN_ID, tid, new_parent_id=old)

        assert via_update["status"] == "confirmed"
        assert via_morph["status"] == "confirmed"

    async def test_reparent_unread_is_accepted_pending(self, brain_api, fake_brain: FakeBrain):
        old = fake_brain.seed_thought("Old", parent_id=HOME_ID)
        new = fake_brain.seed_thought("New", parent_id=HOME_ID)
        tid = fake_brain.seed_thought("Mover", parent_id=old)
        _fail_reads(fake_brain, r"^/links/[^/]+/[^/]+$")

        result = await morpher_tool(brain_api, BRAIN_ID, tid, new_parent_id=new)

        assert result["success"] is True
        assert result["status"] == "accepted_pending"


class TestLinks:
    async def test_create_is_confirmed(self, brain_api, fake_brain: FakeBrain):
        a, b = fake_brain.seed_thought("A"), fake_brain.seed_thought("B")

        result = await create_link_tool(brain_api, BRAIN_ID, a, b, 3, name="knows", thickness=2)

        assert result["status"] == "confirmed"

    async def test_create_unread_is_accepted_pending(self, brain_api, fake_brain: FakeBrain):
        a, b = fake_brain.seed_thought("A"), fake_brain.seed_thought("B")
        _fail_reads(fake_brain)

        result = await create_link_tool(brain_api, BRAIN_ID, a, b, 3)

        assert result["status"] == "accepted_pending"

    async def test_delete_unread_is_accepted_pending(self, brain_api, fake_brain: FakeBrain):
        a, b = fake_brain.seed_thought("A"), fake_brain.seed_thought("B")
        lid = fake_brain.seed_link(a, b, relation=3)
        _fail_reads(fake_brain)

        result = await delete_link_tool(brain_api, BRAIN_ID, lid)

        assert result["success"] is True
        assert result["status"] == "accepted_pending"


class TestNotes:
    async def test_append_unread_is_accepted_pending(self, brain_api, fake_brain: FakeBrain):
        tid = fake_brain.seed_thought("Noted")
        # The read before the append fails too; the append still goes ahead.
        fake_brain.inject("GET", r"^/notes/", status=503, times=(1 + READ_BACKS) * EVERY_ATTEMPT)

        result = await append_to_note_tool(brain_api, BRAIN_ID, tid, "More.")

        assert result["success"] is True
        assert result["status"] == "accepted_pending"


class TestAttachments:
    async def test_an_answer_without_an_id_is_matched_by_url(
        self, brain_api, fake_brain: FakeBrain
    ):
        """TheBrain documents no body for an attach answer; the id is then looked up."""
        tid = fake_brain.seed_thought("Linked")
        fake_brain.attach_answers_with_id = False

        result = await add_url_attachment_tool(brain_api, BRAIN_ID, tid, "https://x.test")

        (aid,) = fake_brain.attachments
        assert result["status"] == "confirmed"
        assert result["attachment"]["id"] == aid

    async def test_without_an_id_the_newest_matching_attachment_is_chosen(
        self, brain_api, fake_brain: FakeBrain
    ):
        tid = fake_brain.seed_thought("Linked")
        fake_brain.attach_answers_with_id = False

        await add_url_attachment_tool(brain_api, BRAIN_ID, tid, "https://x.test")
        fake_brain.advance(1)
        second = await add_url_attachment_tool(brain_api, BRAIN_ID, tid, "https://x.test")

        newest = max(fake_brain.attachments.values(), key=lambda a: a["creationDateTime"])
        assert second["attachment"]["id"] == newest["id"]

    async def test_an_unlisted_attachment_is_accepted_pending(
        self, brain_api, fake_brain: FakeBrain
    ):
        tid = fake_brain.seed_thought("Linked")
        fake_brain.attach_answers_with_id = False
        _fail_reads(fake_brain, r"/attachments$")

        result = await add_url_attachment_tool(brain_api, BRAIN_ID, tid, "https://x.test")

        assert result["status"] == "accepted_pending"
        assert result["attachment"]["id"] is None

    async def test_delete_unread_is_accepted_pending(self, brain_api, fake_brain: FakeBrain):
        tid = fake_brain.seed_thought("Linked")
        added = await add_url_attachment_tool(brain_api, BRAIN_ID, tid, "https://x.test")
        _fail_reads(fake_brain)

        result = await delete_attachment_tool(brain_api, BRAIN_ID, added["attachment"]["id"])

        assert result["success"] is True
        assert result["status"] == "accepted_pending"


class TestBrainQuerySet:
    async def test_set_is_confirmed(self, brain_api, fake_brain: FakeBrain):
        fake_brain.seed_thought("Ada")

        result = await execute(
            brain_api, BRAIN_ID, parse('MATCH (p {name: "Ada"}) SET p.label = "Countess" RETURN p')
        )

        (entry,) = result.created
        assert entry["status"] == "confirmed"

    async def test_a_refused_retype_is_reported(self, brain_api, fake_brain: FakeBrain):
        """D5 fixed: SET p:Type used to report a retype TheBrain silently dropped."""
        tid = fake_brain.seed_thought("Ada")
        fake_brain.seed_thought("Person", kind=2)
        fake_brain.refuse_retype.add(tid)
        fake_brain.refuse_type_link.add(tid)

        result = await execute(
            brain_api, BRAIN_ID, parse('MATCH (p {name: "Ada"}) SET p:Person RETURN p')
        )

        (entry,) = result.created
        assert entry["typeChangePersisted"] is False
        assert entry["status"] == "accepted_pending"
        assert entry["updates"] == {}
        assert result.errors == [
            f"Type change for thought {tid} did not persist: TheBrain accepted the "
            f"request to set type {fake_brain.named('Person')[0]['id']!r} but did not apply it, "
            "nor did a type link set it."
        ]
        assert result.results["p"][0].type_id is None
        assert fake_brain.thoughts[tid]["typeId"] is None
