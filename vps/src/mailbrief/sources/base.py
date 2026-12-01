"""Shared source contracts for the v2 pull pipeline."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Callable, Protocol

KnownMessageId = Callable[[str], bool]


class SourceError(RuntimeError):
    """A single source failed; the caller must keep its cursor unchanged."""

    def __init__(self, account: str, reason: str):
        super().__init__(f"{account}: {reason}")
        self.account = account
        self.reason = reason


@dataclass(frozen=True)
class EmailItem:
    account: str
    message_id: str
    from_addr: str
    from_name: str | None
    to_addrs: tuple[str, ...]
    subject: str | None
    received_at: int
    body_text: str
    body_format: str = "text"
    has_attachments: bool = False
    attachment_names: tuple[str, ...] = ()
    size: int = 0
    source_uid: str | None = None
    is_truncated: bool = False


@dataclass(frozen=True)
class SourceFetchResult:
    account: str
    items: tuple[EmailItem, ...] = ()
    next_cursor: str | None = None
    uidvalidity: str | None = None
    last_sync_at: int = 0
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


class Source(Protocol):
    account: str
    protocol: str

    async def fetch(
        self,
        cursor: str | None,
        *,
        uidvalidity: str | None = None,
        last_sync_at: int | None = None,
        max_items: int | None = None,
        known_message_id: KnownMessageId | None = None,
    ) -> SourceFetchResult: ...


def synthetic_message_id(
    *,
    from_addr: str,
    to_addrs: tuple[str, ...],
    subject: str | None,
    received_at: int,
    size: int,
) -> str:
    """Stable fallback when the source has no Message-ID header."""
    payload = "\x1f".join(
        (
            from_addr,
            ",".join(to_addrs),
            subject or "",
            str(received_at),
            str(size),
        )
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f"<{digest}@mailbrief.local>"


def failed(
    account: str,
    reason: str,
    *,
    cursor: str | None = None,
    uidvalidity: str | None = None,
    last_sync_at: int = 0,
) -> SourceFetchResult:
    return SourceFetchResult(
        account=account,
        next_cursor=cursor,
        uidvalidity=uidvalidity,
        last_sync_at=last_sync_at,
        error=reason,
    )


async def fetch_safely(
    source: Source,
    cursor: str | None,
    *,
    uidvalidity: str | None = None,
    last_sync_at: int | None = None,
    max_items: int | None = None,
    known_message_id: KnownMessageId | None = None,
) -> SourceFetchResult:
    """Run one source without letting its failure abort the other sources."""
    try:
        return await source.fetch(
            cursor,
            uidvalidity=uidvalidity,
            last_sync_at=last_sync_at,
            max_items=max_items,
            known_message_id=known_message_id,
        )
    except SourceError as exc:
        return failed(
            source.account,
            exc.reason,
            cursor=cursor,
            uidvalidity=uidvalidity,
            last_sync_at=last_sync_at or 0,
        )
    except Exception as exc:
        return failed(
            source.account,
            f"unexpected:{type(exc).__name__}",
            cursor=cursor,
            uidvalidity=uidvalidity,
            last_sync_at=last_sync_at or 0,
        )


__all__ = [
    "EmailItem",
    "KnownMessageId",
    "Source",
    "SourceError",
    "SourceFetchResult",
    "failed",
    "fetch_safely",
    "synthetic_message_id",
]
