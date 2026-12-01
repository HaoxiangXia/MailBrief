"""Reusable in-memory Source doubles for the v2 soak and end-to-end tests.

`MockSource.fetch` performs no I/O: it records the cursor inputs and returns
the configured `EmailItem` tuple with a deterministic next cursor. Passing
`error` raises `SourceError`, which lets callers exercise per-source failure
isolation without a network or a real mailbox.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from mailbrief.sources.base import EmailItem, SourceError, SourceFetchResult


def make_item(
    *,
    account: str = "gmail",
    message_id: str,
    subject: str,
    body_text: str,
    received_at: int,
    from_addr: str = "sender@example.com",
    from_name: str = "Sender",
    to_addrs: tuple[str, ...] = ("inbox@example.com",),
    body_format: str = "text",
    is_truncated: bool = False,
) -> EmailItem:
    """Build a plain in-memory EmailItem for mock sources."""
    return EmailItem(
        account=account,
        message_id=message_id,
        from_addr=from_addr,
        from_name=from_name,
        to_addrs=to_addrs,
        subject=subject,
        received_at=received_at,
        body_text=body_text,
        body_format=body_format,
        is_truncated=is_truncated,
    )


@dataclass
class MockSource:
    """A Source that returns fixed items and records each fetch call."""

    account: str = "gmail"
    protocol: str = "imap_uid"
    items: tuple[EmailItem, ...] = ()
    next_cursor: str = "cursor-1"
    uidvalidity: str = "1"
    last_sync_at: int = 0
    error: str | None = None
    calls: list[
        tuple[
            str | None,
            str | None,
            int | None,
            int | None,
            Callable[[str], bool] | None,
        ]
    ] = field(default_factory=list)

    async def fetch(
        self,
        cursor: str | None,
        *,
        uidvalidity: str | None = None,
        last_sync_at: int | None = None,
        max_items: int | None = None,
        known_message_id: Callable[[str], bool] | None = None,
    ) -> SourceFetchResult:
        self.calls.append(
            (cursor, uidvalidity, last_sync_at, max_items, known_message_id)
        )
        if self.error is not None:
            raise SourceError(self.account, self.error)
        items = self.items
        next_cursor: str | None = self.next_cursor
        if max_items is not None and len(items) > max_items:
            # A source truncated by the per-run cap must not advance its cursor.
            items = items[:max_items]
            next_cursor = None
        return SourceFetchResult(
            account=self.account,
            items=items,
            next_cursor=next_cursor,
            uidvalidity=self.uidvalidity,
            last_sync_at=self.last_sync_at or int(time.time()),
        )


__all__ = ["MockSource", "make_item"]
