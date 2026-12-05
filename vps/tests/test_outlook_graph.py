from __future__ import annotations

import asyncio
import json
import logging
import threading
from datetime import datetime, timezone
from typing import Any

import httpx
import pytest

from mailbrief.sources.base import SourceError
from mailbrief.sources.outlook_graph import (
    GRAPH_BASE,
    MAX_BODY_CHARS,
    MAX_PAGES,
    PREFER,
    SELECT,
    OutlookGraphSource,
)

INBOX_NEXT = "https://graph.microsoft.com/inbox-delta-2"
JUNK_NEXT = "https://graph.microsoft.com/junk-delta-2"
REBUILT_INBOX = "https://graph.microsoft.com/rebuilt-inbox"


def _message(
    message_id: str = "<m1@example.com>",
    *,
    received: str = "2026-01-01T00:00:00Z",
    has_attachments: bool = False,
) -> dict[str, Any]:
    return {
        "id": f"graph-{message_id}",
        "internetMessageId": message_id,
        "subject": "Hello",
        "from": {"emailAddress": {"address": "sender@example.com", "name": "Sender"}},
        "toRecipients": [
            {"emailAddress": {"address": "to@example.com", "name": "To"}}
        ],
        "receivedDateTime": received,
        "hasAttachments": has_attachments,
        "body": {"contentType": "text", "content": "body text"},
    }


def _cursor(
    inbox: str = "https://graph.microsoft.com/inbox-delta",
    junk: str = "https://graph.microsoft.com/junk-delta",
) -> str:
    return json.dumps({"inbox": inbox, "junk": junk})


def _source(
    handler,
    *,
    token: Any = "token",
    clock=lambda: 1000.0,
    base_url=GRAPH_BASE,
) -> OutlookGraphSource:
    provider = token if callable(token) else (lambda: token)
    return OutlookGraphSource(
        provider,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        base_url=base_url,
        clock=clock,
    )


def _run(coro):
    return asyncio.run(coro)


def test_first_run_initializes_both_folders_with_full_projection() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["prefer"] == PREFER
        path = request.url.path
        if path == "/v1.0/me/mailFolders/inbox/messages/delta":
            return httpx.Response(
                200,
                json={
                    "value": [{"id": "old-inbox-1"}],
                    "@odata.nextLink": "https://graph.microsoft.com/v1.0/inbox-page=2",
                },
            )
        if path == "/v1.0/inbox-page=2":
            return httpx.Response(
                200,
                json={
                    "value": [{"id": "old-inbox-2"}],
                    "@odata.deltaLink": "https://graph.microsoft.com/v1.0/inbox-delta-1",
                },
            )
        if path == "/v1.0/me/mailFolders/junkemail/messages/delta":
            return httpx.Response(
                200,
                json={
                    "value": [{"id": "old-junk-1"}],
                    "@odata.deltaLink": "https://graph.microsoft.com/v1.0/junk-delta-1",
                },
            )
        if path == "/v1.0/inbox-delta-1":
            return httpx.Response(200, json={"value": [_message()], "@odata.deltaLink": INBOX_NEXT})
        if path == "/v1.0/junk-delta-1":
            return httpx.Response(200, json={"value": [], "@odata.deltaLink": JUNK_NEXT})
        raise AssertionError(f"unexpected request: {request.url}")

    result = _run(_source(handler).fetch(None))
    assert result.ok
    assert result.items == ()
    assert json.loads(result.next_cursor or "") == {
        "inbox": "https://graph.microsoft.com/v1.0/inbox-delta-1",
        "junk": "https://graph.microsoft.com/v1.0/junk-delta-1",
    }
    assert len(requests) == 3

    inbox_init = requests[0]
    junk_init = requests[2]
    for init_req in (inbox_init, junk_init):
        assert init_req.url.params["changeType"] == "created"
        assert init_req.url.params["$select"] == SELECT
        assert "$filter" not in init_req.url.params
        assert "+" not in init_req.url.query.decode("ascii")

    second = _run(_source(handler).fetch(result.next_cursor))
    assert [(item.subject, item.body_text) for item in second.items] == [("Hello", "body text")]


def test_incremental_fetches_both_folders_and_repeats_prefer() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        url = str(request.url)
        if url == "https://graph.microsoft.com/inbox-delta-0":
            return httpx.Response(
                200,
                json={
                    "value": [_message("<m1@example.com>")],
                    "@odata.nextLink": "https://graph.microsoft.com/inbox-page=2",
                },
            )
        if url == "https://graph.microsoft.com/inbox-page=2":
            return httpx.Response(
                200,
                json={
                    "value": [_message("<m2@example.com>")],
                    "@odata.deltaLink": "https://graph.microsoft.com/inbox-delta-1",
                },
            )
        if url == "https://graph.microsoft.com/junk-delta-0":
            return httpx.Response(
                200,
                json={
                    "value": [_message("<j1@example.com>")],
                    "@odata.deltaLink": "https://graph.microsoft.com/junk-delta-1",
                },
            )
        raise AssertionError(f"unexpected request: {url}")

    result = _run(
        _source(handler).fetch(
            _cursor(
                "https://graph.microsoft.com/inbox-delta-0",
                "https://graph.microsoft.com/junk-delta-0",
            )
        )
    )
    assert [item.message_id for item in result.items] == [
        "<m1@example.com>",
        "<m2@example.com>",
        "<j1@example.com>",
    ]
    assert json.loads(result.next_cursor or "") == {
        "inbox": "https://graph.microsoft.com/inbox-delta-1",
        "junk": "https://graph.microsoft.com/junk-delta-1",
    }
    assert len(requests) == 3
    assert all(req.headers["prefer"] == PREFER for req in requests)


def test_fetch_item_refetches_by_graph_id_and_handles_deleted() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["prefer"] == PREFER
        assert request.url.params["$select"] == SELECT
        if "missing" in request.url.path:
            return httpx.Response(404, json={"error": {"code": "ErrorItemNotFound"}})
        return httpx.Response(
            200,
            json=_message("<m1@example.com>"),
        )

    source = _source(handler)
    item = _run(source.fetch_item("graph-<m1@example.com>"))
    assert item is not None
    assert item.message_id == "<m1@example.com>"
    assert item.source_uid == "graph-<m1@example.com>"
    assert item.source_item_id == "graph-<m1@example.com>"
    assert item.body_text == "body text"
    assert len(requests) == 1

    assert _run(source.fetch_item("missing-id")) is None


def test_legacy_string_cursor_runs_inbox_incremental_and_initializes_junk() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if str(request.url) == "https://graph.microsoft.com/legacy-inbox-delta":
            return httpx.Response(
                200,
                json={
                    "value": [_message("<m1@example.com>")],
                    "@odata.deltaLink": "https://graph.microsoft.com/inbox-delta-2",
                },
            )
        if request.url.path == "/v1.0/me/mailFolders/junkemail/messages/delta":
            assert request.url.params["$select"] == SELECT
            assert "$filter" not in request.url.params
            return httpx.Response(
                200,
                json={
                    "value": [_message("<old-junk@example.com>")],
                    "@odata.deltaLink": "https://graph.microsoft.com/junk-delta-init",
                },
            )
        raise AssertionError(f"unexpected request: {request.url}")

    result = _run(
        _source(handler).fetch(
            "https://graph.microsoft.com/legacy-inbox-delta",
            last_sync_at=1_700_000_000,
        )
    )
    assert [item.message_id for item in result.items] == ["<m1@example.com>"]
    assert json.loads(result.next_cursor or "") == {
        "inbox": "https://graph.microsoft.com/inbox-delta-2",
        "junk": "https://graph.microsoft.com/junk-delta-init",
    }
    assert len(requests) == 2


def test_410_resyncs_without_filter_and_drops_items_before_cutoff() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        url = str(request.url)
        if url == "https://graph.microsoft.com/old-inbox":
            return httpx.Response(410, json={"error": "sync state gone"})
        if request.url.path == "/v1.0/me/mailFolders/inbox/messages/delta":
            assert "$filter" not in request.url.params
            assert request.url.params["changeType"] == "created"
            assert request.url.params["$select"] == SELECT
            assert "+" not in request.url.query.decode("ascii")
            return httpx.Response(
                200,
                json={
                    "value": [
                        _message(
                            "<too-old@example.com>",
                            received="2023-11-14T22:13:19Z",  # 1699999999
                            has_attachments=True,
                        ),
                        _message(
                            "<boundary@example.com>",
                            received="2023-11-14T22:13:20Z",  # 1700000000
                        ),
                        _message(
                            "<recent@example.com>",
                            received="2023-11-14T22:15:00Z",  # 1700000100
                        ),
                    ],
                    "@odata.deltaLink": "https://graph.microsoft.com/rebuilt-inbox",
                },
            )
        if "attachments" in request.url.path:
            raise AssertionError("attachments must not be fetched for dropped items")
        if url == "https://graph.microsoft.com/junk-delta":
            return httpx.Response(
                200,
                json={
                    "value": [],
                    "@odata.deltaLink": "https://graph.microsoft.com/junk-delta-2",
                },
            )
        raise AssertionError(f"unexpected request: {url}")

    result = _run(
        _source(handler).fetch(
            _cursor("https://graph.microsoft.com/old-inbox"),
            last_sync_at=1_700_000_300,
        )
    )
    assert [item.message_id for item in result.items] == [
        "<boundary@example.com>",
        "<recent@example.com>",
    ]
    assert json.loads(result.next_cursor or "") == {
        "inbox": "https://graph.microsoft.com/rebuilt-inbox",
        "junk": "https://graph.microsoft.com/junk-delta-2",
    }
    assert len(requests) == 3


def test_410_twice_raises_source_error() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(410, json={"error": "gone"})

    with pytest.raises(SourceError) as raised:
        _run(_source(handler).fetch(_cursor(), last_sync_at=1000))
    assert raised.value.reason == "delta_gone"


def test_removed_and_missing_fields_fallback_and_logging(caplog) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if "junk" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "value": [],
                    "@odata.deltaLink": "https://graph.microsoft.com/junk-delta-2",
                },
            )
        return httpx.Response(
            200,
            json={
                "value": [
                    {"id": "rem-1", "@removed": {"reason": "deleted"}},
                    {"receivedDateTime": "2026-01-01T00:00:00Z"},
                    {
                        "id": "",
                        "internetMessageId": "  ",
                        "receivedDateTime": "2026-01-01T00:00:00Z",
                    },
                    {"id": "no-mid-1", "receivedDateTime": "2026-01-01T00:00:00Z"},
                    {"id": "no-date-1", "internetMessageId": "<no-date@example.com>"},
                    {
                        "id": "bad-date-1",
                        "internetMessageId": "<bad-date@example.com>",
                        "receivedDateTime": "not-a-timestamp",
                    },
                    {"id": "no-mid-no-date-1", "subject": "Both missing"},
                    _message("<valid@example.com>"),
                ],
                "@odata.deltaLink": "https://graph.microsoft.com/inbox-delta-2",
            },
        )

    with caplog.at_level(logging.DEBUG, logger="mailbrief.sources.outlook_graph"):
        result = _run(_source(handler, clock=lambda: 1234.9).fetch(_cursor()))

    assert [(item.message_id, item.received_at) for item in result.items] == [
        ("graph:no-mid-1", 1767225600),
        ("<no-date@example.com>", 1234),
        ("<bad-date@example.com>", 1234),
        ("graph:no-mid-no-date-1", 1234),
        ("<valid@example.com>", 1767225600),
    ]
    assert result.items[0].source_uid == "no-mid-1"

    debug_msgs = [r.message for r in caplog.records if r.levelno == logging.DEBUG]
    warn_msgs = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert any("@removed" in msg and "rem-1" in msg for msg in debug_msgs)
    assert (
        sum(
            1
            for msg in warn_msgs
            if "missing both internetMessageId and id" in msg
        )
        == 2
    )
    assert sum(1 for msg in warn_msgs if "no-mid-1" in msg) == 1
    assert any("no-date-1" in msg for msg in warn_msgs)
    assert any("bad-date-1" in msg for msg in warn_msgs)
    assert sum(1 for msg in warn_msgs if "no-mid-no-date-1" in msg) == 2


def test_missing_internet_message_id_fallback_is_deterministic() -> None:
    row = {
        "id": "AQMkADAwATM0MDAAMS1iNTcw",
        "subject": "MailBrief Outlook incremental test 03:30",
        "receivedDateTime": "2026-12-01T03:31:23Z",
    }

    async def handler(request: httpx.Request) -> httpx.Response:
        if "junk" in str(request.url):
            return httpx.Response(
                200,
                json={"value": [], "@odata.deltaLink": "https://graph.microsoft.com/junk-delta-2"},
            )
        return httpx.Response(
            200,
            json={"value": [row], "@odata.deltaLink": "https://graph.microsoft.com/inbox-delta-2"},
        )

    first = _run(_source(handler).fetch(_cursor()))
    second = _run(_source(handler).fetch(_cursor()))
    assert [item.message_id for item in first.items] == ["graph:AQMkADAwATM0MDAAMS1iNTcw"]
    assert first.items[0].message_id == second.items[0].message_id
    assert first.items[0].subject == "MailBrief Outlook incremental test 03:30"


def test_attachment_pagination_filters_inline_and_tolerates_missing_messages() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "graph-%3Cm1%40example.com%3E/attachments" in url:
            return httpx.Response(
                200,
                json={
                    "value": [
                        {"name": "report.pdf", "isInline": False},
                        {"name": "logo.png", "isInline": True},
                    ],
                    "@odata.nextLink": "https://graph.microsoft.com/attachments-page-2",
                },
            )
        if request.url.path == "/attachments-page-2":
            return httpx.Response(200, json={"value": [{"name": "notes.txt"}]})
        if "graph-%3Cj1%40example.com%3E/attachments" in url:
            return httpx.Response(404)
        if url == "https://graph.microsoft.com/inbox-delta":
            return httpx.Response(
                200,
                json={
                    "value": [_message("<m1@example.com>", has_attachments=True)],
                    "@odata.deltaLink": "https://graph.microsoft.com/inbox-delta-2",
                },
            )
        if url == "https://graph.microsoft.com/junk-delta":
            return httpx.Response(
                200,
                json={
                    "value": [_message("<j1@example.com>", has_attachments=True)],
                    "@odata.deltaLink": "https://graph.microsoft.com/junk-delta-2",
                },
            )
        raise AssertionError(f"unexpected request: {url}")

    result = _run(_source(handler).fetch(_cursor()))
    assert len(result.items) == 2
    inbox_item, junk_item = result.items
    assert inbox_item.from_addr == "sender@example.com"
    assert inbox_item.to_addrs == ("to@example.com",)
    assert inbox_item.body_text == "body text"
    assert inbox_item.attachment_names == ("report.pdf", "notes.txt")
    assert inbox_item.has_attachments is True
    assert junk_item.attachment_names == ()
    assert junk_item.has_attachments is False


def test_html_body_is_marked_as_html() -> None:
    message = _message()
    message["body"] = {"contentType": "html", "content": "<b>hello</b>"}

    async def handler(request: httpx.Request) -> httpx.Response:
        if "junk" in str(request.url):
            return httpx.Response(
                200, json={"value": [], "@odata.deltaLink": JUNK_NEXT}
            )
        return httpx.Response(
            200,
            json={"value": [message], "@odata.deltaLink": INBOX_NEXT},
        )

    result = _run(_source(handler).fetch(_cursor()))
    assert len(result.items) == 1
    assert result.items[0].body_format == "html"


@pytest.mark.parametrize("status_code", [401, 403])
def test_auth_error_is_reported(status_code: int) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"error": "invalid token"})

    with pytest.raises(SourceError) as raised:
        _run(_source(handler).fetch(_cursor()))
    assert raised.value.reason == "auth_expired"


def test_missing_token_is_reported() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    source = _source(handler, token="")
    with pytest.raises(SourceError) as raised:
        _run(source.fetch(None))
    assert raised.value.reason == "auth_required"


def test_malformed_graph_json_is_source_error() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not json")

    with pytest.raises(SourceError) as raised:
        _run(_source(handler).fetch(None))
    assert raised.value.reason == "response_not_json"


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def test_oversized_body_content_is_truncated_and_flagged() -> None:
    oversized = _message("<big@example.com>")
    oversized["body"] = {
        "contentType": "text",
        "content": "x" * (MAX_BODY_CHARS + 500),
    }
    small = _message("<small@example.com>")

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://graph.microsoft.com/inbox-delta":
            return httpx.Response(
                200,
                json={
                    "value": [oversized, small],
                    "@odata.deltaLink": INBOX_NEXT,
                },
            )
        if url == "https://graph.microsoft.com/junk-delta":
            return httpx.Response(
                200, json={"value": [], "@odata.deltaLink": JUNK_NEXT}
            )
        raise AssertionError(f"unexpected request: {url}")

    result = _run(_source(handler).fetch(_cursor()))
    big_item, small_item = result.items
    assert len(big_item.body_text) == MAX_BODY_CHARS
    assert big_item.is_truncated is True
    assert small_item.body_text == "body text"
    assert small_item.is_truncated is False


def test_token_provider_runs_in_worker_thread() -> None:
    threads: list[threading.Thread] = []

    def provider() -> str:
        threads.append(threading.current_thread())
        return "token"

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://graph.microsoft.com/inbox-delta":
            return httpx.Response(
                200, json={"value": [], "@odata.deltaLink": INBOX_NEXT}
            )
        if url == "https://graph.microsoft.com/junk-delta":
            return httpx.Response(
                200, json={"value": [], "@odata.deltaLink": JUNK_NEXT}
            )
        raise AssertionError(f"unexpected request: {url}")

    _run(_source(handler, token=provider).fetch(_cursor()))
    assert threads
    assert threads[0] is not threading.main_thread()


def test_410_without_last_sync_uses_24h_fallback_window() -> None:
    now = 1_764_376_300
    old = now - 90_000
    recent = now - 3_600

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://graph.microsoft.com/old-inbox":
            return httpx.Response(410, json={"error": "sync state gone"})
        if request.url.path == "/v1.0/me/mailFolders/inbox/messages/delta":
            assert request.url.params["$select"] == SELECT
            assert "$filter" not in request.url.params
            return httpx.Response(
                200,
                json={
                    "value": [
                        _message("<old@example.com>", received=_iso(old)),
                        _message("<recent@example.com>", received=_iso(recent)),
                    ],
                    "@odata.deltaLink": REBUILT_INBOX,
                },
            )
        if url == "https://graph.microsoft.com/junk-delta":
            return httpx.Response(
                200, json={"value": [], "@odata.deltaLink": JUNK_NEXT}
            )
        raise AssertionError(f"unexpected request: {url}")

    result = _run(
        _source(handler, clock=lambda: float(now)).fetch(
            _cursor("https://graph.microsoft.com/old-inbox"),
            last_sync_at=None,
        )
    )
    assert [item.message_id for item in result.items] == ["<recent@example.com>"]


def test_known_messages_skip_before_cap_and_progress_next_round() -> None:
    rows = [_message(f"<m{index}@example.com>") for index in range(10)]
    known: set[str] = {f"<m{index}@example.com>" for index in range(5)}

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://graph.microsoft.com/inbox-delta":
            return httpx.Response(
                200,
                json={"value": rows, "@odata.deltaLink": INBOX_NEXT},
            )
        if url == "https://graph.microsoft.com/junk-delta":
            return httpx.Response(
                200, json={"value": [], "@odata.deltaLink": JUNK_NEXT}
            )
        raise AssertionError(f"unexpected request: {url}")

    first = _run(
        _source(handler).fetch(
            _cursor(),
            max_items=3,
            known_message_id=lambda message_id: message_id in known,
        )
    )
    assert [item.message_id for item in first.items] == [
        "<m5@example.com>",
        "<m6@example.com>",
        "<m7@example.com>",
    ]
    assert first.next_cursor is None

    known.update(item.message_id for item in first.items)
    second = _run(
        _source(handler).fetch(
            _cursor(),
            max_items=3,
            known_message_id=lambda message_id: message_id in known,
        )
    )
    assert [item.message_id for item in second.items] == [
        "<m8@example.com>",
        "<m9@example.com>",
    ]
    assert json.loads(second.next_cursor or "") == {
        "inbox": INBOX_NEXT,
        "junk": JUNK_NEXT,
    }


def test_known_message_skips_attachment_fetch() -> None:
    message = _message("<known@example.com>", has_attachments=True)

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "attachments" in url:
            raise AssertionError("attachments must not be fetched for known ids")
        if url == "https://graph.microsoft.com/inbox-delta":
            return httpx.Response(
                200,
                json={"value": [message], "@odata.deltaLink": INBOX_NEXT},
            )
        if url == "https://graph.microsoft.com/junk-delta":
            return httpx.Response(
                200, json={"value": [], "@odata.deltaLink": JUNK_NEXT}
            )
        raise AssertionError(f"unexpected request: {url}")

    result = _run(
        _source(handler).fetch(
            _cursor(),
            known_message_id=lambda message_id: message_id == "<known@example.com>",
        )
    )
    assert result.items == ()
    assert json.loads(result.next_cursor or "")["inbox"] == INBOX_NEXT


def test_410_rebuild_with_known_prefix_still_advances_cursor() -> None:
    rows = [_message(f"<r{index}@example.com>") for index in range(10)]
    known = {f"<r{index}@example.com>" for index in range(7)}

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://graph.microsoft.com/old-inbox":
            return httpx.Response(410, json={"error": "sync state gone"})
        if request.url.path == "/v1.0/me/mailFolders/inbox/messages/delta":
            return httpx.Response(
                200,
                json={"value": rows, "@odata.deltaLink": REBUILT_INBOX},
            )
        if url == "https://graph.microsoft.com/junk-delta":
            return httpx.Response(
                200, json={"value": [], "@odata.deltaLink": JUNK_NEXT}
            )
        raise AssertionError(f"unexpected request: {url}")

    result = _run(
        _source(handler, clock=lambda: 1_000_000.0).fetch(
            _cursor("https://graph.microsoft.com/old-inbox"),
            last_sync_at=None,
            max_items=3,
            known_message_id=lambda message_id: message_id in known,
        )
    )
    assert [item.message_id for item in result.items] == [
        "<r7@example.com>",
        "<r8@example.com>",
        "<r9@example.com>",
    ]
    assert json.loads(result.next_cursor or "") == {
        "inbox": REBUILT_INBOX,
        "junk": JUNK_NEXT,
    }


def test_max_items_caps_single_page_and_withholds_partial_cursor() -> None:
    rows = [_message(f"<m{index}@example.com>") for index in range(10)]

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://graph.microsoft.com/inbox-delta":
            return httpx.Response(
                200,
                json={"value": rows, "@odata.deltaLink": INBOX_NEXT},
            )
        if url == "https://graph.microsoft.com/junk-delta":
            return httpx.Response(
                200, json={"value": [], "@odata.deltaLink": JUNK_NEXT}
            )
        raise AssertionError(f"unexpected request: {url}")

    result = _run(_source(handler).fetch(_cursor(), max_items=3))
    assert [item.message_id for item in result.items] == [
        "<m0@example.com>",
        "<m1@example.com>",
        "<m2@example.com>",
    ]
    assert result.next_cursor is None


def test_max_items_stops_mid_second_page_without_delta_link() -> None:
    page_one = [_message("<p1a@example.com>"), _message("<p1b@example.com>")]
    page_two = [_message(f"<p2-{index}@example.com>") for index in range(10)]
    inbox_requests: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://graph.microsoft.com/inbox-delta-0":
            inbox_requests.append(url)
            return httpx.Response(
                200,
                json={
                    "value": page_one,
                    "@odata.nextLink": "https://graph.microsoft.com/inbox-page=2",
                },
            )
        if url == "https://graph.microsoft.com/inbox-page=2":
            inbox_requests.append(url)
            return httpx.Response(
                200,
                json={
                    "value": page_two,
                    "@odata.deltaLink": INBOX_NEXT,
                },
            )
        if url == "https://graph.microsoft.com/junk-delta":
            return httpx.Response(
                200, json={"value": [], "@odata.deltaLink": JUNK_NEXT}
            )
        raise AssertionError(f"unexpected request: {url}")

    result = _run(
        _source(handler).fetch(
            _cursor(
                "https://graph.microsoft.com/inbox-delta-0",
                "https://graph.microsoft.com/junk-delta",
            ),
            max_items=3,
        )
    )
    assert [item.message_id for item in result.items] == [
        "<p1a@example.com>",
        "<p1b@example.com>",
        "<p2-0@example.com>",
    ]
    assert len(inbox_requests) == 2
    assert result.next_cursor is None


def test_max_items_exactly_at_delta_link_advances_cursor() -> None:
    rows = [_message(f"<exact{index}@example.com>") for index in range(3)]

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://graph.microsoft.com/inbox-delta":
            return httpx.Response(
                200,
                json={"value": rows, "@odata.deltaLink": INBOX_NEXT},
            )
        if url == "https://graph.microsoft.com/junk-delta":
            return httpx.Response(
                200, json={"value": [], "@odata.deltaLink": JUNK_NEXT}
            )
        raise AssertionError(f"unexpected request: {url}")

    result = _run(_source(handler).fetch(_cursor(), max_items=3))
    assert len(result.items) == 3
    assert json.loads(result.next_cursor or "") == {
        "inbox": INBOX_NEXT,
        "junk": JUNK_NEXT,
    }


def test_incremental_page_without_links_does_not_advance_the_cursor() -> None:
    def handler(request):
        if request.url.path == "/inbox-delta":
            return httpx.Response(200, json={"value": [_message()]})
        return httpx.Response(200, json={"value": [], "@odata.deltaLink": JUNK_NEXT})

    result = _run(_source(handler).fetch(_cursor()))
    assert len(result.items) == 1
    assert result.next_cursor is None


@pytest.mark.parametrize(
    ("field", "link"),
    [
        ("@odata.nextLink", "https://foreign.example/page"),
        ("@odata.deltaLink", "http://graph.microsoft.com/page"),
        ("@odata.deltaLink", "/relative"),
        ("@odata.nextLink", "https://graph.microsoft.com@foreign.example/page"),
        ("cursor", "https://foreign.example/cursor"),
    ],
)
def test_untrusted_pagination_links_are_rejected(field, link) -> None:
    calls = []

    def handler(request):
        calls.append(request.url.host)
        return httpx.Response(200, json={"value": [], field: link})

    cursor = _cursor(link) if field == "cursor" else _cursor()
    with pytest.raises(SourceError, match="invalid_pagination_link"):
        _run(_source(handler).fetch(cursor))
    assert calls == ([] if field == "cursor" else ["graph.microsoft.com"])


@pytest.mark.parametrize("port", [8181, 8182])
def test_http_links_require_the_configured_test_origin(port) -> None:
    base = "http://127.0.0.1:8181"

    def handler(request):
        assert request.url.port == 8181
        if request.url.path.endswith("/delta"):
            return httpx.Response(200, json={"@odata.nextLink": f"http://127.0.0.1:{port}/page"})
        return httpx.Response(200, json={"@odata.deltaLink": f"{base}/cursor"})

    source = _source(handler, base_url=base)
    if port == 8181:
        assert json.loads(_run(source.fetch(None)).next_cursor) == {
            "inbox": f"{base}/cursor", "junk": f"{base}/cursor",
        }
    else:
        with pytest.raises(SourceError, match="invalid_pagination_link"):
            _run(source.fetch(None))


@pytest.mark.parametrize("attachments", [False, True])
def test_pagination_stops_at_page_limit(attachments) -> None:
    page_requests = []
    link = "https://graph.microsoft.com/page"

    def handler(request):
        if attachments and request.url.path == "/inbox-delta":
            return httpx.Response(200, json={"value": [_message(has_attachments=True)]})
        page_requests.append(request.url.path)
        return httpx.Response(200, json={"@odata.nextLink": link})

    reason = "attachment_page_limit" if attachments else "delta_page_limit"
    with pytest.raises(SourceError, match=reason):
        _run(_source(handler).fetch(_cursor()))
    assert len(page_requests) == MAX_PAGES
