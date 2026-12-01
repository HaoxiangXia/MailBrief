from __future__ import annotations

import asyncio

from mailbrief.sources.base import (
    EmailItem,
    SourceError,
    SourceFetchResult,
    fetch_safely,
    synthetic_message_id,
)


class BrokenSource:
    account = "qq"

    async def fetch(
        self,
        cursor,
        *,
        uidvalidity=None,
        last_sync_at=None,
        max_items=None,
        known_message_id=None,
    ):
        raise SourceError("qq", "auth_expired")


class UnexpectedSource:
    account = "gmail"

    async def fetch(
        self,
        cursor,
        *,
        uidvalidity=None,
        last_sync_at=None,
        max_items=None,
        known_message_id=None,
    ):
        raise LookupError("unknown charset")


class RecordingSource:
    account = "gmail"

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def fetch(
        self,
        cursor,
        *,
        uidvalidity=None,
        last_sync_at=None,
        max_items=None,
        known_message_id=None,
    ):
        self.calls.append(
            (cursor, uidvalidity, last_sync_at, max_items, known_message_id)
        )
        return SourceFetchResult(account=self.account)


def test_source_failure_preserves_cursor_and_reports_error() -> None:
    result = asyncio.run(
        fetch_safely(
            BrokenSource(),
            "uid-42",
            uidvalidity="7",
            last_sync_at=123,
        )
    )
    assert result.ok is False
    assert result.error == "auth_expired"
    assert result.next_cursor == "uid-42"
    assert result.uidvalidity == "7"
    assert result.last_sync_at == 123


def test_unexpected_source_error_is_isolated_without_cursor_advance() -> None:
    result = asyncio.run(
        fetch_safely(
            UnexpectedSource(),
            "cursor-9",
            uidvalidity="3",
            last_sync_at=456,
        )
    )
    assert result.error == "unexpected:LookupError"
    assert result.next_cursor == "cursor-9"
    assert result.uidvalidity == "3"


def test_synthetic_message_id_is_stable_and_input_sensitive() -> None:
    base = dict(
        from_addr="sender@example.com",
        to_addrs=("to@example.com",),
        subject="subject",
        received_at=100,
        size=42,
    )
    first = synthetic_message_id(**base)
    assert first == synthetic_message_id(**base)
    assert first != synthetic_message_id(**{**base, "size": 43})
    assert first.startswith("<") and first.endswith(">")


def test_email_item_defaults_to_not_truncated() -> None:
    item = EmailItem(
        account="qq",
        message_id="<m1@example.com>",
        from_addr="a@example.com",
        from_name=None,
        to_addrs=("b@example.com",),
        subject="s",
        received_at=1,
        body_text="body",
    )
    assert item.is_truncated is False
    assert EmailItem.__dataclass_fields__["is_truncated"].default is False


def test_fetch_safely_passes_max_items_through() -> None:
    source = RecordingSource()
    known = lambda message_id: message_id == "<seen@example.com>"  # noqa: E731
    result = asyncio.run(
        fetch_safely(
            source,
            "cursor-1",
            uidvalidity="9",
            last_sync_at=321,
            max_items=3,
            known_message_id=known,
        )
    )
    assert result.ok
    assert source.calls == [("cursor-1", "9", 321, 3, known)]
