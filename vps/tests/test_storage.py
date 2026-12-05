from __future__ import annotations

import json
import sqlite3
import stat
import time
from dataclasses import replace
from pathlib import Path

import pytest

from mailbrief.storage import (
    BriefingRecord,
    EmailRecord,
    Storage,
    SyncCursor,
    serialize_ai_summary,
)


def _briefing(
    briefing_id: str = "20261130_120000_abcd",
    *,
    content: str = "briefing",
    created_at: int | None = None,
) -> BriefingRecord:
    return BriefingRecord(
        id=briefing_id,
        trigger_type="manual",
        total_count=1,
        summarized_count=1,
        privacy_skipped_count=0,
        noise_skipped_count=0,
        failed_count=0,
        content_text=content,
        push_channel="telegram",
        push_status="sent",
        created_at=created_at if created_at is not None else int(time.time()),
    )


def _email(
    message_id: str,
    *,
    email_id: str | None = None,
    attachments: tuple[str, ...] = (),
    status: str = "summarized",
) -> EmailRecord:
    return EmailRecord(
        id=email_id or f"id-{message_id}",
        message_id=message_id,
        source_account="outlook",
        from_addr="sender@example.com",
        from_name="Sender",
        subject="Subject",
        has_attachments=bool(attachments),
        attachment_names=attachments,
        received_at=1_700_000_000,
        status=status,
        category="info",
        ai_summary="summary",
    )


def _cursor(account: str, value: str = "cursor-1") -> SyncCursor:
    return SyncCursor(
        account=account,
        protocol="graph_delta" if account == "outlook" else "imap_uid",
        cursor_value=value,
        uidvalidity=None if account == "outlook" else "123",
        last_sync_at=1_700_000_000,
    )


def test_schema_is_wal_and_has_no_body_column(tmp_path: Path) -> None:
    db = tmp_path / "state" / "mailbrief.db"
    storage = Storage(db)
    storage.close()

    assert stat.S_IMODE(db.stat().st_mode) == 0o600
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert {"sync_cursors", "emails", "briefings", "runtime_state"} <= tables
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        assert {
            "idx_emails_briefing",
            "idx_emails_received",
            "idx_emails_retry",
        } <= indexes
        email_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(emails)")
        }
        assert "body_text" not in email_columns
        assert "message_id" in email_columns
        assert "source_item_id" in email_columns
        assert "retry_count" in email_columns
    finally:
        conn.close()


def test_existing_message_ids_is_batched_and_deduplicated(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "mailbrief.db")
    try:
        emails = [_email(f"<bulk-{i}@example.com>") for i in range(1200)]
        storage.commit(_briefing(), emails)
        found = storage.existing_message_ids(
            [email.message_id for email in emails[:1100]]
            + ["<unknown@example.com>", "<unknown@example.com>"]
        )
        assert len(found) == 1100
        assert "<unknown@example.com>" not in found
    finally:
        storage.close()


def test_duplicate_briefing_id_rolls_back_email_and_cursor(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "mailbrief.db")
    try:
        email = _email("<one@example.com>", attachments=("report.pdf",))
        first = storage.commit(_briefing(), [email], [_cursor("outlook")])
        new_email = _email("<new@example.com>")
        with pytest.raises(sqlite3.IntegrityError):
            storage.commit(_briefing(), [new_email], [_cursor("outlook", "cursor-2")])
        assert first.briefing_inserted is True
        assert first.emails_inserted == 1
        assert first.cursors_written == 1
        assert not storage.has_message_id(new_email.message_id)

        row = storage.connection.execute(
            "SELECT attachment_names, has_attachments FROM emails WHERE message_id = ?",
            (email.message_id,),
        ).fetchone()
        assert row["has_attachments"] == 1
        assert json.loads(row["attachment_names"]) == ["report.pdf"]

        latest = storage.latest_briefing()
        assert latest is not None
        assert latest.id == "20261130_120000_abcd"
        assert storage.get_cursor("outlook").cursor_value == "cursor-1"
    finally:
        storage.close()


def test_invalid_email_is_rejected_before_any_write(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "mailbrief.db")
    try:
        bad_email = EmailRecord(
            id="bad",
            message_id=None,  # type: ignore[arg-type]
            source_account="outlook",
            from_addr="sender@example.com",
            from_name=None,
            subject=None,
            has_attachments=False,
            attachment_names=(),
            received_at=1,
            status="summarized",
        )
        with pytest.raises(ValueError):
            storage.commit(_briefing(), [bad_email], [_cursor("outlook")])
        assert storage.latest_briefing() is None
        assert storage.get_cursor("outlook") is None
        assert storage.existing_message_ids(["<one@example.com>"]) == set()
    finally:
        storage.close()


def test_empty_message_id_is_rejected(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "mailbrief.db")
    try:
        with pytest.raises(ValueError):
            storage.commit(_briefing(), [_email("")], [])
        assert storage.latest_briefing() is None
    finally:
        storage.close()


def test_cursor_constraint_failure_rolls_back_briefing_and_email(
    tmp_path: Path,
) -> None:
    storage = Storage(tmp_path / "mailbrief.db")
    try:
        bad_cursor = SyncCursor(
            account="outlook",
            protocol="graph_delta",
            cursor_value="x",
            last_sync_at=None,  # type: ignore[arg-type]
        )
        with pytest.raises(sqlite3.IntegrityError):
            storage.commit(
                _briefing(), [_email("<one@example.com>")], [bad_cursor]
            )
        assert storage.latest_briefing() is None
        assert storage.get_cursor("outlook") is None
        assert storage.existing_message_ids(["<one@example.com>"]) == set()
    finally:
        storage.close()


def test_commit_only_advances_cursors_supplied_by_callers(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "mailbrief.db")
    try:
        storage.commit(
            _briefing("b1"),
            [_email("<one@example.com>")],
            [_cursor("outlook", "delta-outlook-1")],
        )
        storage.commit(
            _briefing("b2"),
            [_email("<two@example.com>")],
            [_cursor("gmail", "uid-gmail-1")],
        )
        outlook = storage.get_cursor("outlook")
        gmail = storage.get_cursor("gmail")
        assert outlook is not None and outlook.cursor_value == "delta-outlook-1"
        assert gmail is not None and gmail.cursor_value == "uid-gmail-1"
    finally:
        storage.close()


def test_has_message_id_is_single_row_and_handles_empty(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "mailbrief.db")
    try:
        email = _email("<known@example.com>")
        storage.commit(_briefing(), [email])
        assert storage.has_message_id("<known@example.com>") is True
        assert storage.has_message_id("<missing@example.com>") is False
        assert storage.has_message_id("") is False
    finally:
        storage.close()


def test_runtime_state_upserts_value_and_timestamp(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "mailbrief.db")
    try:
        assert storage.get_runtime_state("fingerprint") is None
        storage.set_runtime_state("fingerprint", "outlook: auth_expired", updated_at=10)
        first = storage.get_runtime_state("fingerprint")
        assert first is not None
        assert first.value == "outlook: auth_expired"
        assert first.updated_at == 10
        storage.set_runtime_state("fingerprint", "qq: timeout", updated_at=20)
        second = storage.get_runtime_state("fingerprint")
        assert second is not None
        assert second.value == "qq: timeout"
        assert second.updated_at == 20
    finally:
        storage.close()


def test_cursor_roundtrip_and_uidvalidity(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "mailbrief.db")
    try:
        storage.commit(
            _briefing(),
            [],
            [_cursor("qq", "uid-42")],
        )
        cursor = storage.get_cursor("qq")
        assert cursor is not None
        assert cursor.protocol == "imap_uid"
        assert cursor.cursor_value == "uid-42"
        assert cursor.uidvalidity == "123"
        assert cursor.last_sync_at == 1_700_000_000
        assert cursor.updated_at > 0
    finally:
        storage.close()


def test_serialize_ai_summary_is_compact_json_and_none_without_points() -> None:
    assert serialize_ai_summary(None) is None
    assert serialize_ai_summary([]) is None
    assert serialize_ai_summary([""], None, None) is None

    payload = serialize_ai_summary(
        ["要点一", "要点二"], "回复邮件", "12月5日"
    )
    assert payload is not None
    assert "\n" not in payload
    assert "\\u" not in payload
    assert json.loads(payload) == {
        "summary_points": ["要点一", "要点二"],
        "action_item": "回复邮件",
        "deadline": "12月5日",
    }


def test_ai_summary_roundtrip_and_v2_plain_text_compatibility(
    tmp_path: Path,
) -> None:
    storage = Storage(tmp_path / "mailbrief.db")
    try:
        payload = serialize_ai_summary(["事实"], None, None)
        storage.commit(
            _briefing(),
            [
                replace(_email("<json@example.com>"), ai_summary=payload),
                _email("<legacy@example.com>"),
            ],
            [],
        )
        rows = {
            row["message_id"]: row["ai_summary"]
            for row in storage.connection.execute(
                "SELECT message_id, ai_summary FROM emails"
            )
        }
        assert json.loads(rows["<json@example.com>"]) == {
            "summary_points": ["事实"],
            "action_item": None,
            "deadline": None,
        }
        # v2 rows stored plain text in the same TEXT column and stay readable.
        assert rows["<legacy@example.com>"] == "summary"
    finally:
        storage.close()


def test_old_database_is_migrated_in_place(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    try:
        conn.executescript(
            """
            CREATE TABLE emails (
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
            INSERT INTO emails (
                id, message_id, source_account, from_addr, received_at,
                status, processed_at
            ) VALUES (
                'old-id', '<old@example.com>', 'outlook', 'a@example.com',
                1, 'failed', 1
            );
            """
        )
    finally:
        conn.close()

    storage = Storage(db)
    try:
        columns = {
            row["name"]
            for row in storage.connection.execute("PRAGMA table_info(emails)")
        }
        assert {"source_item_id", "retry_count"} <= columns
        indexes = {
            row["name"]
            for row in storage.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }
        assert "idx_emails_retry" in indexes
        row = storage.connection.execute(
            "SELECT status, source_item_id, retry_count FROM emails "
            "WHERE message_id = ?",
            ("<old@example.com>",),
        ).fetchone()
        assert row is not None
        assert row["status"] == "failed"
        assert row["source_item_id"] is None
        assert row["retry_count"] == 0
    finally:
        storage.close()


def test_failed_retry_query_and_transactional_update(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "mailbrief.db")
    try:
        storage.commit(
            _briefing("b1"),
            [
                replace(
                    _email("<retry@example.com>", status="failed"),
                    source_item_id="graph-1",
                    retry_count=1,
                ),
                replace(
                    _email("<terminal@example.com>", status="failed"),
                    source_item_id="graph-2",
                    retry_count=3,
                ),
            ],
        )
        retryable = storage.failed_emails_to_retry(3)
        assert [row.message_id for row in retryable] == ["<retry@example.com>"]
        assert retryable[0].source_item_id == "graph-1"

        updated = replace(
            retryable[0],
            status="summarized",
            category="info",
            ai_summary=serialize_ai_summary(["ok"]),
            retry_count=1,
        )
        result = storage.commit(
            _briefing("b2"), [], [], retry_updates=[updated]
        )
        assert result.retry_updates == 1
        row = storage.connection.execute(
            "SELECT status, category, ai_summary, briefing_id, retry_count "
            "FROM emails WHERE message_id = ?",
            ("<retry@example.com>",),
        ).fetchone()
        assert row is not None
        assert row["status"] == "summarized"
        assert row["category"] == "info"
        assert json.loads(row["ai_summary"])["summary_points"] == ["ok"]
        assert row["briefing_id"] == "b2"
        assert row["retry_count"] == 1
    finally:
        storage.close()
