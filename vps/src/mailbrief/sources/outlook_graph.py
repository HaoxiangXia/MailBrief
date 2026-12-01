"""Outlook.com Microsoft Graph delta source."""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from typing import Any, Callable
from urllib.parse import quote, urlencode

import httpx

from .base import EmailItem, SourceError, SourceFetchResult

logger = logging.getLogger(__name__)

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
SELECT = (
    "id,internetMessageId,subject,from,toRecipients,"
    "receivedDateTime,hasAttachments,body"
)
PREFER = 'outlook.body-content-type="text", odata.maxpagesize=50'
REQUEST_TIMEOUT = 60.0
FOLDERS: tuple[tuple[str, str], ...] = (
    ("inbox", "inbox"),
    ("junk", "junkemail"),
)


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise SourceError("outlook", "response_not_json") from exc
    if not isinstance(payload, dict):
        raise SourceError("outlook", "response_not_object")
    return payload


def _parse_cursor(cursor: str | None) -> dict[str, str | None]:
    if not cursor or not cursor.strip():
        return {key: None for key, _folder in FOLDERS}
    stripped = cursor.strip()
    if stripped.startswith("{"):
        try:
            payload = json.loads(stripped)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            return {
                key: str(payload[key]) if payload.get(key) else None
                for key, _folder in FOLDERS
            }
    # Legacy plain-string cursor is the Inbox deltaLink; Junk initializes lazily.
    return {"inbox": cursor, "junk": None}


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

    def _delta_url(self, folder: str, *, select: str) -> str:
        query = urlencode(
            {
                "changeType": "created",
                "$select": select,
            }
        )
        return f"{self._base_url}/me/mailFolders/{folder}/messages/delta?{query}"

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
        *,
        min_received_at: int | None = None,
    ) -> EmailItem | None:
        raw_id = row.get("id")
        row_id = str(raw_id).strip() if raw_id is not None else ""
        if "@removed" in row:
            logger.debug("outlook: skipping @removed delta row id=%s", row_id or raw_id)
            return None

        raw_message_id = row.get("internetMessageId")
        message_id = str(raw_message_id).strip() if raw_message_id is not None else ""
        if not message_id:
            if not row_id:
                logger.warning(
                    "outlook: skipping message missing both internetMessageId and id"
                )
                return None
            message_id = f"graph:{row_id}"
            logger.warning(
                "outlook: message missing internetMessageId, using fallback id=%s",
                row_id,
            )

        received = row.get("receivedDateTime")
        if received is None or not str(received).strip():
            received_at = int(self._clock())
            logger.warning(
                "outlook: message missing receivedDateTime, using current time id=%s",
                row_id,
            )
        else:
            try:
                received_at = int(
                    datetime.fromisoformat(
                        str(received).strip().replace("Z", "+00:00")
                    ).timestamp()
                )
            except ValueError:
                received_at = int(self._clock())
                logger.warning(
                    "outlook: message has unparsable receivedDateTime=%r, using current time id=%s",
                    received,
                    row_id,
                )

        if min_received_at is not None and received_at < min_received_at:
            return None

        from_obj = row.get("from") or {}
        from_email = from_obj.get("emailAddress") or {}
        to_addrs = tuple(
            str((recipient.get("emailAddress") or {}).get("address") or "")
            for recipient in (row.get("toRecipients") or [])
            if (recipient.get("emailAddress") or {}).get("address")
        )
        body = row.get("body") or {}
        content = body.get("content") or ""
        content_type = str(body.get("contentType") or "text").lower()
        names = (
            await self._attachment_names(client, token, row_id)
            if row_id and bool(row.get("hasAttachments"))
            else ()
        )
        return EmailItem(
            account=self.account,
            message_id=message_id,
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
            source_uid=row_id,
        )

    async def _fetch_folder(
        self,
        client: httpx.AsyncClient,
        token: str,
        folder: str,
        delta_link: str | None,
        *,
        last_sync_at: int | None,
    ) -> tuple[list[EmailItem], str | None]:
        rebuilt = False
        items: list[EmailItem] = []
        next_link = delta_link
        if delta_link is None:
            collect_items = False
            min_received_at: int | None = None
            url: str | None = self._delta_url(folder, select="id")
        else:
            collect_items = True
            min_received_at = None
            url = delta_link

        while url:
            response = await self._request(client, url, token)
            if response.status_code == 410:
                if rebuilt:
                    raise SourceError("outlook", "delta_gone")
                rebuilt = True
                items.clear()
                next_link = None
                if delta_link is None:
                    collect_items = False
                    min_received_at = None
                    url = self._delta_url(folder, select="id")
                else:
                    collect_items = True
                    min_received_at = max(
                        0, (last_sync_at or int(self._clock())) - 300
                    )
                    url = self._delta_url(folder, select=SELECT)
                continue
            if response.status_code in (401, 403):
                raise SourceError("outlook", "auth_expired")
            if response.status_code != 200:
                raise SourceError("outlook", f"http_{response.status_code}")
            data = _json(response)
            if collect_items:
                for row in data.get("value", []):
                    item = await self._parse_message(
                        client,
                        token,
                        row,
                        min_received_at=min_received_at,
                    )
                    if item is not None:
                        items.append(item)
            returned_delta = data.get("@odata.deltaLink")
            if returned_delta:
                next_link = str(returned_delta)
            url = data.get("@odata.nextLink")

        return items, next_link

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

        folder_cursors = _parse_cursor(cursor)
        client = self._client or httpx.AsyncClient(
            timeout=httpx.Timeout(REQUEST_TIMEOUT)
        )
        owns_client = self._client is None
        all_items: list[EmailItem] = []
        new_cursors: dict[str, str | None] = {}
        try:
            for cursor_key, folder_name in FOLDERS:
                folder_items, new_link = await self._fetch_folder(
                    client,
                    token,
                    folder_name,
                    folder_cursors[cursor_key],
                    last_sync_at=last_sync_at,
                )
                all_items.extend(folder_items)
                new_cursors[cursor_key] = new_link
            return SourceFetchResult(
                account=self.account,
                items=tuple(all_items),
                next_cursor=json.dumps(new_cursors),
                last_sync_at=int(self._clock()),
            )
        finally:
            if owns_client:
                await client.aclose()


__all__ = ["FOLDERS", "GRAPH_BASE", "OutlookGraphSource", "PREFER"]
