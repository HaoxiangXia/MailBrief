"""Outlook.com Microsoft Graph delta source."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime
from typing import Any, Callable
from urllib.parse import quote, urlencode

import httpx

from .base import EmailItem, KnownMessageId, SourceError, SourceFetchResult

logger = logging.getLogger(__name__)

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
SELECT = (
    "id,internetMessageId,subject,from,toRecipients,"
    "receivedDateTime,hasAttachments,body"
)
PREFER = 'outlook.body-content-type="text", odata.maxpagesize=50'
REQUEST_TIMEOUT = 60.0
MAX_PAGES = 50
MAX_BODY_CHARS = 64 * 1024
GONE_FALLBACK_SECONDS = 86400
GONE_OVERLAP_SECONDS = 300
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
        self._base_origin = self._origin(httpx.URL(self._base_url))
        self._clock = clock

    def _headers(self, token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Prefer": PREFER,
        }

    def _delta_url(self, folder: str) -> str:
        query = urlencode(
            {
                "changeType": "created",
                "$select": SELECT,
            }
        )
        return f"{self._base_url}/me/mailFolders/{folder}/messages/delta?{query}"

    @staticmethod
    def _origin(url: httpx.URL) -> tuple[str, str, int | None]:
        return url.scheme, url.host, url.port

    def _pagination_link(self, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise SourceError("outlook", "invalid_pagination_link")
        try:
            url = httpx.URL(value)
        except httpx.InvalidURL as exc:
            raise SourceError("outlook", "invalid_pagination_link") from exc
        origin = self._origin(url)
        if (
            url.is_absolute_url
            and not url.userinfo
            and url.scheme in {"http", "https"}
            and (origin == self._base_origin or origin == ("https", "graph.microsoft.com", None))
        ):
            return value
        raise SourceError("outlook", "invalid_pagination_link")

    async def _request(
        self, client: httpx.AsyncClient, url: str, token: str
    ) -> httpx.Response:
        try:
            return await client.get(url, headers=self._headers(token), follow_redirects=False)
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
        names: list[str] = []
        for _ in range(MAX_PAGES):
            response = await self._request(client, url, token)
            if response.status_code == 404:
                return ()
            if response.status_code != 200:
                raise SourceError("outlook", f"attachments_http_{response.status_code}")
            data = _json(response)
            for attachment in data.get("value", []):
                if attachment.get("isInline") is True:
                    continue
                name = attachment.get("name")
                if name:
                    names.append(str(name))
            next_page = self._pagination_link(data.get("@odata.nextLink"))
            if next_page is None:
                return tuple(names)
            url = next_page
        raise SourceError("outlook", "attachment_page_limit")

    async def _parse_message(
        self,
        client: httpx.AsyncClient,
        token: str,
        row: dict[str, Any],
        *,
        min_received_at: int | None = None,
        known_message_id: KnownMessageId | None = None,
        seen: set[str] | None = None,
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

        # Already stored or repeated within this batch: skip before touching
        # attachments/body so capped re-reads still reach the delta end.
        if known_message_id is not None and known_message_id(message_id):
            return None
        if seen is not None:
            if message_id in seen:
                return None
            seen.add(message_id)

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
        content = str(body.get("content") or "")
        content_type = str(body.get("contentType") or "text").lower()
        is_truncated = len(content) > MAX_BODY_CHARS
        if is_truncated:
            content = content[:MAX_BODY_CHARS]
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
            body_text=content,
            body_format="html" if content_type == "html" else "text",
            has_attachments=bool(names),
            attachment_names=names,
            size=0,
            source_uid=row_id,
            is_truncated=is_truncated,
        )

    async def _fetch_folder(
        self,
        client: httpx.AsyncClient,
        token: str,
        folder: str,
        delta_link: str | None,
        *,
        last_sync_at: int | None,
        max_items: int | None = None,
        known_message_id: KnownMessageId | None = None,
    ) -> tuple[list[EmailItem], str | None]:
        rebuilt = False
        items: list[EmailItem] = []
        seen: set[str] = set()
        collect_items = delta_link is not None
        min_received_at: int | None = None
        url = self._pagination_link(delta_link) or self._delta_url(folder)

        for _ in range(MAX_PAGES):
            response = await self._request(client, url, token)
            if response.status_code == 410:
                if rebuilt:
                    raise SourceError("outlook", "delta_gone")
                rebuilt = True
                items.clear()
                seen.clear()
                if collect_items:
                    if last_sync_at:
                        min_received_at = max(
                            0, int(last_sync_at) - GONE_OVERLAP_SECONDS
                        )
                    else:
                        min_received_at = max(
                            0,
                            int(self._clock()) - GONE_FALLBACK_SECONDS,
                        )
                url = self._delta_url(folder)
                continue
            if response.status_code in (401, 403):
                raise SourceError("outlook", "auth_expired")
            if response.status_code != 200:
                raise SourceError("outlook", f"http_{response.status_code}")
            data = _json(response)
            next_page = self._pagination_link(data.get("@odata.nextLink"))
            returned_delta = self._pagination_link(data.get("@odata.deltaLink"))
            if collect_items:
                # Parse each page in place and drop the raw payload before the
                # next request so history pages never accumulate as dicts.
                rows = data.get("value") or []
                for index, row in enumerate(rows):
                    item = await self._parse_message(
                        client,
                        token,
                        row,
                        min_received_at=min_received_at,
                        known_message_id=known_message_id,
                        seen=seen,
                    )
                    if item is None:
                        continue
                    items.append(item)
                    if max_items is not None and len(items) >= max_items:
                        if index + 1 < len(rows) or next_page:
                            # Stopped mid-set: a deltaLink here would skip mail.
                            return items, None
                        break
            if next_page is None:
                return items, returned_delta
            url = next_page
        raise SourceError("outlook", "delta_page_limit")

    async def fetch(
        self,
        cursor: str | None,
        *,
        uidvalidity: str | None = None,
        last_sync_at: int | None = None,
        max_items: int | None = None,
        known_message_id: KnownMessageId | None = None,
    ) -> SourceFetchResult:
        del uidvalidity
        if max_items is not None and max_items <= 0:
            return SourceFetchResult(
                account=self.account,
                next_cursor=cursor,
                last_sync_at=int(self._clock()),
            )
        try:
            # msal may issue a blocking HTTP refresh; keep the loop responsive.
            token = await asyncio.to_thread(self._token_provider)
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
        truncated = False
        try:
            for cursor_key, folder_name in FOLDERS:
                folder_items, new_link = await self._fetch_folder(
                    client,
                    token,
                    folder_name,
                    folder_cursors[cursor_key],
                    last_sync_at=last_sync_at,
                    max_items=max_items,
                    known_message_id=known_message_id,
                )
                all_items.extend(folder_items)
                new_cursors[cursor_key] = new_link
                if new_link is None:
                    truncated = True
            return SourceFetchResult(
                account=self.account,
                items=tuple(all_items),
                # A folder that hit max_items never yields a deltaLink; keeping
                # the whole-source cursor unchanged avoids skipping its mail.
                next_cursor=None if truncated else json.dumps(new_cursors),
                last_sync_at=int(self._clock()),
            )
        finally:
            if owns_client:
                await client.aclose()

    async def fetch_item(self, source_item_id: str) -> EmailItem | None:
        """Re-fetch one message by Graph id; `None` means it was deleted."""
        item_id = str(source_item_id or "").strip()
        if not item_id:
            return None
        try:
            token = await asyncio.to_thread(self._token_provider)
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
        url = (
            f"{self._base_url}/me/messages/{quote(item_id, safe='')}"
            f"?{urlencode({'$select': SELECT})}"
        )
        try:
            response = await self._request(client, url, token)
            if response.status_code in (404, 410):
                return None
            if response.status_code in (401, 403):
                raise SourceError("outlook", "auth_expired")
            if response.status_code != 200:
                raise SourceError("outlook", f"http_{response.status_code}")
            row = _json(response)
            if not isinstance(row, dict) or "@removed" in row:
                return None
            return await self._parse_message(client, token, row)
        finally:
            if owns_client:
                await client.aclose()

    # Compatibility aliases for callers that describe the same operation.
    fetch_by_item_id = fetch_item
    fetch_by_source_item_id = fetch_item
    fetch_by_id = fetch_item
    refetch = fetch_item
    fetch_raw = fetch_item
    fetch_raw_email = fetch_item


__all__ = [
    "FOLDERS",
    "GONE_FALLBACK_SECONDS",
    "GONE_OVERLAP_SECONDS",
    "GRAPH_BASE",
    "MAX_BODY_CHARS",
    "OutlookGraphSource",
    "PREFER",
]
