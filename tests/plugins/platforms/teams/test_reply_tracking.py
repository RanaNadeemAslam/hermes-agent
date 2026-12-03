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

    adapters = []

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
        adapters.append(adapter)
        return adapter

    yield make
    for adapter in adapters:
        adapter._sent_receipts.close()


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
        adapter._sent_receipts._db.set_authorizer(
            lambda action, *details: reply_tracking.sqlite3.SQLITE_DENY
            if action == reply_tracking.sqlite3.SQLITE_INSERT else reply_tracking.sqlite3.SQLITE_OK)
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
        adapter._sent_receipts._db.set_authorizer(
            lambda action, *details: reply_tracking.sqlite3.SQLITE_DENY
            if action == reply_tracking.sqlite3.SQLITE_READ else reply_tracking.sqlite3.SQLITE_OK)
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


@pytest.mark.asyncio
async def test_channel_thread_public_send_to_inbound(make_adapter):
    """SDK-grounded synthetic transport regression; not a historical/live Teams event."""
    adapter = make_adapter()
    adapter._app.send.return_value = NS(id="123")
    assert (await adapter.send("19:channel-a@thread.tacv2", "answer")).success
    ctx = incoming(target="123", chat="19:channel-a@thread.tacv2;messageid=123")
    ctx.activity.conversation.conversation_type = "channel"
    await adapter._on_message(ctx)
    adapter.handle_message.assert_awaited_once()


CHANNEL = "19:channel-a@thread.tacv2"
LEGACY_CHANNEL = "19:channel-a@thread.skype"


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", [CHANNEL, LEGACY_CHANNEL])
@pytest.mark.parametrize("kind", ["native", "attachment", "quote"])
@pytest.mark.parametrize("recreated", [False, True])
async def test_channel_forms_preserve_routing(make_adapter, kind, recreated, channel):
    """Synthetic fixture follows the installed SDK's ;messageid= thread shape."""
    adapter = make_adapter()
    adapter._app.send.return_value = NS(id="123")
    assert (await adapter.send(channel, "answer")).success
    adapter._app.send.assert_awaited_once_with(channel, "answer")
    if recreated:
        await adapter.disconnect()
        adapter = make_adapter()
    chat = channel + ";messageid=123"
    ctx = incoming(kind, target="123", chat=chat)
    ctx.activity.conversation.conversation_type = "channel"
    await adapter._on_message(ctx)
    adapter.handle_message.assert_awaited_once()
    assert adapter.handle_message.await_args.args[0].source.chat_id == chat
    assert adapter._conv_refs[chat] is ctx.conversation_ref


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", [CHANNEL, LEGACY_CHANNEL])
@pytest.mark.parametrize("scope", ["channel", "tenant", "bot", "owner", "namespace"])
async def test_populated_foreign_receipts_do_not_admit(make_adapter, monkeypatch, tmp_path, scope, channel):
    foreign_home = tmp_path / "foreign"
    if scope == "owner":
        monkeypatch.setenv("HERMES_HOME", str(foreign_home))
    extras = {"tenant": {"tenant_id": "foreign"}, "bot": {"client_id": "foreign"}}.get(scope, {})
    foreign = make_adapter(**extras)
    foreign._app.send.return_value = NS(id="123")
    namespace_peer = LEGACY_CHANNEL if channel == CHANNEL else CHANNEL
    chat = {"channel": channel.replace("channel-a", "channel-b"), "namespace": namespace_peer}.get(scope, channel)
    assert (await foreign.send(chat, "foreign answer")).success
    assert foreign._sent_receipts.contains(extras.get("tenant_id", "tenant"), chat, "123")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "owner"))
    target = make_adapter()
    target._app.send.return_value = NS(id="456")
    assert (await target.send(channel, "own unrelated answer")).success
    target._cache_attachment = AsyncMock(side_effect=AssertionError("must gate before attachment"))
    ctx = incoming(target="123", chat=channel + ";messageid=123")
    ctx.activity.conversation.conversation_type = "channel"
    ctx.activity.attachments = [NS(content_type="image/png", content_url="https://invalid.example/private")]
    await target._on_message(ctx)
    target.handle_message.assert_not_awaited()
    target._cache_attachment.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["tacv2", "skype"])
@pytest.mark.parametrize("chat", [
    CHANNEL + ";messageid=", CHANNEL + ";messageid=0", CHANNEL + ";messageid=00",
    CHANNEL + ";messageid=-1", CHANNEL + ";messageid=1.0", CHANNEL + ";messageid=١٢٣",
    CHANNEL + ";messageid=123;messageid=123", CHANNEL + ";unknown=123",
    CHANNEL + ";messageId=123", CHANNEL + ";messageid=123 ", " " + CHANNEL,
    CHANNEL + "%3bmessageid=123", CHANNEL + ";messageid=%31%32%33",
    CHANNEL + ";messageid=" + "1" * 129,
    "19:" + "a" * 257 + "@thread.tacv2;messageid=123",
    CHANNEL + ".evil;messageid=123", "19:group@thread.v2;messageid=123",
])
async def test_malformed_channel_keys_gate_before_attachments(make_adapter, chat, namespace):
    chat = chat.replace("@thread.tacv2", "@thread." + namespace)
    channel = CHANNEL if namespace == "tacv2" else LEGACY_CHANNEL
    adapter = make_adapter()
    adapter._app.send.return_value = NS(id="123")
    assert (await adapter.send(channel, "answer")).success
    adapter._cache_attachment = AsyncMock(side_effect=AssertionError("must gate before attachment"))
    ctx = incoming(target="123", chat=chat)
    ctx.activity.conversation.conversation_type = "channel"
    ctx.activity.attachments = [NS(content_type="image/png", content_url="https://invalid.example/private")]
    await adapter._on_message(ctx)
    adapter.handle_message.assert_not_awaited()
    adapter._cache_attachment.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("tenant,allowed", [("tenant", True), ("other", False), (None, True), ("", True)])
async def test_populated_single_tenant_contract(make_adapter, tenant, allowed):
    adapter = make_adapter()
    adapter._app.send.return_value = NS(id="123")
    assert (await adapter.send(CHANNEL, "answer")).success
    ctx = incoming(target="123", chat=CHANNEL + ";messageid=123", tenant=tenant)
    ctx.activity.conversation.conversation_type = "channel"
    await adapter._on_message(ctx)
    assert adapter.handle_message.await_count == int(allowed)


def seed_legacy_receipts(rows, markers=()):
    from contextlib import closing
    from plugins.plugin_storage import plugin_db
    with closing(plugin_db("teams-platform", "sent-receipts.db")) as db:
        with db:
            db.execute("CREATE TABLE sent (tenant TEXT, bot TEXT, chat TEXT, activity TEXT, "
                       "PRIMARY KEY (tenant, bot, chat, activity)) WITHOUT ROWID")
            db.executemany("INSERT INTO sent VALUES (?, ?, ?, ?)", rows)
            if markers:
                db.execute("CREATE TABLE receipt_migrations (name TEXT PRIMARY KEY)")
                db.executemany("INSERT INTO receipt_migrations VALUES (?)", [(name,) for name in markers])


@pytest.mark.parametrize("prior_v1", [False, True])
def test_legacy_migration_preserves_rows_and_repeats_safely(make_adapter, prior_v1):
    from contextlib import closing
    from plugins.plugin_storage import plugin_db
    original = [
        ("tenant", "bot", CHANNEL, "123"),
        ("tenant", "bot", CHANNEL + ";messageid=123", "123"),
        ("tenant", "bot", CHANNEL + ";messageid=123", "456"),
        ("tenant", "bot", CHANNEL + ";messageid=0", "invalid"),
        ("tenant", "bot", LEGACY_CHANNEL, "789"),
        ("tenant", "bot", LEGACY_CHANNEL + ";messageid=123", "789"),
        ("tenant", "bot", LEGACY_CHANNEL + ";messageid=123", "901"),
        ("tenant", "bot", LEGACY_CHANNEL + ";messageid=00", "invalid-legacy"),
        ("other", "other-bot", CHANNEL + ";messageid=456", "foreign"),
        ("other", "other-bot", LEGACY_CHANNEL + ";messageid=456", "foreign-legacy"),
    ]
    markers = ("modern-channel-keys-v1",) if prior_v1 else ()
    seed_legacy_receipts(original, markers)
    for _ in range(2):
        adapter = make_adapter()
        assert adapter._sent_receipts.contains("tenant", CHANNEL, "123")
        assert adapter._sent_receipts.contains("tenant", CHANNEL + ";messageid=999", "456")
        assert adapter._sent_receipts.contains("tenant", LEGACY_CHANNEL, "789")
        assert adapter._sent_receipts.contains("tenant", LEGACY_CHANNEL + ";messageid=999", "901")
        assert not adapter._sent_receipts.contains("tenant", CHANNEL, "invalid")
        assert not adapter._sent_receipts.contains("tenant", LEGACY_CHANNEL, "invalid-legacy")
        assert not adapter._sent_receipts.contains("tenant", LEGACY_CHANNEL + ";messageid=00", "invalid-legacy")
        assert not adapter._sent_receipts.contains("tenant", CHANNEL, "foreign")
        assert not adapter._sent_receipts.contains("tenant", LEGACY_CHANNEL, "foreign-legacy")
        adapter._sent_receipts.close()
    with closing(plugin_db("teams-platform", "sent-receipts.db")) as db:
        actual = set(db.execute("SELECT tenant, bot, chat, activity FROM sent"))
        assert set(original).issubset(actual)
        assert actual - set(original) == {("tenant", "bot", CHANNEL, "456"),
                                         ("tenant", "bot", LEGACY_CHANNEL, "901"),
                                         ("other", "other-bot", CHANNEL, "foreign"),
                                         ("other", "other-bot", LEGACY_CHANNEL, "foreign-legacy")}
        assert {row[0] for row in db.execute("SELECT name FROM receipt_migrations")} == set(markers) | {"channel-keys-v2"}


@pytest.mark.parametrize("prior_v1", [False, True])
def test_failed_migration_rolls_back_and_can_recover(make_adapter, prior_v1):
    from contextlib import closing
    from plugins.plugin_storage import plugin_db
    original = [("tenant", "bot", CHANNEL + ";messageid=123", "123"),
                ("tenant", "bot", LEGACY_CHANNEL + ";messageid=123", "456")]
    markers = ("modern-channel-keys-v1",) if prior_v1 else ()
    seed_legacy_receipts(original, markers)
    with closing(plugin_db("teams-platform", "sent-receipts.db")) as db:
        db.execute("CREATE TRIGGER refuse_canonical BEFORE INSERT ON sent WHEN NEW.chat NOT LIKE '%;%' "
                   "BEGIN SELECT RAISE(ABORT, 'synthetic migration failure'); END")
    adapter = make_adapter()
    assert not adapter._sent_receipts.contains("tenant", CHANNEL, "123")
    assert not adapter._sent_receipts.contains("tenant", LEGACY_CHANNEL, "456")
    with closing(plugin_db("teams-platform", "sent-receipts.db")) as db:
        assert set(db.execute("SELECT * FROM sent")) == set(original)
        if prior_v1:
            assert list(db.execute("SELECT name FROM receipt_migrations")) == [("modern-channel-keys-v1",)]
        else:
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='receipt_migrations'").fetchone()
        db.execute("DROP TRIGGER refuse_canonical")
    adapter._sent_receipts.open()
    assert adapter._sent_receipts.contains("tenant", CHANNEL, "123")
    assert adapter._sent_receipts.contains("tenant", LEGACY_CHANNEL, "456")


@pytest.mark.asyncio
@pytest.mark.parametrize("known", [True, False])
async def test_sdk_paired_quote_is_claim_only(make_adapter, known):
    from microsoft_teams.api import MessageActivityInput
    adapter = make_adapter()
    adapter._app.send.return_value = NS(id="123")
    assert (await adapter.send(CHANNEL, "answer")).success
    message = MessageActivityInput(text="follow up").add_quote("123" if known else "999")
    quote = message.entities[0].quoted_reply
    quote.sender_id = "28:bot"
    quote.validated_message_reference = True
    ctx = incoming("none", chat=CHANNEL + ";messageid=123", text=message.text, entities=message.entities)
    ctx.activity.conversation.conversation_type = "channel"
    await adapter._on_message(ctx)
    assert adapter.handle_message.await_count == int(known)


@pytest.mark.asyncio
async def test_sqlite_contention_fails_fast_without_duplicate_delivery(make_adapter, monkeypatch):
    import sqlite3
    import time
    from contextlib import closing
    from plugins.platforms.teams import reply_tracking
    real_open = reply_tracking.plugin_db

    def rollback_journal(*args):
        db = real_open(*args)
        db.execute("PRAGMA journal_mode=DELETE")
        return db

    # A rollback-journal exclusive writer blocks both reads and writes. WAL readers
    # normally remain available and therefore cannot prove the locked-read contract.
    monkeypatch.setattr(reply_tracking, "plugin_db", rollback_journal)
    adapter = make_adapter()
    assert (await adapter.send(CHANNEL, "answer")).success
    db = adapter._sent_receipts._db
    assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 0
    path = db.execute("PRAGMA database_list").fetchone()[2]
    with closing(sqlite3.connect(path, timeout=0)) as blocker:
        blocker.execute("BEGIN EXCLUSIVE")
        started = time.monotonic()
        assert not adapter._sent_receipts.contains("tenant", CHANNEL, "sent-1")
        adapter._app.send.reset_mock()
        adapter._app.send.return_value = NS(id="locked-send")
        result = await adapter.send(CHANNEL, "delivered during contention")
        assert result.success
        adapter._app.send.assert_awaited_once()
        assert time.monotonic() - started < 2
        blocker.rollback()
    assert adapter._sent_receipts.contains("tenant", CHANNEL, "sent-1")
    assert not adapter._sent_receipts.contains("tenant", CHANNEL, "locked-send")


@pytest.mark.asyncio
async def test_disconnect_closes_even_when_listener_cleanup_fails(make_adapter):
    import sqlite3
    adapter = make_adapter()
    db = adapter._sent_receipts._db
    adapter._runner = NS(cleanup=AsyncMock(side_effect=RuntimeError("synthetic cleanup failure")))
    with pytest.raises(RuntimeError, match="synthetic cleanup failure"):
        await adapter.disconnect()
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        db.execute("SELECT 1")
    assert not adapter._sent_receipts.contains("tenant", CHANNEL, "sent-1")
    adapter._sent_receipts.close()


@pytest.mark.asyncio
async def test_reconnect_reopens_original_bound_owner(make_adapter, monkeypatch, tmp_path):
    import sqlite3
    from agent.runtime_scope import bind_profile_scope
    owner = tmp_path / "owner"
    with bind_profile_scope(owner, hydrate_secrets=False):
        adapter = make_adapter()
        assert (await adapter.send(CHANNEL, "answer")).success
    db = adapter._sent_receipts._db
    await adapter.disconnect()
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        db.execute("SELECT 1")
    app = MagicMock()
    app.initialize = AsyncMock()
    app.on_message = app.on_card_action = lambda handler: handler
    monkeypatch.setattr(teams, "check_teams_requirements", lambda: True)
    monkeypatch.setattr(teams, "App", lambda **kwargs: app)
    monkeypatch.setattr(teams, "ClientOptions", lambda **kwargs: NS())
    monkeypatch.setattr("gateway.platforms.shared_ingress.bind_listener", AsyncMock(return_value=None))
    monkeypatch.setattr(adapter, "_wire_plugin_handlers", lambda app: None)
    with bind_profile_scope(tmp_path / "routed", hydrate_secrets=False):
        assert await adapter.connect(is_reconnect=True)
        assert adapter._sent_receipts.contains("tenant", CHANNEL, "sent-1")
        reopened = adapter._sent_receipts._db
        path = reopened.execute("PRAGMA database_list").fetchone()[2]
        assert str(owner) in path
    await adapter.disconnect()
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        reopened.execute("SELECT 1")


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "token-error", "post-error", "exception", "cancelled"])
async def test_standalone_caller_ownership_and_closure(make_adapter, monkeypatch, tmp_path, outcome):
    import asyncio
    import aiohttp
    import sqlite3
    from plugins.platforms.teams import reply_tracking
    from agent.runtime_scope import bind_profile_scope
    connections = []
    real_open = reply_tracking.plugin_db

    def tracked_open(*args):
        db = real_open(*args)
        connections.append(db)
        return db

    config = make_adapter().config
    monkeypatch.setattr(reply_tracking, "plugin_db", tracked_open)
    response = MagicMock(status=200)
    responses = {"success": [{"access_token": "test-only"}, {"id": "123"}],
                 "token-error": [{"not_a_token": True}],
                 "exception": RuntimeError("synthetic transport failure"),
                 "cancelled": asyncio.CancelledError(),
                 "post-error": [{"access_token": "test-only"}]}
    response.json = AsyncMock(side_effect=responses[outcome])
    response.__aenter__.return_value = response
    response.text = AsyncMock(return_value="synthetic HTTP failure")
    session = MagicMock()
    session.__aenter__.return_value = session
    session.post.return_value = response
    if outcome == "post-error":
        failed = MagicMock(status=400)
        failed.__aenter__.return_value = failed
        failed.text = AsyncMock(return_value="synthetic HTTP failure")
        session.post.side_effect = [response, failed]
    monkeypatch.setattr(aiohttp, "ClientSession", lambda **kwargs: session)
    caller = tmp_path / "caller"
    with bind_profile_scope(caller, hydrate_secrets=False):
        if outcome == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await teams._standalone_send(config, CHANNEL, "answer")
        else:
            result = await teams._standalone_send(config, CHANNEL, "answer")
            assert result.get("success", False) is (outcome == "success")
    assert len(connections) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connections[0].execute("SELECT 1")
    with bind_profile_scope(caller, hydrate_secrets=False):
        caller_adapter = make_adapter()
        ctx = incoming(target="123", chat=CHANNEL + ";messageid=123")
        ctx.activity.conversation.conversation_type = "channel"
        await caller_adapter._on_message(ctx)
        assert caller_adapter.handle_message.await_count == int(outcome == "success")
    with bind_profile_scope(tmp_path / "other-owner", hydrate_secrets=False):
        other = make_adapter()
        assert not other._sent_receipts.contains("tenant", CHANNEL, "123")


@pytest.mark.asyncio
@pytest.mark.parametrize("chat", ["19:group@thread.skype", "19:group@thread.v2"])
async def test_non_channel_keys_remain_exact(make_adapter, chat):
    adapter = make_adapter()
    assert (await adapter.send(chat, "answer")).success
    await adapter._on_message(incoming(chat=chat))
    adapter.handle_message.assert_awaited_once()
    assert adapter.handle_message.await_args.args[0].source.chat_id == chat


@pytest.mark.asyncio
async def test_unscoped_home_change_cannot_redirect_reconnect(make_adapter, monkeypatch, tmp_path):
    adapter = make_adapter()
    assert (await adapter.send(CHANNEL, "answer")).success
    await adapter.disconnect()
    foreign = tmp_path / "different-process-home"
    monkeypatch.setenv("HERMES_HOME", str(foreign))
    adapter._sent_receipts.open()
    assert not adapter._sent_receipts.contains("tenant", CHANNEL, "sent-1")
    assert not (foreign / "plugin-data").exists()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "owner"))
    adapter._sent_receipts.open()
    assert adapter._sent_receipts.contains("tenant", CHANNEL, "sent-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("threaded_send", [False, True])
async def test_legacy_channel_public_send_to_inbound(make_adapter, threaded_send):
    """SDK-grounded synthetic transport fixture; no live/historical Teams claim."""
    adapter = make_adapter()
    base = "19:legacy-channel@thread.skype"
    inbound = base + ";messageid=123"
    sent_id = "456" if threaded_send else "123"
    outbound = inbound if threaded_send else base
    adapter._app.send.return_value = NS(id=sent_id)
    assert (await adapter.send(outbound, "answer")).success
    adapter._app.send.assert_awaited_once_with(outbound, "answer")
    ctx = incoming(target=sent_id, chat=inbound)
    ctx.activity.conversation.conversation_type = "channel"
    await adapter._on_message(ctx)
    adapter.handle_message.assert_awaited_once()
    assert adapter.handle_message.await_args.args[0].source.chat_id == inbound
    assert adapter._conv_refs[inbound] is ctx.conversation_ref


@pytest.mark.parametrize("already_migrated", [False, True])
def test_initialization_waits_for_writer_then_disables_busy_wait(make_adapter, monkeypatch, already_migrated):
    """A bounded test-local thread coordinates a real transient SQLite writer lock."""
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from contextvars import copy_context
    from threading import Event
    from plugins.platforms.teams import reply_tracking

    if already_migrated:
        make_adapter()._sent_receipts.close()
    real_open = reply_tracking.plugin_db
    with closing(real_open("teams-platform", "sent-receipts.db")) as setup:
        path = setup.execute("PRAGMA database_list").fetchone()[2]
    helper_ready, writer_locked, initialization_started = Event(), Event(), Event()
    observed = {}

    def coordinated_open(*args):
        db = real_open(*args)
        observed["helper_timeout"] = db.execute("PRAGMA busy_timeout").fetchone()[0]

        def trace(statement):
            if statement == "BEGIN IMMEDIATE":
                observed["initialization_timeout"] = db.execute("PRAGMA busy_timeout").fetchone()[0]
                initialization_started.set()

        db.set_trace_callback(trace)
        helper_ready.set()
        if not writer_locked.wait(5):
            db.close()
            raise AssertionError("Writer coordination did not complete")
        return db

    monkeypatch.setattr(reply_tracking, "plugin_db", coordinated_open)
    with closing(sqlite3.connect(path, timeout=0)) as writer, ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(copy_context().run, make_adapter)
        try:
            assert helper_ready.wait(5)
            writer.execute("BEGIN IMMEDIATE")
            writer_locked.set()
            assert initialization_started.wait(5)
            assert observed == {"helper_timeout": 5000, "initialization_timeout": 5000}
            assert not future.done()
        finally:
            writer.rollback()
            writer_locked.set()
        adapter = future.result(timeout=10)
    assert adapter._sent_receipts._db is not None
    assert adapter._sent_receipts._db.execute("PRAGMA busy_timeout").fetchone()[0] == 0
    adapter._sent_receipts.remember(LEGACY_CHANNEL, "receipt-after-wait")
    assert adapter._sent_receipts.contains("tenant", LEGACY_CHANNEL + ";messageid=123", "receipt-after-wait")
