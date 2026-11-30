"""Outlook.com Microsoft Graph delta source."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import quote, urlencode

import httpx

from .base import EmailItem, SourceError, SourceFetchResult

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
SELECT = (
    "id,internetMessageId,subject,from,toRecipients,"
    "receivedDateTime,hasAttachments,body"
)
PREFER = 'outlook.body-content-type="text", odata.maxpagesize=50'
REQUEST_TIMEOUT = 60.0


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise SourceError("outlook", "response_not_json") from exc
    if not isinstance(payload, dict):
        raise SourceError("outlook", "response_not_object")
    return payload


class OutlookGraphSource:
    account = "outlook"
    protocol = "graph_delta"

    def __init__(
        self,
        token_provider: Callable[[], str],
        *,
        http_client: httpx.AsyncClient | None = None,
        base_url: str = GRAPH_BASE,
        clock: Callable[[], float] = time.time,
    ):
        self._token_provider = token_provider
        self._client = http_client
        self._base_url = base_url.rstrip("/")
        self._clock = clock

    def _headers(self, token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Prefer": PREFER,
        }

    def _initial_url(self, anchor: int | None) -> str:
        seconds = anchor if anchor is not None else int(self._clock())
        since = datetime.fromtimestamp(seconds, timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        query = urlencode(
            {
                "changeType": "created",
                "$filter": f"receivedDateTime ge {since}",
                "$select": SELECT,
            }
        )
        return f"{self._base_url}/me/mailFolders('Inbox')/messages/delta?{query}"

    async def _request(
        self, client: httpx.AsyncClient, url: str, token: str
    ) -> httpx.Response:
        try:
            return await client.get(url, headers=self._headers(token))
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise SourceError("outlook", "transport_error") from exc

    async def _attachment_names(
        self,
        client: httpx.AsyncClient,
        token: str,
        message_id: str,
    ) -> tuple[str, ...]:
        url = (
            f"{self._base_url}/me/messages/{quote(str(message_id), safe='')}"
            "/attachments?$select=name,isInline"
        )
        response = await self._request(client, url, token)
        if response.status_code != 200:
            raise SourceError("outlook", f"attachments_http_{response.status_code}")
        names: list[str] = []
        for attachment in _json(response).get("value", []):
            if attachment.get("isInline") is True:
                continue
            name = attachment.get("name")
            if name:
                names.append(str(name))
        return tuple(names)

    async def _parse_message(
        self,
        client: httpx.AsyncClient,
        token: str,
        row: dict[str, Any],
    ) -> EmailItem | None:
        if "@removed" in row:
            return None
        message_id = row.get("internetMessageId")
        received = row.get("receivedDateTime")
        if not message_id or not received:
            return None

        try:
            received_at = int(
                datetime.fromisoformat(
                    str(received).replace("Z", "+00:00")
                ).timestamp()
            )
        except ValueError:
            return None

        from_obj = row.get("from") or {}
        from_email = (from_obj.get("emailAddress") or {})
        to_addrs = tuple(
            str((recipient.get("emailAddress") or {}).get("address") or "")
            for recipient in (row.get("toRecipients") or [])
            if (recipient.get("emailAddress") or {}).get("address")
        )
        body = row.get("body") or {}
        content = body.get("content") or ""
        content_type = str(body.get("contentType") or "text").lower()
        names = (
            await self._attachment_names(client, token, str(row.get("id") or ""))
            if bool(row.get("hasAttachments"))
            else ()
        )
        return EmailItem(
            account=self.account,
            message_id=str(message_id),
            from_addr=str(from_email.get("address") or ""),
            from_name=from_email.get("name"),
            to_addrs=to_addrs,
            subject=row.get("subject"),
            received_at=received_at,
            body_text=str(content),
            body_format="html" if content_type == "html" else "text",
            has_attachments=bool(names),
            attachment_names=names,
            size=0,
            source_uid=str(row.get("id") or ""),
        )

    async def fetch(
        self,
        cursor: str | None,
        *,
        uidvalidity: str | None = None,
        last_sync_at: int | None = None,
    ) -> SourceFetchResult:
        del uidvalidity
        try:
            token = self._token_provider()
        except SourceError:
            raise
        except Exception as exc:
            raise SourceError("outlook", "auth_required") from exc
        if not token:
            raise SourceError("outlook", "auth_required")

        client = self._client or httpx.AsyncClient(
            timeout=httpx.Timeout(REQUEST_TIMEOUT)
        )
        owns_client = self._client is None
        rebuilt = False
        items: list[EmailItem] = []
        next_cursor = cursor
        anchor = (
            max(0, last_sync_at - 300)
            if cursor is None and last_sync_at is not None
            else None
        )
        url = cursor or self._initial_url(anchor)
        try:
            while url:
                response = await self._request(client, url, token)
                if response.status_code == 410:
                    if rebuilt:
                        raise SourceError("outlook", "delta_gone")
                    rebuilt = True
                    items.clear()
                    next_cursor = None
                    anchor = max(0, (last_sync_at or int(self._clock())) - 300)
                    url = self._initial_url(anchor)
                    continue
                if response.status_code in (401, 403):
                    raise SourceError("outlook", "auth_expired")
                if response.status_code != 200:
                    raise SourceError(
                        "outlook", f"http_{response.status_code}"
                    )
                data = _json(response)
                for row in data.get("value", []):
                    item = await self._parse_message(client, token, row)
                    if item is not None:
                        items.append(item)
                delta_link = data.get("@odata.deltaLink")
                if delta_link:
                    next_cursor = str(delta_link)
                url = data.get("@odata.nextLink")
            return SourceFetchResult(
                account=self.account,
                items=tuple(items),
                next_cursor=next_cursor,
                last_sync_at=int(self._clock()),
            )
        finally:
            if owns_client:
                await client.aclose()


__all__ = ["GRAPH_BASE", "OutlookGraphSource", "PREFER"]
