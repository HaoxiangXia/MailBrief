"""Read-only Gmail/QQ IMAP source with two-step body fetching."""

from __future__ import annotations

import asyncio
import base64
import binascii
import imaplib
import quopri
import re
import ssl
import time
from datetime import datetime, timezone
from email import policy
from email.header import decode_header, make_header
from email.parser import BytesParser
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from typing import Any, Callable, Protocol

from ..config import ImapAccountConfig
from .base import (
    EmailItem,
    KnownMessageId,
    SourceError,
    SourceFetchResult,
    synthetic_message_id,
)

MAX_BODY_BYTES = 64 * 1024
_SIZE_RE = re.compile(rb"RFC822\.SIZE\s+(\d+)", re.IGNORECASE)
_BASE64_NOISE_RE = re.compile(rb"[^A-Za-z0-9+/]")
_QP_TRAILING_RE = re.compile(rb"=[0-9A-Fa-f]{0,1}\Z")


class ImapClientLike(Protocol):
    def login(self, user: str, password: str) -> tuple[str, list[Any]]: ...
    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list[Any]]: ...
    def response(self, code: str) -> tuple[str, list[Any]]: ...
    def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]: ...
    def logout(self) -> tuple[str, list[Any]]: ...


def _decode_header(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return str(make_header(decode_header(value)))
    except (UnicodeDecodeError, LookupError):
        return value


def _parse_imap_value(text: str, index: int) -> tuple[Any, int]:
    while index < len(text) and text[index].isspace():
        index += 1
    if index >= len(text):
        return None, index
    char = text[index]
    if char == "(":
        index += 1
        values: list[Any] = []
        while index < len(text):
            while index < len(text) and text[index].isspace():
                index += 1
            if index >= len(text):
                break
            if text[index] == ")":
                return values, index + 1
            value, index = _parse_imap_value(text, index)
            values.append(value)
        return values, index
    if char == '"':
        index += 1
        chars: list[str] = []
        while index < len(text):
            if text[index] == "\\" and index + 1 < len(text):
                chars.append(text[index + 1])
                index += 2
                continue
            if text[index] == '"':
                return "".join(chars), index + 1
            chars.append(text[index])
            index += 1
        return "".join(chars), index
    start = index
    while index < len(text) and not text[index].isspace() and text[index] not in "()":
        index += 1
    atom = text[start:index]
    if atom.upper() == "NIL":
        return None, index
    if atom.isdigit():
        return int(atom), index
    return atom, index


def _parse_bodystructure(text: str) -> list[Any]:
    marker = text.upper().find("BODYSTRUCTURE")
    if marker < 0:
        raise SourceError("imap", "bodystructure_missing")
    start = text.find("(", marker)
    if start < 0:
        raise SourceError("imap", "bodystructure_missing")
    value, _ = _parse_imap_value(text, start)
    if not isinstance(value, list):
        raise SourceError("imap", "bodystructure_invalid")
    return value


def _param(value: Any, name: str) -> str | None:
    if not isinstance(value, list):
        return None
    wanted = name.lower()
    for index in range(0, len(value) - 1, 2):
        key = value[index]
        if isinstance(key, str) and key.lower() == wanted:
            return value[index + 1] if isinstance(value[index + 1], str) else None
    return None


def _is_part(value: Any) -> bool:
    return (
        isinstance(value, list)
        and len(value) >= 2
        and isinstance(value[0], str)
        and isinstance(value[1], str)
    )


def _disposition(node: Any) -> list[Any] | None:
    if not isinstance(node, list):
        return None
    for item in node:
        if (
            isinstance(item, list)
            and len(item) >= 2
            and isinstance(item[0], str)
            and item[0].lower() in {"inline", "attachment"}
            and (item[1] is None or isinstance(item[1], list))
        ):
            return item
    return None


def _collect_filenames(value: Any) -> list[str]:
    names: list[str] = []
    if isinstance(value, list):
        disposition = _disposition(value) if _is_part(value) else None
        if disposition and disposition[0].lower() == "inline":
            return names
        for index, item in enumerate(value):
            if isinstance(item, str) and item.lower() in {"name", "filename"}:
                if index + 1 < len(value) and isinstance(value[index + 1], str):
                    name = _decode_header(value[index + 1]) or value[index + 1]
                    if name not in names:
                        names.append(name)
            else:
                for nested in _collect_filenames(item):
                    if nested not in names:
                        names.append(nested)
    return names


def _walk_parts(
    node: Any,
    prefix: str,
    text_parts: list[tuple[str, str, Any]],
) -> None:
    if not isinstance(node, list) or not node:
        return
    children = 0
    while children < len(node) and isinstance(node[children], list):
        children += 1
    params_index = children + 1 if children else 2
    params = node[params_index] if params_index < len(node) else None
    disposition = _disposition(node)
    if disposition and disposition[0].lower() == "attachment":
        return
    disposition_params = disposition[1] if disposition else None
    if any(
        _param(parameters, name) is not None
        for parameters in (params, disposition_params)
        for name in ("name", "filename")
    ):
        return
    if children:
        for index, child in enumerate(node[:children], start=1):
            _walk_parts(child, f"{prefix}.{index}" if prefix else str(index), text_parts)
    elif _is_part(node):
        kind = f"{node[0]}/{node[1]}".lower()
        if kind in {"text/plain", "text/html"}:
            text_parts.append((prefix or "1", kind, node))


def _body_plan(
    structure: list[Any],
) -> tuple[str, str, tuple[str, ...], str | None, str | None, int | None]:
    text_parts: list[tuple[str, str, Any]] = []
    _walk_parts(structure, "", text_parts)
    chosen = next((part for part in text_parts if part[1] == "text/plain"), None)
    if chosen is None:
        chosen = next((part for part in text_parts if part[1] == "text/html"), None)
    names = tuple(_collect_filenames(structure))
    if chosen is None:
        return "", "text", names, None, None, None
    part_id, kind, node = chosen
    charset = None
    if len(node) >= 3:
        charset = _param(node[2], "charset")
    transfer_encoding = (
        node[5] if len(node) > 5 and isinstance(node[5], str) else None
    )
    part_size = node[6] if len(node) > 6 and isinstance(node[6], int) else None
    return (
        part_id,
        "html" if kind == "text/html" else "text",
        names,
        charset,
        transfer_encoding,
        part_size,
    )


def _response_bytes(data: list[Any]) -> bytes:
    for item in data or []:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
            prefix = item[0] if isinstance(item[0], bytes) else b""
            upper = prefix.upper()
            if (
                not prefix
                or b"BODY[HEADER]" in upper
                or b"BODY[]" in upper
                or b"BODY[" in upper
                or b"BODYSTRUCTURE" in upper
            ):
                return item[1]
        if isinstance(item, bytes):
            upper = item.upper()
            if (
                b"BODY[" in upper
                or b"BODYSTRUCTURE" in upper
                or b"RFC822.SIZE" in upper
            ):
                continue
            return item
    return b""


def _response_meta(data: list[Any]) -> bytes:
    fragments: list[bytes] = []
    for item in data or []:
        if isinstance(item, tuple) and item and isinstance(item[0], bytes):
            fragments.append(item[0])
        elif isinstance(item, bytes):
            fragments.append(item)
    return b" ".join(fragments)


def _decode_base64(raw: bytes) -> bytes:
    compact = _BASE64_NOISE_RE.sub(b"", raw)
    if len(compact) % 4 == 1:
        compact = compact[:-1]
    payload = compact + b"=" * (-len(compact) % 4)
    if not payload:
        return b""
    try:
        return base64.b64decode(payload, validate=False)
    except (binascii.Error, ValueError):
        return b""


def _decode_quoted_printable(raw: bytes) -> bytes:
    return quopri.decodestring(_QP_TRAILING_RE.sub(b"", raw))


def _decode_body(raw: bytes, transfer_encoding: str | None, charset: str | None) -> str:
    encoding = (transfer_encoding or "").strip().upper()
    data = raw
    if encoding == "BASE64":
        data = _decode_base64(raw)
    elif encoding == "QUOTED-PRINTABLE":
        data = _decode_quoted_printable(raw)
    if len(data) > MAX_BODY_BYTES:
        data = data[:MAX_BODY_BYTES]
    try:
        return data.decode(charset or "utf-8", "replace")
    except (LookupError, UnicodeError):
        return data.decode("utf-8", "replace")


class ImapSource:
    account: str
    protocol = "imap_uid"

    def __init__(
        self,
        config: ImapAccountConfig,
        *,
        client_factory: Callable[[], ImapClientLike] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.config = config
        self.account = config.account
        self._client_factory = client_factory or (
            lambda: imaplib.IMAP4_SSL(
                config.host, config.port, timeout=60,
                ssl_context=ssl.create_default_context(),
            )
        )
        self._clock = clock

    @staticmethod
    def _uidvalidity(client: ImapClientLike) -> int:
        status, data = client.response("UIDVALIDITY")
        if status not in {"OK", "UIDVALIDITY"}:
            raise SourceError("imap", "uidvalidity_missing")
        for item in data or []:
            match = re.search(rb"\d+", item if isinstance(item, bytes) else str(item).encode())
            if match:
                return int(match.group(0))
        raise SourceError("imap", "uidvalidity_missing")

    @staticmethod
    def _search(client: ImapClientLike, query: str) -> list[int]:
        status, data = client.uid("SEARCH", query)
        if status != "OK":
            raise SourceError("imap", "search_failed")
        uids: list[int] = []
        for item in data or []:
            text = item.decode("ascii", "ignore") if isinstance(item, bytes) else str(item)
            uids.extend(int(value) for value in re.findall(r"\d+", text))
        return sorted(set(uids))

    def _latest_uid(self, client: ImapClientLike) -> int:
        uids = self._search(client, "ALL")
        return max(uids) if uids else 0

    def _parse_headers(self, raw: bytes, size: int) -> tuple[str, str, str | None, tuple[str, ...], str | None, int]:
        message = BytesParser(policy=policy.default).parsebytes(raw)
        raw_from = str(message.get("From") or "")
        from_name, from_addr = parseaddr(raw_from)
        to_addrs = tuple(
            address for _, address in getaddresses([str(message.get("To") or "")])
            if address
        )
        subject = _decode_header(str(message.get("Subject") or ""))
        message_id = str(message.get("Message-ID") or "").strip()
        date_header = message.get("Date")
        received_at = int(self._clock())
        if date_header:
            try:
                received_at = int(parsedate_to_datetime(str(date_header)).timestamp())
            except (TypeError, ValueError, OverflowError):
                pass
        if not message_id:
            message_id = synthetic_message_id(
                from_addr=from_addr,
                to_addrs=to_addrs,
                subject=subject,
                received_at=received_at,
                size=size,
            )
        return message_id, from_addr, _decode_header(from_name), to_addrs, subject, received_at

    def _parse_fetch_data(
        self, client: ImapClientLike, uid: int, data: list[Any]
    ) -> EmailItem | None:
        meta = _response_meta(list(data or []))
        header = _response_bytes(list(data or []))
        if not meta or not header:
            return None
        structure = _parse_bodystructure(meta.decode("utf-8", "replace"))
        (
            part_id,
            body_format,
            attachment_names,
            charset,
            transfer_encoding,
            part_size,
        ) = _body_plan(structure)
        size_match = _SIZE_RE.search(meta)
        size = int(size_match.group(1)) if size_match else 0

        body = b""
        is_truncated = False
        if part_id:
            status, body_data = client.uid(
                "FETCH",
                str(uid),
                f"(BODY.PEEK[{part_id}]<0.{MAX_BODY_BYTES}>)",
            )
            if status != "OK":
                raise SourceError("imap", "fetch_body_failed")
            body = _response_bytes(list(body_data or []))
            # Only a part that really exceeds the budget is marked truncated.
            if part_size is not None:
                is_truncated = part_size > MAX_BODY_BYTES
            if len(body) > MAX_BODY_BYTES:
                is_truncated = True
            elif part_size is None and len(body) >= MAX_BODY_BYTES:
                is_truncated = True
        text = _decode_body(body, transfer_encoding, charset) if body else ""
        (
            message_id,
            from_addr,
            from_name,
            to_addrs,
            subject,
            received_at,
        ) = self._parse_headers(header, size)
        return EmailItem(
            account=self.account,
            message_id=message_id,
            from_addr=from_addr,
            from_name=from_name,
            to_addrs=to_addrs,
            subject=subject,
            received_at=received_at,
            body_text=text,
            body_format=body_format,
            has_attachments=bool(attachment_names),
            attachment_names=attachment_names,
            size=size,
            source_uid=str(uid),
            is_truncated=is_truncated,
        )

    def _fetch_message(self, client: ImapClientLike, uid: int) -> EmailItem:
        status, data = client.uid(
            "FETCH",
            str(uid),
            "(BODYSTRUCTURE BODY.PEEK[HEADER] RFC822.SIZE)",
        )
        if status != "OK":
            raise SourceError("imap", "fetch_structure_failed")
        item = self._parse_fetch_data(client, uid, list(data or []))
        if item is None:
            raise SourceError("imap", "fetch_structure_missing")
        return item

    def _fetch_sync(
        self,
        cursor: str | None,
        uidvalidity: str | None,
        last_sync_at: int | None,
        max_items: int | None = None,
    ) -> SourceFetchResult:
        client = self._client_factory()
        now = int(self._clock())
        try:
            status, _ = client.login(
                self.config.username, self.config.password
            )
            if status != "OK":
                raise SourceError(self.account, "login_failed")
            status, _ = client.select(self.config.mailbox, readonly=True)
            if status != "OK":
                raise SourceError(self.account, "examine_failed")
            current_uidvalidity = str(self._uidvalidity(client))

            if cursor is None:
                latest = self._latest_uid(client)
                return SourceFetchResult(
                    account=self.account,
                    next_cursor=str(latest),
                    uidvalidity=current_uidvalidity,
                    last_sync_at=now,
                )

            reset = uidvalidity != current_uidvalidity
            if reset:
                if last_sync_at is None:
                    latest = self._latest_uid(client)
                    return SourceFetchResult(
                        account=self.account,
                        next_cursor=str(latest),
                        uidvalidity=current_uidvalidity,
                        last_sync_at=now,
                    )
                date = datetime.fromtimestamp(
                    last_sync_at, timezone.utc
                ).strftime("%d-%b-%Y")
                uids = self._search(client, f"SINCE {date}")
                previous_last_uid = 0
            else:
                previous_last_uid = int(cursor)
                uids = [
                    uid
                    for uid in self._search(
                        client, f"UID {previous_last_uid + 1}:*"
                    )
                    if uid > previous_last_uid
                ]

            # Oldest UID first; only the first `max_items` bodies are downloaded.
            if max_items is not None:
                uids = uids[:max_items]
            items = tuple(self._fetch_message(client, uid) for uid in uids)
            next_uid = max(uids) if uids else previous_last_uid
            return SourceFetchResult(
                account=self.account,
                items=items,
                next_cursor=str(next_uid),
                uidvalidity=current_uidvalidity,
                last_sync_at=now,
            )
        except SourceError:
            raise
        except (imaplib.IMAP4.error, OSError, ValueError) as exc:
            raise SourceError(self.account, f"imap_error:{type(exc).__name__}") from exc
        finally:
            try:
                client.logout()
            except Exception:
                pass

    async def fetch(
        self,
        cursor: str | None,
        *,
        uidvalidity: str | None = None,
        last_sync_at: int | None = None,
        max_items: int | None = None,
        known_message_id: KnownMessageId | None = None,
    ) -> SourceFetchResult:
        # UID cursors already guarantee progress; the hook is Graph-only.
        del known_message_id
        if max_items is not None and max_items <= 0:
            return SourceFetchResult(
                account=self.account,
                next_cursor=cursor,
                uidvalidity=uidvalidity,
                last_sync_at=int(self._clock()),
            )
        return await asyncio.to_thread(
            self._fetch_sync, cursor, uidvalidity, last_sync_at, max_items
        )

    def _fetch_item_sync(self, source_item_id: str) -> EmailItem | None:
        try:
            uid = int(source_item_id)
        except (TypeError, ValueError):
            return None
        client = self._client_factory()
        try:
            status, _ = client.login(
                self.config.username, self.config.password
            )
            if status != "OK":
                raise SourceError(self.account, "login_failed")
            status, _ = client.select(self.config.mailbox, readonly=True)
            if status != "OK":
                raise SourceError(self.account, "examine_failed")
            status, data = client.uid(
                "FETCH",
                str(uid),
                "(BODYSTRUCTURE BODY.PEEK[HEADER] RFC822.SIZE)",
            )
            if status != "OK":
                raise SourceError(self.account, "fetch_structure_failed")
            return self._parse_fetch_data(client, uid, list(data or []))
        except SourceError:
            raise
        except (imaplib.IMAP4.error, OSError, ValueError) as exc:
            raise SourceError(
                self.account, f"imap_error:{type(exc).__name__}"
            ) from exc
        finally:
            try:
                client.logout()
            except Exception:
                pass

    async def fetch_item(self, source_item_id: str) -> EmailItem | None:
        """Re-fetch one IMAP UID; `None` means the message no longer exists."""
        return await asyncio.to_thread(self._fetch_item_sync, source_item_id)

    # Compatibility aliases for callers that describe the same operation.
    fetch_by_item_id = fetch_item
    fetch_by_source_item_id = fetch_item
    fetch_by_id = fetch_item
    refetch = fetch_item
    fetch_raw = fetch_item
    fetch_raw_email = fetch_item


__all__ = ["ImapSource", "MAX_BODY_BYTES"]
