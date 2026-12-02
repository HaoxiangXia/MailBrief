"""Telegram Bot API delivery with HTML escaping and plain-text fallback.

PRD §3.2 F2.4:
- every dynamic value is escaped by the renderer with `html.escape`; this
  module sends `parse_mode="HTML"` and never uses Markdown;
- chunks are sent sequentially; a delivery only succeeds after every chunk
  has returned 200 (the pipeline commits to local SQLite only then);
- HTTP 429 is retried twice at most; HTTP 400 HTML parsing errors retry the
  same chunk in plain text;
- no message text or bot token is logged.

The client is a thin `httpx.AsyncClient` wrapper (no Telegram framework), so
the resident bot stays small.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
from dataclasses import dataclass
from typing import Any

import httpx

from .config import Settings

logger = logging.getLogger(__name__)

CHUNK_LIMIT = 3500
_TAG_RE = re.compile(r"<[^>]+>")
_HTML_ERROR_RE = re.compile(r"can't parse entities|can't find end of .*entity", re.I)


class TelegramError(RuntimeError):
    """A delivery step failed. `reason` is safe to log and to report as an error."""

    def __init__(self, reason: str, *, status: int | None = None):
        super().__init__(reason)
        self.reason = reason
        self.status = status


@dataclass(frozen=True)
class SendResult:
    status: int
    fallback: bool = False


def strip_html_tags(text: str) -> str:
    """Remove renderer tags, then unescape entities (Telegram plain mode)."""
    return html.unescape(_TAG_RE.sub("", text))


def _units(text: str) -> int:
    return sum(2 if ord(char) > 0xFFFF else 1 for char in text)


def _fits(text: str, limit: int) -> bool:
    return len(text) <= limit and _units(text) <= limit


def split_plain_text(text: str, limit: int = CHUNK_LIMIT) -> list[str]:
    """Split plain text on line/word boundaries with a hard-cut fallback."""
    if not text:
        return [""]
    pieces: list[str] = []
    rest = text
    while rest:
        if _fits(rest, limit):
            pieces.append(rest)
            break
        lo, hi = 1, min(len(rest), limit)
        best = 1
        while lo <= hi:
            mid = (lo + hi) // 2
            if _fits(rest[:mid], limit):
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        window = max(0, best - 240)
        cut = max(rest.rfind("\n", window, best), rest.rfind(" ", window, best))
        if cut > 0 and cut >= best // 2:
            best = cut + 1
        pieces.append(rest[:best])
        rest = rest[best:]
    return pieces


class TelegramClient:
    def __init__(
        self,
        settings: Settings,
        client: httpx.AsyncClient | None = None,
    ):
        self._settings = settings
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(settings.telegram_timeout)
        )
        self._owns_client = client is None
        self._base = settings.telegram_api_base.rstrip("/")

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> "TelegramClient":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    def _url(self, method: str) -> str:
        # The token is part of the URL by Telegram's design. Callers must not
        # log this string; only status/reason strings are logged.
        return f"{self._base}/bot{self._settings.telegram_bot_token}/{method}"

    def _chat_id(self) -> str | int:
        raw = str(self._settings.telegram_chat_id or "")
        if re.fullmatch(r"-?\d+", raw):
            return int(raw)
        return raw

    async def _post(
        self, method: str, payload: dict[str, Any], *, timeout: float | None = None
    ) -> tuple[int, dict[str, Any] | None]:
        request_options = {} if timeout is None else {"timeout": timeout}
        for attempt in range(3):
            try:
                response = await self._client.post(
                    self._url(method), json=payload, **request_options
                )
            except httpx.HTTPError as exc:
                raise TelegramError("telegram_transport_error") from exc
            try:
                data = response.json()
            except ValueError:
                data = None
            else:
                if not isinstance(data, dict):
                    data = {}
            status = response.status_code
            if status != 429 or attempt == 2:
                return status, data
            parameters = (data or {}).get("parameters")
            retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
            delay = retry_after if type(retry_after) is int and retry_after >= 0 else 1
            await asyncio.sleep(min(delay, 15))

    async def send_message(
        self,
        text: str,
        *,
        chat_id: str | int | None = None,
        parse_mode: str | None = "HTML",
    ) -> SendResult:
        visible = strip_html_tags(text) if parse_mode == "HTML" else text
        if not visible.strip():
            raise TelegramError("telegram_empty_chunk")
        payload: dict[str, Any] = {
            "chat_id": self._chat_id() if chat_id is None else chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        status, data = await self._post("sendMessage", payload)
        data = data or {}
        if status == 200 and data.get("ok") is True:
            return SendResult(status=200)
        if status == 200:
            raise TelegramError("telegram_not_ok", status=200)
        description = data.get("description")
        if status == 400 and parse_mode == "HTML" and isinstance(description, str):
            if _HTML_ERROR_RE.search(description):
                raise TelegramError("telegram_html_parse_error", status=400)
        raise TelegramError(f"telegram_http_{status}", status=status)

    async def send_html_chunk(
        self, text: str, *, chat_id: str | int | None = None
    ) -> SendResult:
        try:
            result = await self.send_message(text, chat_id=chat_id, parse_mode="HTML")
            logger.info(
                "telegram: chunk sent chars=%d status=200 fallback=0", len(text)
            )
            return result
        except TelegramError as exc:
            if exc.reason != "telegram_html_parse_error":
                logger.warning(
                    "telegram: chunk failed chars=%d status=%s", len(text), exc.status
                )
                raise
            plain = strip_html_tags(text)
            logger.info(
                "telegram: HTTP 400, plain fallback chars=%d", len(plain)
            )
            try:
                result = await self.send_message(
                    plain, chat_id=chat_id, parse_mode=None
                )
            except TelegramError:
                logger.warning("telegram: plain fallback failed")
                raise
            return SendResult(status=200, fallback=True)

    async def send_chunks(
        self,
        chunks: list[str],
        *,
        chat_id: str | int | None = None,
    ) -> list[SendResult]:
        results: list[SendResult] = []
        total = len(chunks)
        for index, chunk in enumerate(chunks, start=1):
            if not strip_html_tags(chunk).strip():
                continue
            if not _fits(chunk, CHUNK_LIMIT):
                raise TelegramError("telegram_chunk_too_large", status=None)
            logger.info("telegram: sending chunk=%d/%d", index, total)
            results.append(await self.send_html_chunk(chunk, chat_id=chat_id))
        return results

    async def send_plain(
        self,
        text: str,
        *,
        chat_id: str | int | None = None,
        limit: int = CHUNK_LIMIT,
    ) -> list[SendResult]:
        results: list[SendResult] = []
        chunks = split_plain_text(strip_html_tags(text), limit)
        for chunk in chunks:
            if not chunk.strip():
                continue
            results.append(
                await self.send_message(chunk, chat_id=chat_id, parse_mode=None)
            )
        return results

    async def get_updates(
        self, *, offset: int = 0, timeout: int = 25
    ) -> list[dict[str, Any]]:
        payload = {
            "offset": offset,
            "timeout": timeout,
            "allowed_updates": ["message"],
        }
        status, data = await self._post("getUpdates", payload, timeout=max(timeout + 10, 15))
        if data is None and status == 200:
            raise TelegramError("telegram_response_not_json")
        if status != 200 or not data or data.get("ok") is not True:
            raise TelegramError(
                f"telegram_http_{status}", status=status
            )
        result = data.get("result")
        if not isinstance(result, list):
            raise TelegramError("telegram_updates_shape")
        return [item for item in result if isinstance(item, dict)]


__all__ = [
    "CHUNK_LIMIT",
    "SendResult",
    "TelegramClient",
    "TelegramError",
    "split_plain_text",
    "strip_html_tags",
]
