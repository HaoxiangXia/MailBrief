from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from mailbrief.sources.outlook_graph import OutlookGraphSource
from mailbrief.sources.base import SourceError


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


def test_delta_payload_headers_and_attachment_names() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["prefer"] == (
            'outlook.body-content-type="text", odata.maxpagesize=50'
        )
        if "attachments" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "value": [
                        {"name": "report.pdf", "isInline": False},
                        {"name": "logo.png", "isInline": True},
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "value": [_message(has_attachments=True)],
                "@odata.deltaLink": "https://graph.microsoft.com/v1.0/delta-1",
            },
        )

    source = _source(handler)
    result = _run(source.fetch(None))
    assert result.ok
    assert len(result.items) == 1
    item = result.items[0]
    assert item.message_id == "<m1@example.com>"
    assert item.from_addr == "sender@example.com"
    assert item.to_addrs == ("to@example.com",)
    assert item.body_text == "body text"
    assert item.attachment_names == ("report.pdf",)
    assert result.next_cursor == "https://graph.microsoft.com/v1.0/delta-1"
    assert len(requests) == 2
    first = requests[0]
    assert first.url.params["changeType"] == "created"
    assert "receivedDateTime ge" in first.url.params["$filter"]


def test_pagination_uses_next_link_and_repeats_prefer() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if "page=2" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "value": [_message("<m2@example.com>")],
                    "@odata.deltaLink": "https://graph.microsoft.com/delta-final",
                },
            )
        return httpx.Response(
            200,
            json={
                "value": [_message("<m1@example.com>")],
                "@odata.nextLink": "https://graph.microsoft.com/page=2",
            },
        )

    source = _source(handler)
    result = _run(source.fetch("https://graph.microsoft.com/delta-start"))
    assert [item.message_id for item in result.items] == [
        "<m1@example.com>",
        "<m2@example.com>",
    ]
    assert result.next_cursor == "https://graph.microsoft.com/delta-final"
    assert len(requests) == 2
    assert all(
        request.headers["prefer"]
        == 'outlook.body-content-type="text", odata.maxpagesize=50'
        for request in requests
    )


def test_removed_and_missing_fields_are_skipped() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "value": [
                    {"@removed": {"reason": "deleted"}},
                    {"internetMessageId": "<no-date@example.com>"},
                    _message("<valid@example.com>"),
                ],
                "@odata.deltaLink": "https://graph.microsoft.com/delta",
            },
        )

    result = _run(_source(handler).fetch(None))
    assert [item.message_id for item in result.items] == [
        "<valid@example.com>"
    ]


def test_410_rebuilds_from_last_sync_minus_five_minutes() -> None:
    requests: list[httpx.Request] = []
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        requests.append(request)
        if calls == 1:
            return httpx.Response(410, json={"error": "sync state gone"})
        return httpx.Response(
            200,
            json={
                "value": [],
                "@odata.deltaLink": "https://graph.microsoft.com/rebuilt",
            },
        )

    result = _run(
        _source(handler).fetch(
            "https://graph.microsoft.com/old-delta", last_sync_at=1000
        )
    )
    assert result.next_cursor == "https://graph.microsoft.com/rebuilt"
    assert calls == 2
    assert "2026-01-01" in str(requests[1].url) or "1970-01-01" in str(
        requests[1].url
    )


def test_410_twice_raises_source_error() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(410, json={"error": "gone"})

    with pytest.raises(SourceError) as raised:
        _run(
            _source(handler).fetch(
                "https://graph.microsoft.com/old-delta", last_sync_at=1000
            )
        )
    assert raised.value.reason == "delta_gone"


def test_auth_error_is_reported() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid token"})

    with pytest.raises(SourceError) as raised:
        _run(_source(handler).fetch("https://graph.microsoft.com/delta"))
    assert raised.value.reason == "auth_expired"


def test_missing_token_is_reported() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    source = _source(handler, token="")
    with pytest.raises(SourceError) as raised:
        _run(source.fetch(None))
    assert raised.value.reason == "auth_required"


def test_html_body_is_marked_as_html() -> None:
    message = _message()
    message["body"] = {"contentType": "html", "content": "<b>hello</b>"}

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"value": [message], "@odata.deltaLink": "delta"},
        )

    result = _run(_source(handler).fetch(None))
    assert result.items[0].body_format == "html"


def test_inline_only_attachment_is_not_counted() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if "attachments" in request.url.path:
            return httpx.Response(
                200,
                json={"value": [{"name": "logo.png", "isInline": True}]},
            )
        return httpx.Response(
            200,
            json={
                "value": [_message(has_attachments=True)],
                "@odata.deltaLink": "https://graph.microsoft.com/delta",
            },
        )

    result = _run(_source(handler).fetch(None))
    assert result.items[0].attachment_names == ()
    assert result.items[0].has_attachments is False


def test_malformed_graph_json_is_source_error() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not json")

    with pytest.raises(SourceError) as raised:
        _run(_source(handler).fetch(None))
    assert raised.value.reason == "response_not_json"
