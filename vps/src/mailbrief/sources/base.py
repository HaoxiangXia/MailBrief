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
    # Graph message id / IMAP UID, used only to re-fetch a failed message's
    # body on a later run. `source_uid` is kept for v2 compatibility.
    source_item_id: str | None = None

    def __post_init__(self) -> None:
        if self.source_item_id is None and self.source_uid is not None:
            object.__setattr__(self, "source_item_id", self.source_uid)
        elif self.source_uid is None and self.source_item_id is not None:
            object.__setattr__(self, "source_uid", self.source_item_id)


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

    async def fetch_item(self, source_item_id: str) -> EmailItem | None: ...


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


# Some callers refer to a re-fetched message as a raw email. Keeping the
# alias avoids a parallel model while preserving a clear public name.
RawEmail = EmailItem


__all__ = [
    "EmailItem",
    "KnownMessageId",
    "RawEmail",
    "Source",
    "SourceError",
    "SourceFetchResult",
    "failed",
    "fetch_safely",
    "synthetic_message_id",
]
