"""Outlook.com device-code auth and atomic MSAL token cache."""

from __future__ import annotations

import os
import tempfile
import threading
from pathlib import Path

SCOPES = ("Mail.Read",)
CONSUMERS_AUTHORITY = "https://login.microsoftonline.com/consumers"


class OutlookAuthRequired(RuntimeError):
    pass


class OutlookTokenCache:
    """MSAL token cache persisted atomically with mode 0600."""

    def __init__(
        self,
        client_id: str,
        token_path: str | Path,
        *,
        authority: str = CONSUMERS_AUTHORITY,
    ):
        import msal

        self.client_id = client_id
        self.path = Path(token_path)
        self.authority = authority
        # The cache is mutated from worker threads (asyncio.to_thread) and must
        # never be serialized while another thread is mutating it.
        self._lock = threading.RLock()
        self._cache = msal.SerializableTokenCache()
        if self.path.exists():
            try:
                self._cache.deserialize(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        self._app = msal.PublicClientApplication(
            client_id,
            authority=authority,
            token_cache=self._cache,
        )

    def _save_if_changed(self) -> None:
        with self._lock:
            self._save_if_changed_locked()

    def _save_if_changed_locked(self) -> None:
        if not self._cache.has_state_changed:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temporary = tempfile.mkstemp(
            prefix=".outlook_token.", dir=self.path.parent
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(self._cache.serialize())
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
            os.chmod(self.path, 0o600)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    def access_token(self) -> str:
        with self._lock:
            accounts = self._app.get_accounts()
            result = None
            if accounts:
                result = self._app.acquire_token_silent(
                    list(SCOPES), account=accounts[0]
                )
            self._save_if_changed_locked()
        if result and result.get("access_token"):
            return str(result["access_token"])
        raise OutlookAuthRequired(
            "Outlook token missing; run `uv run mailbrief auth-outlook`"
        )

    def device_code_login(self) -> dict:
        flow = self._app.initiate_device_flow(scopes=list(SCOPES))
        if "user_code" not in flow:
            raise OutlookAuthRequired(
                flow.get("error_description") or "device code flow unavailable"
            )
        print(flow.get("message") or flow["user_code"], flush=True)
        with self._lock:
            result = self._app.acquire_token_by_device_flow(flow)
            self._save_if_changed_locked()
        if not result or not result.get("access_token"):
            error = (result or {}).get("error_description") or "authorization failed"
            raise OutlookAuthRequired(str(error))
        return result


__all__ = [
    "CONSUMERS_AUTHORITY",
    "OutlookAuthRequired",
    "OutlookTokenCache",
    "SCOPES",
]
