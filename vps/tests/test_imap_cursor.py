from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mailbrief.imap_cursor import (
    Cursor,
    CursorStore,
    ImapError,
    commit,
    fetch_new_messages,
)

RAW_SECRET = "SECRET_RAW_MESSAGE_BODY_SHOULD_NEVER_BE_ON_DISK"


class FakeImap:
    def __init__(self, uidvalidity: int, messages: dict[int, bytes]):
        self.uidvalidity = uidvalidity
        self.messages = messages
        self.calls: list[tuple[Any, ...]] = []

    def select(self, mailbox: str = "INBOX", readonly: bool = False):
        self.calls.append(("select", mailbox, readonly))
        return "OK", [b"2"]

    def response(self, code: str):
        self.calls.append(("response", code))
        return "UIDVALIDITY", [str(self.uidvalidity).encode()]

    def uid(self, command: str, *args: Any):
        self.calls.append(("uid", command, args))
        if command == "SEARCH":
            uids = " ".join(str(uid) for uid in sorted(self.messages))
            return "OK", [uids.encode()]
        if command == "FETCH":
            uid = int(args[0])
            return "OK", [
                (f"{uid} (UID {uid} BODY[] {{20}}".encode(), self.messages[uid])
            ]
        raise AssertionError(f"unexpected IMAP UID command: {command}")


def _store(tmp_path: Path) -> CursorStore:
    return CursorStore(tmp_path / "imap_cursor.json")


def test_cursor_format_and_first_fetch_is_read_only(tmp_path: Path) -> None:
    store = _store(tmp_path)
    client = FakeImap(1701234567, {10: b"raw-10", 11: b"raw-11"})
    result = fetch_new_messages(client, account="qq", store=store)
    assert result.reset is True
    assert result.previous_last_uid == 0
    assert [message.uid for message in result.messages] == [10, 11]
    assert result.uidvalidity == 1701234567
    # Nothing is persisted before commit (delivery/ack has not happened).
    assert store.get("qq") is None

    cursor = commit(store, result, now=1764376300)
    assert cursor.last_uid == 11
    document = json.loads(store.path.read_text(encoding="utf-8"))
    assert document == {
        "qq": {
            "uidvalidity": 1701234567,
            "last_uid": 11,
            "updated_at": 1764376300,
        }
    }
    assert RAW_SECRET not in store.path.read_text(encoding="utf-8")

    calls = client.calls
    assert ("select", "INBOX", True) in calls
    assert not any(call[0] == "select" and call[2] is False for call in calls)
    assert not any(call[0] == "uid" and call[1] == "STORE" for call in calls)
    search = [call for call in calls if call[0] == "uid" and call[1] == "SEARCH"]
    assert search and "UID 1:*" in search[0][2][-1]
    fetch = [call for call in calls if call[0] == "uid" and call[1] == "FETCH"]
    assert fetch
    assert all("BODY.PEEK[]" in call[2][-1] for call in fetch)


def test_incremental_fetch_uses_uid_greater_than_cursor(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("qq", Cursor(1701234567, 8, 1764376200))
    client = FakeImap(1701234567, {9: b"raw-9", 12: b"raw-12"})
    result = fetch_new_messages(client, account="qq", store=store)
    assert result.reset is False
    assert result.previous_last_uid == 8
    assert [message.uid for message in result.messages] == [9, 12]
    assert result.last_uid == 12
    commit(store, result, now=1764376301)
    assert store.get("qq").last_uid == 12
    search = [call for call in client.calls if call[0] == "uid" and call[1] == "SEARCH"]
    assert "UID 9:*" in search[0][2][-1]


def test_uidvalidity_change_resets_cursor(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save("qq", Cursor(1700000000, 42, 1764370000))
    client = FakeImap(1701234567, {43: b"raw-43"})
    result = fetch_new_messages(client, account="qq", store=store)
    assert result.reset is True
    assert result.previous_last_uid == 0
    assert [message.uid for message in result.messages] == [43]
    # Old cursor is untouched until the new batch is committed.
    assert store.get("qq").last_uid == 42
    search = [call for call in client.calls if call[0] == "uid" and call[1] == "SEARCH"]
    assert "UID 1:*" in search[0][2][-1]
    cursor = commit(store, result, now=1764376302)
    assert cursor.uidvalidity == 1701234567
    assert cursor.last_uid == 43
    assert store.get("qq").uidvalidity == 1701234567


def test_fetch_error_does_not_advance_cursor(tmp_path: Path) -> None:
    class Broken(FakeImap):
        def uid(self, command: str, *args: Any):
            self.calls.append(("uid", command, args))
            return "NO", [b"failure"]

    store = _store(tmp_path)
    store.save("qq", Cursor(1, 5, 100))
    client = Broken(1, {6: b"raw"})
    try:
        fetch_new_messages(client, account="qq", store=store)
    except ImapError:
        pass
    else:
        raise AssertionError("expected ImapError")
    assert store.get("qq").last_uid == 5


def test_corrupt_cursor_is_treated_as_empty(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.path.write_text("{not json", encoding="utf-8")
    assert store.load() == {}
