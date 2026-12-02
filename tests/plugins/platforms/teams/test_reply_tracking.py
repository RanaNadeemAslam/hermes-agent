"""Bot send → inbound admission contracts for quoted and durable Teams replies."""

import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import PlatformConfig
from tests.gateway._plugin_adapter_loader import load_plugin_adapter

teams = load_plugin_adapter("teams")


@pytest.fixture
def make_adapter(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "owner"))
    monkeypatch.setattr(teams, "_get_scoped_secret", lambda key, default="": default)

    def make(**extra):
        adapter = teams.TeamsAdapter(PlatformConfig(enabled=True, extra={
            "client_id": "bot", "client_secret": "test-only", "tenant_id": "tenant",
            "require_mention": True, **extra,
        }))
        adapter._app = NS(id=extra.get("client_id", "bot"),
                          send=AsyncMock(return_value=NS(id="sent-1")),
                          reply=AsyncMock(return_value=NS(id="sent-1")),
                          activity_sender=NS(send=AsyncMock(return_value=NS(id="sent-1"))))
        adapter.handle_message = AsyncMock()
        adapter.set_authorization_check(lambda *args, **kwargs: True)
        return adapter

    return make


def incoming(kind="native", target="sent-1", *, chat="chat", tenant="tenant", text="follow up", **changes):
    attachments = []
    if kind in {"attachment", "object"}:
        content = {"messageId": target, "sender": {"id": "28:bot"}}
        attachments = [NS(content_type="messageReference", content=json.dumps(content) if kind == "attachment" else content,
                          content_url="https://invalid.example/metadata")]
    if kind == "quote":
        text = f'<quoted messageId="{target}"/> {text}'
    activity = NS(id="incoming", from_=NS(id="human", aad_object_id="human", name=""),
                  recipient=NS(id="28:bot"), conversation=NS(id=chat, tenant_id=tenant, conversation_type="groupChat"),
                  text=text, entities=[], attachments=attachments, reply_to_id=target if kind == "native" else None)
    activity.__dict__.update(changes)
    return NS(activity=activity, conversation_ref=NS(id=chat))


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,lifecycle", [
    ("attachment", "warm"), ("quote", "warm"), ("native", "recreated"), ("native", "evicted"),
    ("native", "warm"), ("object", "warm"), ("attachment", "recreated"), ("quote", "evicted"),
    ("attachment", "evicted"), ("quote", "recreated"), ("object", "recreated"), ("object", "evicted"),
])
async def test_sent_reply_survives_representation_and_lifecycle(make_adapter, kind, lifecycle):
    adapter = make_adapter()
    assert (await adapter.send("chat", "bot answer")).success
    if lifecycle == "recreated":
        adapter = make_adapter()
    elif lifecycle == "evicted":
        for i in range(501):
            adapter._app.send.return_value = NS(id=f"later-{i}")
            assert (await adapter.send("chat", "later answer")).success
    adapter._fetch_attachment_bytes = AsyncMock(side_effect=AssertionError("reference metadata must not download"))
    await adapter._on_message(incoming(kind))
    adapter.handle_message.assert_awaited_once()
    adapter._fetch_attachment_bytes.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["unknown", "human", "other-bot", "chat", "tenant", "bot", "profile",
                                      "forged-author", "malformed", "conflict", "duplicate-attribute",
                                      "oversized", "other-mention", "ordinary", "missing-tenant", "duplicate-json"])
async def test_reference_cannot_widen_admission(make_adapter, monkeypatch, tmp_path, case):
    adapter = make_adapter()
    assert (await adapter.send("chat", "answer")).success
    contexts = {
        "unknown": lambda: incoming(target="unknown"),
        "human": lambda: incoming(target="human"),
        "other-bot": lambda: incoming(target="other-bot"),
        "chat": lambda: incoming(chat="elsewhere"),
        "tenant": lambda: incoming(tenant="elsewhere"),
        "missing-tenant": lambda: incoming(tenant=""),
        "forged-author": lambda: incoming("attachment", target="unknown"),
        "malformed": lambda: incoming("none", attachments=[NS(content_type="messageReference", content='{"messageId":')]),
        "duplicate-json": lambda: incoming("none", attachments=[NS(content_type="messageReference",
            content='{"messageId":"unknown","messageId":"sent-1"}')]),
        "conflict": lambda: incoming("attachment", reply_to_id="other"),
        "duplicate-attribute": lambda: incoming("none", text='<quoted messageId="sent-1" messageId="other"/>'),
        "oversized": lambda: incoming("quote", text="x" * 33000),
        "other-mention": lambda: incoming("none", text="<at>Alice</at> hello",
                                          entities=[NS(type="mention", mentioned=NS(id="human"))]),
        "ordinary": lambda: incoming("none"),
    }
    ctx = contexts.get(case, incoming)()
    if case == "bot":
        adapter = make_adapter(client_id="other")
    if case == "profile":
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "satellite"))
        adapter = make_adapter()
    adapter._cache_attachment = AsyncMock(side_effect=AssertionError("gated before attachments"))
    await adapter._on_message(ctx)
    assert adapter.handle_message.await_count == (1 if case == "missing-tenant" else 0)
    adapter._cache_attachment.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["chunks", "reply", "fallback", "card", "card-ref", "image", "video", "voice", "document", "standalone"])
async def test_every_send_form_records_receipts(make_adapter, monkeypatch, form):
    adapter = make_adapter()
    if form == "chunks":
        monkeypatch.setattr(adapter, "truncate_message", lambda text: ["one", "two"])
        adapter._app.send.side_effect = [NS(id="sent-1"), NS(id="sent-2")]
        result = await adapter.send("chat", "answer")
    elif form in {"reply", "fallback"}:
        if form == "fallback":
            adapter._app.reply.side_effect = RuntimeError("no threading")
        result = await adapter.send("chat", "answer", reply_to="123")
    elif form.startswith("card"):
        if form == "card-ref":
            adapter._conv_refs["chat"] = NS(id="chat")
        result = await adapter._send_card("chat", {"type": "AdaptiveCard", "version": "1.4", "body": []})
    elif form == "standalone":
        import aiohttp
        response = MagicMock(status=200)
        response.json = AsyncMock(side_effect=[{"access_token": "test-only"}, {"id": "sent-1"}])
        response.__aenter__.return_value = response
        session = MagicMock()
        session.__aenter__.return_value = session
        session.post.return_value = response
        monkeypatch.setattr(aiohttp, "ClientSession", lambda **kwargs: session)
        result = await teams._standalone_send(adapter.config, "chat", "answer")
        assert result["success"]
    else:
        result = await getattr(adapter, "send_" + form)("chat", "https://example.invalid/file")
        assert result.success
    adapter = make_adapter()
    await adapter._on_message(incoming())
    adapter.handle_message.assert_awaited_once()
    if form == "chunks":
        ctx = incoming(target="sent-2")
        ctx.activity.id = "incoming-2"
        await adapter._on_message(ctx)
        assert adapter.handle_message.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["failed", "empty", "placeholder", "typing", "unavailable", "write-failed", "read-failed", "intercepted"])
async def test_non_receipts_fail_closed_without_retrying_delivery(make_adapter, monkeypatch, case):
    from plugins.platforms.teams import reply_tracking
    adapter = make_adapter()
    def unavailable():
        monkeypatch.setattr(reply_tracking, "plugin_db", MagicMock(side_effect=OSError("unavailable")))
        return make_adapter()

    def fail_write():
        monkeypatch.setattr(reply_tracking.sqlite3, "connect", MagicMock(side_effect=OSError("unavailable")))
        return adapter

    setup = {
        "failed": lambda: setattr(adapter._app.send, "side_effect", RuntimeError("offline failure")),
        "empty": lambda: setattr(adapter._app.send, "return_value", NS(id="")),
        "intercepted": lambda: setattr(adapter._app.send, "return_value", NS(id="intercepted")),
        "placeholder": lambda: setattr(adapter._app.send, "return_value", NS(id="0")),
        "unavailable": unavailable,
        "write-failed": fail_write,
    }
    adapter = setup.get(case, lambda: adapter)() or adapter
    if case == "typing":
        monkeypatch.setattr(teams, "TypingActivityInput", lambda: NS(type="typing"))
        await adapter.send_typing("chat")
    else:
        result = await adapter.send("chat", "answer")
        assert result.success is (case != "failed")
    if case == "read-failed":
        monkeypatch.setattr(reply_tracking.sqlite3, "connect", MagicMock(side_effect=OSError("unavailable")))
    await adapter._on_message(incoming())
    adapter.handle_message.assert_not_awaited()
    assert adapter._app.send.await_count == 1


@pytest.mark.asyncio
async def test_routed_turn_keeps_transport_storage_and_auth_attachment_gate(make_adapter, monkeypatch, tmp_path):
    adapter = make_adapter()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "satellite"))
    assert (await adapter.send("chat", "answer")).success
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "owner"))
    adapter = make_adapter()
    adapter.set_authorization_check(lambda *args, **kwargs: False)
    ctx = incoming("attachment")
    ctx.activity.attachments.append(NS(content_type="image/png", content_url="http://127.0.0.1/private"))
    adapter._fetch_attachment_bytes = AsyncMock(side_effect=AssertionError("unauthorized fetch"))
    await adapter._on_message(ctx)
    # The adapter still hands off to the runner for its denial/pairing policy.
    event = adapter.handle_message.await_args.args[0]
    assert event.source.user_id == "human"
    assert event.media_urls == []
    adapter._fetch_attachment_bytes.assert_not_awaited()
    await adapter._on_message(ctx)
    adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_known_reply_remains_valid_with_other_person_mention(make_adapter):
    adapter = make_adapter()
    assert (await adapter.send("chat", "answer")).success
    await adapter._on_message(incoming(text="<at>Alice</at> follow up",
                                      entities=[NS(type="mention", mentioned=NS(id="human"))]))
    adapter.handle_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_verified_reply_still_blocks_unsafe_attachment_url(make_adapter):
    adapter = make_adapter()
    assert (await adapter.send("chat", "answer")).success
    ctx = incoming()
    ctx.activity.attachments = [NS(content_type="application/pdf", name="test.pdf",
                                   content_url="http://127.0.0.1/private")]
    await adapter._on_message(ctx)
    adapter.handle_message.assert_awaited_once()
    assert adapter.handle_message.await_args.args[0].media_urls == []
