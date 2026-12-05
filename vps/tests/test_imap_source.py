from __future__ import annotations

import asyncio
import base64
import ssl
from typing import Any

import pytest

from mailbrief.config import ImapAccountConfig
from mailbrief.sources.base import SourceError
from mailbrief.sources.imap_client import ImapSource

HEADER = (
    b"Message-ID: <m6@example.com>\r\n"
    b"From: Alice <alice@example.com>\r\n"
    b"To: Bob <bob@example.com>\r\n"
    b"Subject: =?utf-8?b?5L2g5aW9?=\r\n"
    b"Date: Mon, 01 Jan 2026 00:00:00 +0000\r\n"
    b"\r\n"
)

SINGLE_STRUCTURE = (
    b'("TEXT" "PLAIN" ("CHARSET" "utf-8") NIL NIL "7BIT" 12 1 '
    b"NIL NIL NIL NIL)"
)

MULTIPART_STRUCTURE = (
    b'(("TEXT" "PLAIN" ("CHARSET" "utf-8") NIL NIL "7BIT" 5 1 '
    b"NIL NIL NIL NIL)"
    b'("APPLICATION" "PDF" ("NAME" "report.pdf") NIL NIL "BASE64" 100 '
    b'NIL ("ATTACHMENT" ("FILENAME" "report.pdf")) NIL NIL) "MIXED")'
)


class FakeImap:
    def __init__(
        self,
        *,
        uidvalidity: int = 100,
        uids: list[int] | None = None,
        header: bytes = HEADER,
        body: bytes = b"hello body",
        structure: bytes = SINGLE_STRUCTURE,
    ):
        self.uidvalidity = uidvalidity
        self.uids = uids or []
        self.header = header
        self.body = body
        self.structure = structure
        self.calls: list[tuple[Any, ...]] = []
        self.fetches: list[str] = []
        self.logged_out = False

    def login(self, user: str, password: str):
        self.calls.append(("login", user, password))
        return "OK", [b"logged in"]

    def select(self, mailbox: str = "INBOX", readonly: bool = False):
        self.calls.append(("select", mailbox, readonly))
        return "OK", [b"2"]

    def response(self, code: str):
        self.calls.append(("response", code))
        return "UIDVALIDITY", [str(self.uidvalidity).encode()]

    def uid(self, command: str, *args: Any):
        self.calls.append(("uid", command, args))
        if command == "SEARCH":
            query = str(args[-1])
            if query == "ALL" or query.startswith("SINCE"):
                return "OK", [" ".join(str(uid) for uid in self.uids).encode()]
            if query.startswith("UID "):
                start = int(query.split()[1].split(":")[0])
                return "OK", [
                    " ".join(
                        str(uid) for uid in self.uids if uid >= start
                    ).encode()
                ]
            return "NO", [b"bad query"]
        if command == "FETCH":
            uid = int(args[0])
            spec = str(args[1])
            self.fetches.append(spec)
            if "BODYSTRUCTURE" in spec:
                meta = (
                    f'1 (UID {uid} BODYSTRUCTURE '.encode()
                    + self.structure
                    + b" RFC822.SIZE 42)"
                )
                return "OK", [(meta, self.header)]
            if "BODY.PEEK[" in spec:
                part = spec.split("[", 1)[1].split("]", 1)[0]
                return "OK", [(f"1 (BODY[{part}]<0> {{{len(self.body)}}}".encode(), self.body)]
            raise AssertionError(f"unexpected FETCH spec: {spec}")
        raise AssertionError(f"unexpected UID command: {command}")

    def logout(self):
        self.logged_out = True
        return "BYE", [b"logout"]


def _source(fake: FakeImap) -> ImapSource:
    return ImapSource(
        ImapAccountConfig(
            account="qq",
            host="imap.qq.com",
            port=993,
            username="user@example.com",
            password="app-password",
        ),
        client_factory=lambda: fake,
        clock=lambda: 1764376300.0,
    )


def _run(coro):
    return asyncio.run(coro)


def test_default_connection_verifies_tls(monkeypatch) -> None:
    fake = FakeImap()
    config = _source(fake).config
    calls = []

    def connect(host, port, *, timeout, ssl_context):
        calls.append((host, port, timeout, ssl_context))
        return fake

    monkeypatch.setattr("mailbrief.sources.imap_client.imaplib.IMAP4_SSL", connect)
    assert _run(ImapSource(config).fetch(None)).ok
    [(host, port, timeout, context)] = calls
    assert (host, port, timeout) == (config.host, config.port, 60)
    assert context.check_hostname is True
    assert context.verify_mode == ssl.CERT_REQUIRED


def test_first_run_records_latest_uid_without_fetching_history() -> None:
    fake = FakeImap(uids=[10, 11, 12])
    result = _run(_source(fake).fetch(None))
    assert result.ok
    assert result.items == ()
    assert result.next_cursor == "12"
    assert result.uidvalidity == "100"
    assert not fake.fetches
    assert ("select", "INBOX", True) in fake.calls
    assert not any(
        call[0] == "uid" and call[1] == "STORE" for call in fake.calls
    )
    assert fake.logged_out


def test_incremental_fetch_uses_two_step_peek_only() -> None:
    fake = FakeImap(uids=[6])
    result = _run(_source(fake).fetch("5", uidvalidity="100"))
    assert result.ok
    assert len(result.items) == 1
    item = result.items[0]
    assert item.message_id == "<m6@example.com>"
    assert item.from_addr == "alice@example.com"
    assert item.from_name == "Alice"
    assert item.to_addrs == ("bob@example.com",)
    assert item.subject == "你好"
    assert item.body_text == "hello body"
    assert item.size == 42
    assert item.source_uid == "6"
    assert result.next_cursor == "6"
    assert any("BODY.PEEK[HEADER]" in spec for spec in fake.fetches)
    assert "BODY.PEEK[1]<0.65536>" in " ".join(fake.fetches)
    assert not any("BODY.PEEK[]" in spec for spec in fake.fetches)
    assert not any(
        call[0] == "uid" and call[1] == "STORE" for call in fake.calls
    )


def test_base64_transfer_encoding_is_decoded() -> None:
    body = base64.b64encode("你好".encode("utf-8"))
    structure = SINGLE_STRUCTURE.replace(b'"7BIT"', b'"BASE64"')
    fake = FakeImap(uids=[6], body=body, structure=structure)
    result = _run(_source(fake).fetch("5", uidvalidity="100"))
    assert result.items[0].body_text == "你好"


def test_quoted_printable_transfer_encoding_is_decoded() -> None:
    body = b"=E4=BD=A0=E5=A5=BD"
    structure = SINGLE_STRUCTURE.replace(b'"7BIT"', b'"QUOTED-PRINTABLE"')
    fake = FakeImap(uids=[6], body=body, structure=structure)
    result = _run(_source(fake).fetch("5", uidvalidity="100"))
    assert result.items[0].body_text == "你好"


@pytest.mark.parametrize("charset", [b"x-unknown", b"idna"])
def test_invalid_charset_falls_back_to_utf8(charset) -> None:
    structure = SINGLE_STRUCTURE.replace(b"utf-8", charset)
    fake = FakeImap(uids=[6], body=b"Odd", structure=structure)
    result = _run(_source(fake).fetch("5", uidvalidity="100"))
    assert result.items[0].body_text == "Odd"


def test_multipart_extracts_text_part_and_attachment_name() -> None:
    fake = FakeImap(uids=[6], structure=MULTIPART_STRUCTURE)
    result = _run(_source(fake).fetch("5", uidvalidity="100"))
    item = result.items[0]
    assert item.body_text == "hello body"
    assert item.has_attachments is True
    assert item.attachment_names == ("report.pdf",)
    assert any("BODY.PEEK[1]" in spec for spec in fake.fetches)
    assert not any("BODY.PEEK[2]" in spec for spec in fake.fetches)


def test_body_is_truncated_to_64k() -> None:
    fake = FakeImap(uids=[6], body=b"x" * (70 * 1024))
    result = _run(_source(fake).fetch("5", uidvalidity="100"))
    assert len(result.items[0].body_text.encode("utf-8")) == 64 * 1024
    assert result.items[0].is_truncated is True


def test_part_size_over_limit_marks_truncated() -> None:
    structure = SINGLE_STRUCTURE.replace(b"12 1", b"100000 1")
    fake = FakeImap(uids=[6], body=b"x" * (64 * 1024), structure=structure)
    result = _run(_source(fake).fetch("5", uidvalidity="100"))
    assert result.items[0].is_truncated is True


def test_part_at_limit_is_not_marked_truncated() -> None:
    structure = SINGLE_STRUCTURE.replace(b"12 1", b"65536 1")
    fake = FakeImap(uids=[6], body=b"y" * (64 * 1024), structure=structure)
    result = _run(_source(fake).fetch("5", uidvalidity="100"))
    assert result.items[0].is_truncated is False


@pytest.mark.parametrize(
    ("params", "disposition", "names"),
    [
        (b'("CHARSET" "utf-8" "NAME" "notes.txt")', b"NIL", ("notes.txt",)),
        (b"NIL", b'("INLINE" ("FILENAME" "notes.txt"))', ()),
        (b"NIL", b'("ATTACHMENT" NIL)', ()),
    ],
)
def test_text_plain_attachment_loses_to_html_body(params, disposition, names) -> None:
    structure = (
        b'(("TEXT" "PLAIN" ' + params + b' NIL NIL "7BIT" 10 1 NIL '
        + disposition + b")"
        b'("TEXT" "HTML" ("CHARSET" "utf-8") NIL NIL "7BIT" 20 1'
        b" NIL NIL NIL)"
        b' "MIXED")'
    )
    fake = FakeImap(uids=[6], body=b"<p>real body</p>", structure=structure)
    result = _run(_source(fake).fetch("5", uidvalidity="100"))
    item = result.items[0]
    assert item.body_format == "html"
    assert item.body_text == "<p>real body</p>"
    assert item.attachment_names == names
    assert item.has_attachments is bool(names)
    assert "BODY.PEEK[2]<0.65536>" in " ".join(fake.fetches)
    assert not any(spec.startswith("(BODY.PEEK[1]") for spec in fake.fetches)


def test_base64_partial_body_does_not_raise() -> None:
    encoded = base64.b64encode("你好世界".encode("utf-8") * 100)
    structure = SINGLE_STRUCTURE.replace(b'"7BIT"', b'"BASE64"')
    fake = FakeImap(uids=[6], body=encoded[:30], structure=structure)
    result = _run(_source(fake).fetch("5", uidvalidity="100"))
    assert result.items[0].body_text.startswith("你好")


def test_base64_padded_body_is_decoded_fully() -> None:
    body = base64.b64encode(b"hello")
    structure = SINGLE_STRUCTURE.replace(b'"7BIT"', b'"BASE64"')
    fake = FakeImap(uids=[6], body=body, structure=structure)
    result = _run(_source(fake).fetch("5", uidvalidity="100"))
    assert result.items[0].body_text == "hello"


def test_quoted_printable_trailing_escape_is_dropped() -> None:
    body = b"=E4=BD=A0=E5=A5=BD="
    structure = SINGLE_STRUCTURE.replace(b'"7BIT"', b'"QUOTED-PRINTABLE"')
    fake = FakeImap(uids=[6], body=body, structure=structure)
    result = _run(_source(fake).fetch("5", uidvalidity="100"))
    assert result.items[0].body_text == "你好"


def test_quoted_printable_truncated_utf8_is_replaced_not_raised() -> None:
    body = b"=E4=BD=A0=E5=A5=BD=EF"
    structure = SINGLE_STRUCTURE.replace(b'"7BIT"', b'"QUOTED-PRINTABLE"')
    fake = FakeImap(uids=[6], body=body, structure=structure)
    result = _run(_source(fake).fetch("5", uidvalidity="100"))
    assert result.items[0].body_text.startswith("你好")


def test_max_items_limits_batch_and_cursor() -> None:
    fake = FakeImap(uids=list(range(10, 20)))
    result = _run(_source(fake).fetch("9", uidvalidity="100", max_items=3))
    assert [item.source_uid for item in result.items] == ["10", "11", "12"]
    assert result.next_cursor == "12"
    body_specs = [
        spec for spec in fake.fetches if spec.startswith("(BODY.PEEK[1]")
    ]
    assert len(body_specs) == 3
    assert "BODY.PEEK[13]" not in " ".join(fake.fetches)


def test_max_items_none_fetches_every_uid() -> None:
    fake = FakeImap(uids=list(range(10, 20)))
    result = _run(_source(fake).fetch("9", uidvalidity="100"))
    assert len(result.items) == 10
    assert result.next_cursor == "19"


def test_max_items_zero_returns_empty_without_cursor_advance() -> None:
    fake = FakeImap(uids=list(range(10, 20)))
    result = _run(_source(fake).fetch("9", uidvalidity="100", max_items=0))
    assert result.items == ()
    assert result.next_cursor == "9"
    assert not fake.fetches


def test_uidvalidity_change_searches_recent_window() -> None:
    fake = FakeImap(uidvalidity=200, uids=[7])
    result = _run(
        _source(fake).fetch("5", uidvalidity="100", last_sync_at=1764376000)
    )
    assert result.ok
    assert result.uidvalidity == "200"
    searches = [
        call for call in fake.calls if call[0] == "uid" and call[1] == "SEARCH"
    ]
    assert any("SINCE" in str(call[2][-1]) for call in searches)


def test_missing_message_id_gets_synthetic_id() -> None:
    header = HEADER.replace(b"Message-ID: <m6@example.com>\r\n", b"")
    fake = FakeImap(uids=[6], header=header)
    result = _run(_source(fake).fetch("5", uidvalidity="100"))
    assert result.items[0].message_id.startswith("<")
    assert "mailbrief.local" in result.items[0].message_id


def test_search_failure_raises_source_error() -> None:
    class Broken(FakeImap):
        def uid(self, command: str, *args: Any):
            if command == "SEARCH":
                return "NO", [b"failure"]
            return super().uid(command, *args)

    with pytest.raises(SourceError):
        _run(_source(Broken(uids=[6])).fetch("5", uidvalidity="100"))


def test_inline_attachment_is_not_listed() -> None:
    structure = (
        b'(("TEXT" "PLAIN" ("CHARSET" "utf-8") NIL NIL "7BIT" 5 1 '
        b"NIL NIL NIL NIL)"
        b'("IMAGE" "PNG" ("NAME" "logo.png") NIL NIL "BASE64" 100 '
        b'NIL ("INLINE" ("FILENAME" "logo.png")) NIL NIL) "MIXED")'
    )
    fake = FakeImap(uids=[6], structure=structure)
    result = _run(_source(fake).fetch("5", uidvalidity="100"))
    assert result.items[0].attachment_names == ()
    assert result.items[0].has_attachments is False


def test_idle_reverse_range_does_not_refetch() -> None:
    class Reverse(FakeImap):
        def uid(self, command: str, *args: Any):
            if command == "SEARCH":
                return "OK", [b"5"]
            return super().uid(command, *args)

    fake = Reverse(uids=[5])
    result = _run(_source(fake).fetch("5", uidvalidity="100"))
    assert result.items == ()
    assert result.next_cursor == "5"
    assert fake.fetches == []


def test_split_imaplib_response_keeps_size_and_header() -> None:
    class Split(FakeImap):
        def uid(self, command: str, *args: Any):
            if command == "FETCH" and "BODYSTRUCTURE" in str(args[1]):
                prefix = (
                    b"1 (UID 6 BODYSTRUCTURE "
                    + self.structure
                    + b" BODY[HEADER] {10}"
                )
                return "OK", [(prefix, self.header), b" RFC822.SIZE 42)"]
            return super().uid(command, *args)

    fake = Split(uids=[6])
    result = _run(_source(fake).fetch("5", uidvalidity="100"))
    assert result.items[0].size == 42
    assert result.items[0].message_id == "<m6@example.com>"
    assert result.items[0].body_text == "hello body"


def test_fetch_item_refetches_uid_and_handles_missing() -> None:
    fake = FakeImap(uids=[6])
    item = _run(_source(fake).fetch_item("6"))
    assert item is not None
    assert item.message_id == "<m6@example.com>"
    assert item.source_uid == "6"
    assert item.source_item_id == "6"
    assert item.body_text == "hello body"
    assert any("BODY.PEEK[1]<0.65536>" in spec for spec in fake.fetches)
    assert not any("BODY.PEEK[]" in spec for spec in fake.fetches)

    class Missing(FakeImap):
        def uid(self, command: str, *args: Any):
            if command == "FETCH":
                self.fetches.append(str(args[1]))
                return "OK", [None]
            return super().uid(command, *args)

    assert _run(_source(Missing(uids=[6])).fetch_item("6")) is None
    assert _run(_source(Missing(uids=[6])).fetch_item("not-a-uid")) is None
