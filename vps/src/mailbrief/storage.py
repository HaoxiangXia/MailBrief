"""Local SQLite state for the v2 pull-based pipeline.

The database stores only metadata, summaries and cursors. It has no column for
an email body, so callers cannot accidentally persist message content.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

DEFAULT_DB_PATH = Path("data/mailbrief.db")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sync_cursors (
    account TEXT PRIMARY KEY,
    protocol TEXT NOT NULL,
    cursor_value TEXT,
    uidvalidity TEXT,
    last_sync_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS emails (
    id TEXT PRIMARY KEY,
    message_id TEXT UNIQUE NOT NULL,
    source_account TEXT NOT NULL,
    from_addr TEXT NOT NULL,
    from_name TEXT,
    subject TEXT,
    has_attachments INTEGER NOT NULL DEFAULT 0,
    attachment_names TEXT,
    received_at INTEGER NOT NULL,
    status TEXT NOT NULL,
    category TEXT,
    ai_summary TEXT,
    briefing_id TEXT,
    processed_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_emails_briefing ON emails(briefing_id);
CREATE INDEX IF NOT EXISTS idx_emails_received ON emails(received_at DESC);

CREATE TABLE IF NOT EXISTS briefings (
    id TEXT PRIMARY KEY,
    trigger_type TEXT NOT NULL,
    total_count INTEGER NOT NULL,
    summarized_count INTEGER NOT NULL,
    privacy_skipped_count INTEGER NOT NULL,
    noise_skipped_count INTEGER NOT NULL,
    failed_count INTEGER NOT NULL DEFAULT 0,
    content_text TEXT NOT NULL,
    push_channel TEXT NOT NULL,
    push_status TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
"""


@dataclass(frozen=True)
class SyncCursor:
    account: str
    protocol: str
    cursor_value: str | None = None
    uidvalidity: str | None = None
    last_sync_at: int = 0
    updated_at: int = 0


@dataclass(frozen=True)
class EmailRecord:
    id: str
    message_id: str
    source_account: str
    from_addr: str
    from_name: str | None
    subject: str | None
    has_attachments: bool
    attachment_names: Sequence[str]
    received_at: int
    status: str
    category: str | None = None
    ai_summary: str | None = None
    briefing_id: str | None = None
    processed_at: int = 0


@dataclass(frozen=True)
class BriefingRecord:
    id: str
    trigger_type: str
    total_count: int
    summarized_count: int
    privacy_skipped_count: int
    noise_skipped_count: int
    failed_count: int
    content_text: str
    push_channel: str
    push_status: str
    created_at: int = 0


@dataclass(frozen=True)
class CommitResult:
    briefing_inserted: bool
    emails_inserted: int
    cursors_written: int


class Storage:
    """SQLite WAL store with a single-transaction commit boundary."""

    def __init__(self, path: str | Path = DEFAULT_DB_PATH):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._conn = sqlite3.connect(self.path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(_SCHEMA)
        os.chmod(self.path, 0o600)

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Storage":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def existing_message_ids(self, message_ids: Iterable[str]) -> set[str]:
        """Return the subset of message IDs already present (batched query)."""
        unique = list(dict.fromkeys(mid for mid in message_ids if mid))
        found: set[str] = set()
        for start in range(0, len(unique), 500):
            chunk = unique[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"SELECT message_id FROM emails WHERE message_id IN ({placeholders})",
                chunk,
            )
            found.update(row["message_id"] for row in rows)
        return found

    def get_cursor(self, account: str) -> SyncCursor | None:
        row = self._conn.execute(
            "SELECT * FROM sync_cursors WHERE account = ?", (account,)
        ).fetchone()
        if row is None:
            return None
        return SyncCursor(
            account=row["account"],
            protocol=row["protocol"],
            cursor_value=row["cursor_value"],
            uidvalidity=row["uidvalidity"],
            last_sync_at=row["last_sync_at"],
            updated_at=row["updated_at"],
        )

    def commit(
        self,
        briefing: BriefingRecord,
        emails: Sequence[EmailRecord] = (),
        cursors: Sequence[SyncCursor] = (),
    ) -> CommitResult:
        """Insert a briefing, its emails and successful source cursors atomically."""
        if not briefing.id:
            raise ValueError("briefing id must not be empty")
        if not isinstance(briefing.content_text, str) or not briefing.content_text:
            raise ValueError("briefing content_text must be non-empty")
        for email in emails:
            if not email.id or not email.message_id:
                raise ValueError("email id and message_id must be non-empty")
            if not email.source_account:
                raise ValueError("email source_account must not be empty")
        for cursor in cursors:
            if not cursor.account or not cursor.protocol:
                raise ValueError("cursor account and protocol must be non-empty")

        now = int(time.time())
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO briefings (
                    id, trigger_type, total_count, summarized_count,
                    privacy_skipped_count, noise_skipped_count, failed_count,
                    content_text, push_channel, push_status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO NOTHING
                """,
                (
                    briefing.id,
                    briefing.trigger_type,
                    briefing.total_count,
                    briefing.summarized_count,
                    briefing.privacy_skipped_count,
                    briefing.noise_skipped_count,
                    briefing.failed_count,
                    briefing.content_text,
                    briefing.push_channel,
                    briefing.push_status,
                    briefing.created_at or now,
                ),
            )
            briefing_inserted = cur.rowcount == 1

            rows = [
                (
                    email.id,
                    email.message_id,
                    email.source_account,
                    email.from_addr,
                    email.from_name,
                    email.subject,
                    int(bool(email.has_attachments)),
                    json.dumps(list(email.attachment_names or ()), ensure_ascii=False),
                    email.received_at,
                    email.status,
                    email.category,
                    email.ai_summary,
                    email.briefing_id or briefing.id,
                    email.processed_at or now,
                )
                for email in emails
            ]
            before = self._conn.total_changes
            if rows:
                self._conn.executemany(
                    """
                    INSERT INTO emails (
                        id, message_id, source_account, from_addr, from_name,
                        subject, has_attachments, attachment_names, received_at,
                        status, category, ai_summary, briefing_id, processed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(message_id) DO NOTHING
                    """,
                    rows,
                )
            emails_inserted = self._conn.total_changes - before

            for cursor in cursors:
                self._conn.execute(
                    """
                    INSERT INTO sync_cursors (
                        account, protocol, cursor_value, uidvalidity,
                        last_sync_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account) DO UPDATE SET
                        protocol = excluded.protocol,
                        cursor_value = excluded.cursor_value,
                        uidvalidity = excluded.uidvalidity,
                        last_sync_at = excluded.last_sync_at,
                        updated_at = excluded.updated_at
                    """,
                    (
                        cursor.account,
                        cursor.protocol,
                        cursor.cursor_value,
                        cursor.uidvalidity,
                        cursor.last_sync_at,
                        cursor.updated_at or now,
                    ),
                )

        return CommitResult(
            briefing_inserted=briefing_inserted,
            emails_inserted=emails_inserted,
            cursors_written=len(cursors),
        )

    def save_cursors(self, cursors: Sequence[SyncCursor]) -> int:
        """Persist cursors without a briefing (e.g. first-run history skip)."""
        now = int(time.time())
        with self._conn:
            for cursor in cursors:
                if not cursor.account or not cursor.protocol:
                    raise ValueError("cursor account and protocol must be non-empty")
                self._conn.execute(
                    """
                    INSERT INTO sync_cursors (
                        account, protocol, cursor_value, uidvalidity,
                        last_sync_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account) DO UPDATE SET
                        protocol = excluded.protocol,
                        cursor_value = excluded.cursor_value,
                        uidvalidity = excluded.uidvalidity,
                        last_sync_at = excluded.last_sync_at,
                        updated_at = excluded.updated_at
                    """,
                    (
                        cursor.account,
                        cursor.protocol,
                        cursor.cursor_value,
                        cursor.uidvalidity,
                        cursor.last_sync_at,
                        cursor.updated_at or now,
                    ),
                )
        return len(cursors)

    def latest_briefing(self) -> BriefingRecord | None:
        row = self._conn.execute(
            "SELECT * FROM briefings ORDER BY created_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        return BriefingRecord(
            id=row["id"],
            trigger_type=row["trigger_type"],
            total_count=row["total_count"],
            summarized_count=row["summarized_count"],
            privacy_skipped_count=row["privacy_skipped_count"],
            noise_skipped_count=row["noise_skipped_count"],
            failed_count=row["failed_count"],
            content_text=row["content_text"],
            push_channel=row["push_channel"],
            push_status=row["push_status"],
            created_at=row["created_at"],
        )


__all__ = [
    "BriefingRecord",
    "CommitResult",
    "DEFAULT_DB_PATH",
    "EmailRecord",
    "Storage",
    "SyncCursor",
]
