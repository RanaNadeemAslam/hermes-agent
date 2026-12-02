"""Scoped outbound receipts and bounded, untrusted Teams reply references."""

import json
import logging
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from plugins.plugin_storage import plugin_db

logger = logging.getLogger(__name__)


def _activity_id(value: Any) -> str | None:
    # SDK send interceptors can return a placeholder instead of a transport receipt.
    if not isinstance(value, str) or not value or len(value) > 1024:
        return None
    if value.lower() in {"0", "unknown", "undefined", "none", "null", "intercepted"} or value != value.strip():
        return None
    return value


class SentReceipts:
    """Bind the database once to the transport owner, never to a later routed turn."""

    def __init__(self, tenant: str, bot: str):
        self.tenant = tenant
        self.bot = bot
        self.path: Path | None = None
        try:
            with closing(plugin_db("teams-platform", "sent-receipts.db")) as db:
                with db:
                    db.execute("CREATE TABLE IF NOT EXISTS sent (tenant TEXT, bot TEXT, chat TEXT, activity TEXT, "
                               "PRIMARY KEY (tenant, bot, chat, activity)) WITHOUT ROWID")
                self.path = Path(db.execute("PRAGMA database_list").fetchone()[2])
        except (OSError, sqlite3.Error):
            logger.warning("[teams] Reply receipt storage unavailable; unverified replies require a mention")

    def remember(self, chat: str, activity: Any) -> None:
        activity = _activity_id(activity)
        if not (self.path and self.tenant and self.bot and chat and activity):
            return
        try:
            with closing(sqlite3.connect(self.path, timeout=1)) as db:
                with db:
                    db.execute("INSERT OR IGNORE INTO sent VALUES (?, ?, ?, ?)",
                               (self.tenant, self.bot, chat, activity))
        except (OSError, sqlite3.Error):
            # Delivery already succeeded: never make the caller retry the send.
            logger.warning("[teams] Could not record reply receipt; delivery succeeded")

    def contains(self, tenant: str, chat: str, activity: str) -> bool:
        if not (self.path and tenant and self.bot and chat):
            return False
        try:
            with closing(sqlite3.connect(self.path, timeout=1)) as db:
                return db.execute("SELECT 1 FROM sent WHERE tenant=? AND bot=? AND chat=? AND activity=?",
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
