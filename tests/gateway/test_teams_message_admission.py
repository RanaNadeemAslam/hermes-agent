"""Local Teams admission replay; no live sender or message post is involved."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.gateway import test_teams as teams_tests


@pytest.mark.anyio
@pytest.mark.parametrize(
    "conversation_type,kwargs,dispatched,marker",
    [
        ("groupChat", {"text": "private-body work on the ticket"}, False, "without a bot mention"),
        ("groupChat", {"text": "<at>Alice</at> private-body", "mentioned_id": "29:alice"}, False, "without a bot mention"),
        ("groupChat", {"text": "<at>Bot</at> private-body", "mentioned_id": "28:bot-id"}, True, "Passed mention gate"),
        ("groupChat", {"text": "private-body", "reply_to_id": "bot-msg-1"}, True, "Passed mention gate"),
        ("personal", {"text": "private-body"}, True, "Passed mention gate"),
    ],
)
async def test_gate_decision_is_traceable_without_logging_body(caplog, conversation_type, kwargs, dispatched, marker):
    helper = teams_tests.TestTeamsRequireMention()
    adapter = helper._make_adapter(require_mention=True)
    adapter._sent_ids.append("bot-msg-1")
    adapter._cache_attachment = AsyncMock(return_value=None)
    ctx = MagicMock()
    ctx.activity = helper._activity(conversation_type, **kwargs)
    caplog.set_level("INFO", logger=teams_tests.TeamsAdapter.__module__)

    await adapter._on_message(ctx)

    assert adapter.handle_message.await_count == int(dispatched)
    assert adapter._cache_attachment.await_count == int(dispatched)
    assert marker in caplog.text
    assert ctx.activity.id in caplog.text
    assert ctx.activity.conversation.id in caplog.text
    assert "private-body" not in caplog.text
    if dispatched:
        assert "Forwarding inbound message" in caplog.text


@pytest.mark.anyio
async def test_duplicate_is_logged_not_forwarded_twice(caplog):
    helper = teams_tests.TestTeamsRequireMention()
    adapter = helper._make_adapter(require_mention=True)
    adapter._cache_attachment = AsyncMock(return_value=None)
    ctx = MagicMock()
    ctx.activity = helper._activity("personal", text="private-body")
    caplog.set_level("INFO", logger=teams_tests.TeamsAdapter.__module__)
    await adapter._on_message(ctx)
    await adapter._on_message(ctx)
    assert adapter.handle_message.await_count == 1
    assert "Dropping duplicate inbound message" in caplog.text
    assert "private-body" not in caplog.text
