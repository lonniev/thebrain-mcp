"""Make an AsyncMock TheBrainAPI read back what it was asked to write."""

from typing import Any
from unittest.mock import AsyncMock

from thebrain_mcp.api.models import Thought


def reads_back_updates(api: AsyncMock) -> None:
    """Have ``api.get_thought`` show what ``api.update_thought`` wrote, as TheBrain's reads by id do."""
    patched: dict[str, dict[str, Any]] = {}

    async def update_thought(brain_id: str, thought_id: str, updates: dict[str, Any]) -> dict:
        patched.setdefault(thought_id, {}).update(updates)
        return {}

    async def get_thought(brain_id: str, thought_id: str) -> Thought:
        fields = {"name": thought_id, **patched.get(thought_id, {})}
        return Thought.model_validate(
            {"id": thought_id, "brainId": brain_id, "kind": 1, "acType": 0, **fields}
        )

    api.update_thought = AsyncMock(side_effect=update_thought)
    api.get_thought = AsyncMock(side_effect=get_thought)
