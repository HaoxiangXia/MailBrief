from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import httpx
import pytest

from mailbrief.sources.base import SourceError
from mailbrief.sources.outlook_graph import PREFER, SELECT, OutlookGraphSource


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
    token: str = "token",
    clock=lambda: 1000.0,
) -> OutlookGraphSource:
    return OutlookGraphSource(
        lambda: token,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        clock=clock,
    )


def _run(coro):
    return asyncio.run(coro)


def test_first_run_initializes_both_folders_with_id_only_and_no_filter() -> None:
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
        assert init_req.url.params["$select"] == "id"
        assert "$filter" not in init_req.url.params
        assert "+" not in init_req.url.query.decode("ascii")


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
            assert request.url.params["$select"] == "id"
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


def test_attachment_names_and_inline_only_filtered_in_incremental_path() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "graph-%3Cm1%40example.com%3E/attachments" in url:
            return httpx.Response(
                200,
                json={
                    "value": [
                        {"name": "report.pdf", "isInline": False},
                        {"name": "logo.png", "isInline": True},
                    ]
                },
            )
        if "graph-%3Cj1%40example.com%3E/attachments" in url:
            return httpx.Response(
                200,
                json={"value": [{"name": "pixel.png", "isInline": True}]},
            )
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
    assert inbox_item.attachment_names == ("report.pdf",)
    assert inbox_item.has_attachments is True
    assert junk_item.attachment_names == ()
    assert junk_item.has_attachments is False


def test_html_body_is_marked_as_html() -> None:
    message = _message()
    message["body"] = {"contentType": "html", "content": "<b>hello</b>"}

    async def handler(request: httpx.Request) -> httpx.Response:
        if "junk" in str(request.url):
            return httpx.Response(
                200, json={"value": [], "@odata.deltaLink": "junk-delta-2"}
            )
        return httpx.Response(
            200,
            json={"value": [message], "@odata.deltaLink": "inbox-delta-2"},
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
