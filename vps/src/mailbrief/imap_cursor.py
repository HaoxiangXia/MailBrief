"""Read-only IMAP fallback with a local UID cursor (PRD §4.2, F2.1).

Only `EXAMINE` (`select(..., readonly=True)`) and `BODY.PEEK[]` fetches are
issued. No STORE, no \\Seen flag mutation. The cursor file contains account
labels, integer UIDVALIDITY/last UID and a timestamp only — never a message or
body. `commit()` is called by the caller after successful delivery/ack, not by
`fetch_new_messages()` itself, so a crash before ack does not lose mail.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

_UID_RE = re.compile(r"\d+")


class ImapError(RuntimeError):
    pass


@dataclass(frozen=True)
class Cursor:
    uidvalidity: int
    last_uid: int
    updated_at: int

    def as_dict(self) -> dict[str, int]:
        return {
            "uidvalidity": self.uidvalidity,
            "last_uid": self.last_uid,
            "updated_at": self.updated_at,
        }


class CursorStore:
    """JSON cursor store at `imap_cursor.json`, written atomically, mode 0600."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def load(self) -> dict[str, Cursor]:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError:
            return {}
        try:
            document = json.loads(text)
        except ValueError:
            return {}
        if not isinstance(document, dict):
            return {}
        result: dict[str, Cursor] = {}
        for account, value in document.items():
            if not isinstance(account, str) or not isinstance(value, dict):
                continue
            try:
                result[account] = Cursor(
                    uidvalidity=int(value["uidvalidity"]),
                    last_uid=int(value["last_uid"]),
                    updated_at=int(value["updated_at"]),
                )
            except (KeyError, TypeError, ValueError):
                continue
        return result

    def get(self, account: str) -> Cursor | None:
        return self.load().get(account)

    def _write(self, document: dict[str, Cursor]) -> None:
        parent = self.path.parent
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = json.dumps(
            {account: cursor.as_dict() for account, cursor in document.items()},
            separators=(",", ":"),
            ensure_ascii=False,
        )
        fd, temp_name = tempfile.mkstemp(prefix=".imap_cursor.", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.chmod(temp_name, 0o600)
            os.replace(temp_name, self.path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

    def save(self, account: str, cursor: Cursor) -> None:
        document = self.load()
        document[account] = cursor
        self._write(document)

    def reset(self, account: str, uidvalidity: int, *, now: int | None = None) -> Cursor:
        cursor = Cursor(
            uidvalidity=uidvalidity,
            last_uid=0,
            updated_at=int(now if now is not None else time.time()),
        )
        self.save(account, cursor)
        return cursor


class ImapClient(Protocol):
    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list[Any]]: ...

    def response(self, code: str) -> tuple[str, list[Any]]: ...

    def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]: ...


@dataclass
class ImapMessage:
    uid: int
    raw: bytes


@dataclass
class FetchResult:
    account: str
    uidvalidity: int
    previous_last_uid: int
    last_uid: int
    reset: bool
    messages: list[ImapMessage] = field(default_factory=list)

    @property
    def max_fetched_uid(self) -> int:
        return self.last_uid


def _parse_int(data: list[Any], what: str) -> int:
    for item in data or []:
        if isinstance(item, (bytes, bytearray)):
            match = _UID_RE.search(item.decode("ascii", "ignore"))
            if match:
                return int(match.group(0))
        elif isinstance(item, int):
            return item
        elif isinstance(item, str):
            match = _UID_RE.search(item)
            if match:
                return int(match.group(0))
    raise ImapError(f"IMAP {what} response missing an integer")


def _search_uids(client: ImapClient, last_uid: int) -> list[int]:
    status, data = client.uid("SEARCH", None, f"UID {last_uid + 1}:*")
    if status != "OK":
        raise ImapError("IMAP UID SEARCH failed")
    uids: list[int] = []
    for item in data or []:
        if isinstance(item, (bytes, bytearray)):
            text = item.decode("ascii", "ignore")
        elif isinstance(item, str):
            text = item
        elif isinstance(item, int):
            text = str(item)
        else:
            continue
        uids.extend(int(number) for number in _UID_RE.findall(text))
    return sorted(uid for uid in uids if uid > last_uid)


def _extract_body(data: list[Any], uid: int) -> bytes:
    payloads: list[bytes] = []
    for item in data or []:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            payloads.append(bytes(item[1]))
        elif isinstance(item, (bytes, bytearray)):
            payload = bytes(item)
            if payload.startswith(b"*") or b"BODY[" in payload or b"UID " in payload:
                continue
            payloads.append(payload)
    best = max(payloads, key=len) if payloads else b""
    if not best:
        raise ImapError(f"IMAP FETCH returned no body for UID {uid}")
    return best


def fetch_new_messages(
    client: ImapClient,
    *,
    account: str,
    mailbox: str = "INBOX",
    store: CursorStore,
) -> FetchResult:
    """EXAMINE the mailbox, fetch UIDs > cursor UID, reset on UIDVALIDITY change."""
    status, data = client.select(mailbox, readonly=True)
    if status != "OK":
        raise ImapError("IMAP EXAMINE failed")
    if not data:
        raise ImapError("IMAP EXAMINE returned no data")

    status, uidvalidity_data = client.response("UIDVALIDITY")
    if status not in {"OK", "UIDVALIDITY"}:
        raise ImapError("IMAP UIDVALIDITY query failed")
    uidvalidity = _parse_int(list(uidvalidity_data or []), "UIDVALIDITY")

    previous = store.get(account)
    reset = previous is None or previous.uidvalidity != uidvalidity
    last_uid = 0 if reset else previous.last_uid

    uids = _search_uids(client, last_uid)
    messages: list[ImapMessage] = []
    for uid in uids:
        status, fetch_data = client.uid("FETCH", str(uid), "(BODY.PEEK[])")
        if status != "OK":
            raise ImapError(f"IMAP FETCH failed for UID {uid}")
        messages.append(ImapMessage(uid=uid, raw=_extract_body(list(fetch_data or []), uid)))

    return FetchResult(
        account=account,
        uidvalidity=uidvalidity,
        previous_last_uid=last_uid,
        last_uid=max(uids) if uids else last_uid,
        reset=reset,
        messages=messages,
    )


def commit(store: CursorStore, result: FetchResult, *, now: int | None = None) -> Cursor:
    """Persist the cursor after the delivered batch has been acked."""
    cursor = Cursor(
        uidvalidity=result.uidvalidity,
        last_uid=result.last_uid,
        updated_at=int(now if now is not None else time.time()),
    )
    store.save(result.account, cursor)
    return cursor
