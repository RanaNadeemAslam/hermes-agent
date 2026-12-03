"""Scoped outbound receipts and bounded, untrusted Teams reply references."""

import json
import logging
import re
import sqlite3
from contextvars import copy_context
from dataclasses import dataclass
from html.parser import HTMLParser
from threading import Lock
from typing import Any

from hermes_constants import get_hermes_home
from plugins.plugin_storage import plugin_db

logger = logging.getLogger(__name__)


def _activity_id(value: Any) -> str | None:
    # SDK send interceptors can return a placeholder instead of a transport receipt.
    if not isinstance(value, str) or not value or len(value) > 1024:
        return None
    if value.lower() in {"0", "unknown", "undefined", "none", "null", "intercepted"} or value != value.strip():
        return None
    return value


_CHANNEL_KEY = re.compile(r"(19:[A-Za-z0-9_-]{1,256}@thread\.(?:tacv2|skype))(?:;messageid=([0-9]{1,128}))?")


def receipt_key(chat: Any) -> str | None:
    """Canonicalize recognized channel threads; other conversation keys remain exact."""
    if not isinstance(chat, str) or not chat or len(chat) > 2048:
        return None
    if any(character.isspace() for character in chat) or "%" in chat:
        return None
    match = _CHANNEL_KEY.fullmatch(chat)
    if match:
        root = match[2]
        return match[1] if root is None or root.strip("0") else None
    if ";" in chat or any(namespace in chat for namespace in ("@thread.tacv2", "@thread.skype")):
        return None
    return chat


def _initialize_receipts(db: sqlite3.Connection) -> None:
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS sent (tenant TEXT, bot TEXT, chat TEXT, activity TEXT, "
                   "PRIMARY KEY (tenant, bot, chat, activity)) WITHOUT ROWID")
        db.execute("CREATE TABLE IF NOT EXISTS receipt_migrations (name TEXT PRIMARY KEY)")
        migration = "channel-keys-v2"
        if db.execute("SELECT 1 FROM receipt_migrations WHERE name=?", (migration,)).fetchone():
            return
        rows = db.execute("SELECT tenant, bot, chat, activity FROM sent "
                          "WHERE chat LIKE '19:%@thread.tacv2;%' OR chat LIKE '19:%@thread.skype;%'").fetchall()
        for tenant, bot, chat, activity in rows:
            canonical = receipt_key(chat)
            if canonical is not None and canonical != chat:
                db.execute("INSERT OR IGNORE INTO sent VALUES (?, ?, ?, ?)", (tenant, bot, canonical, activity))
        db.execute("INSERT INTO receipt_migrations VALUES (?)", (migration,))


class SentReceipts:
    """One helper-opened connection, owned by the construction profile until explicitly closed."""

    def __init__(self, tenant: str, bot: str):
        self.tenant = tenant
        self.bot = bot
        self._owner_home = get_hermes_home()
        self._owner_context = copy_context()
        self._lock = Lock()
        self._db: sqlite3.Connection | None = None
        self.open()

    def _open_owned(self) -> sqlite3.Connection:
        # ContextVars retain a bound transport scope. An unscoped process-home change
        # cannot silently redirect this store during reconnect either.
        if get_hermes_home() != self._owner_home:
            raise OSError("Transport owner scope unavailable")
        return plugin_db("teams-platform", "sent-receipts.db")

    def open(self) -> None:
        with self._lock:
            if self._db is not None:
                return
            db = None
            try:
                db = self._owner_context.run(self._open_owned)
                _initialize_receipts(db)
                db.execute("PRAGMA busy_timeout=0")
                self._db = db
            except (OSError, sqlite3.Error):
                if db is not None:
                    db.close()
                logger.warning("[teams] Reply receipt storage unavailable; unverified replies require a mention")

    def close(self) -> None:
        with self._lock:
            db, self._db = self._db, None
            if db is not None:
                db.close()

    def remember(self, chat: str, activity: Any) -> None:
        activity = _activity_id(activity)
        chat = receipt_key(chat)
        with self._lock:
            if not (self._db is not None and self.tenant and self.bot and chat and activity):
                return
            try:
                with self._db:
                    self._db.execute("INSERT OR IGNORE INTO sent VALUES (?, ?, ?, ?)",
                                     (self.tenant, self.bot, chat, activity))
            except (OSError, sqlite3.Error):
                # Delivery already succeeded: never make the caller retry the send.
                logger.warning("[teams] Could not record reply receipt; delivery succeeded")

    def contains(self, tenant: str, chat: str, activity: str) -> bool:
        chat = receipt_key(chat)
        with self._lock:
            if not (self._db is not None and tenant and self.bot and chat):
                return False
            try:
                return self._db.execute("SELECT 1 FROM sent WHERE tenant=? AND bot=? AND chat=? AND activity=?",
                                        (tenant, self.bot, chat, activity)).fetchone() is not None
            except (OSError, sqlite3.Error):
                logger.warning("[teams] Could not verify reply receipt; requiring a mention")
                return False


@dataclass(frozen=True)
class ReplyReference:
    activity_id: str


def is_message_reference(attachment: Any) -> bool:
    return str(getattr(attachment, "content_type", "")).lower() == "messagereference"


class _QuoteParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ids: list[str | None] = []

    def handle_starttag(self, tag, attrs):
        if tag == "quoted":
            values = [value for key, value in attrs if key == "messageid"]
            self.ids.append(_activity_id(values[0]) if len(values) == 1 else None)


def _reference_object(pairs: list[tuple[str, Any]]) -> dict:
    content = {}
    for key, value in pairs:
        if key in content:
            raise ValueError("Duplicate reference field")
        content[key] = value
    return content


def reply_reference(activity: Any) -> ReplyReference | None:
    """Claims only identify a candidate; authors and attachment URLs confer no trust."""
    ids = []
    native = getattr(activity, "reply_to_id", None)
    if native is not None:
        ids.append(_activity_id(native))
    attachments = getattr(activity, "attachments", None) or []
    text = getattr(activity, "text", None) or ""
    if len(attachments) > 32 or not isinstance(text, str) or len(text) > 32768:
        return None
    for attachment in attachments:
        if not is_message_reference(attachment):
            continue
        content = getattr(attachment, "content", None)
        if isinstance(content, str):
            if len(content) > 16384:
                return None
            try:
                content = json.loads(content, object_pairs_hook=_reference_object)
            except (ValueError, RecursionError):
                return None
        if not isinstance(content, dict):
            content = getattr(content, "__dict__", {})
        values = [content[key] for key in ("messageId", "message_id", "id") if key in content]
        if not values or any(value != values[0] for value in values):
            return None
        ids.append(_activity_id(values[0]))
    parser = _QuoteParser()
    try:
        parser.feed(text)
        parser.close()
    except (ValueError, RecursionError):
        return None
    if len(re.findall(r"<quoted\b", text, re.IGNORECASE)) != len(parser.ids):
        return None
    ids.extend(parser.ids)
    if not ids or len(ids) > 8 or any(value is None or value != ids[0] for value in ids):
        return None
    return ReplyReference(ids[0])
