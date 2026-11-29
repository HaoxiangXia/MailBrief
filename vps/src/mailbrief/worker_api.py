"""Bearer-authenticated Worker API client (PRD §5).

Only queue metadata and the pending bodies transit HTTP. The client validates
both response shapes with Pydantic and never logs a token, subject or body.
"""

from __future__ import annotations

from typing import Any

import httpx

from .config import Settings
from .models import (
    AckPayload,
    AckResponse,
    LatestBriefingResponse,
    PendingResponse,
)


class WorkerAPIError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


class WorkerAPI:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self._settings = settings
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(settings.api_timeout)
        )
        self._owns_client = client is None

    @property
    def base_url(self) -> str:
        return self._settings.api_base_url.rstrip("/")

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._settings.api_token}"}

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> "WorkerAPI":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def fetch_pending(self, limit: int | None = None) -> PendingResponse:
        limit = limit or self._settings.pending_limit
        url = f"{self.base_url}/api/emails/pending"
        try:
            response = await self._client.get(
                url, params={"limit": limit}, headers=self._headers()
            )
        except httpx.HTTPError as exc:
            raise WorkerAPIError(f"pending request failed: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise WorkerAPIError(
                f"pending request rejected: HTTP {response.status_code}",
                status=response.status_code,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise WorkerAPIError("pending response is not JSON", status=200) from exc
        try:
            return PendingResponse.model_validate(data)
        except Exception as exc:
            raise WorkerAPIError(f"pending response schema invalid: {type(exc).__name__}") from exc

    async def fetch_latest_briefing(self) -> LatestBriefingResponse:
        url = f"{self.base_url}/api/briefings/latest"
        try:
            response = await self._client.get(url, headers=self._headers())
        except httpx.HTTPError as exc:
            raise WorkerAPIError(
                f"latest briefing request failed: {type(exc).__name__}"
            ) from exc
        if response.status_code != 200:
            raise WorkerAPIError(
                f"latest briefing rejected: HTTP {response.status_code}",
                status=response.status_code,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise WorkerAPIError(
                "latest briefing response is not JSON", status=200
            ) from exc
        try:
            return LatestBriefingResponse.model_validate(data)
        except Exception as exc:
            raise WorkerAPIError(
                f"latest briefing schema invalid: {type(exc).__name__}"
            ) from exc

    async def ack(self, payload: AckPayload) -> AckResponse:
        url = f"{self.base_url}/api/emails/ack"
        body: dict[str, Any] = payload.model_dump(mode="json", exclude_none=True)
        try:
            response = await self._client.post(
                url, json=body, headers=self._headers()
            )
        except httpx.HTTPError as exc:
            raise WorkerAPIError(f"ack request failed: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise WorkerAPIError(
                f"ack rejected: HTTP {response.status_code}",
                status=response.status_code,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise WorkerAPIError("ack response is not JSON", status=200) from exc
        try:
            ack_response = AckResponse.model_validate(data)
        except Exception as exc:
            raise WorkerAPIError(f"ack response schema invalid: {type(exc).__name__}") from exc
        if not ack_response.ok:
            raise WorkerAPIError("ack response ok=false", status=200)
        if ack_response.briefing_id != payload.briefing.id:
            raise WorkerAPIError("ack response briefing_id mismatch", status=200)
        return ack_response
