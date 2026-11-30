from __future__ import annotations

import asyncio

from mailbrief.sources.base import (
    SourceError,
    fetch_safely,
    synthetic_message_id,
)


class BrokenSource:
    account = "qq"

    async def fetch(self, cursor, *, uidvalidity=None, last_sync_at=None):
        raise SourceError("qq", "auth_expired")


class UnexpectedSource:
    account = "gmail"

    async def fetch(self, cursor, *, uidvalidity=None, last_sync_at=None):
        raise LookupError("unknown charset")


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
