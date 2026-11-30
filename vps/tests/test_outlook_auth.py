from __future__ import annotations

import stat
import sys
from types import SimpleNamespace

import msal

from mailbrief.cli import main
from mailbrief.config import PACKAGE_ROOT
from mailbrief.sources.outlook_auth import OutlookTokenCache, SCOPES


def test_auth_outlook_requires_client_id(monkeypatch, capsys) -> None:
    monkeypatch.delenv("OUTLOOK_CLIENT_ID", raising=False)
    assert main(["auth-outlook"]) == 2
    assert "OUTLOOK_CLIENT_ID" in capsys.readouterr().err


def test_scopes_are_accepted_by_real_msal() -> None:
    app = msal.PublicClientApplication("dummy", validate_authority=False)
    app._decorate_scope(list(SCOPES))


def test_auth_outlook_empty_paths_use_package_defaults(monkeypatch, tmp_path) -> None:
    captured = {}

    class FakeCache:
        def __init__(self, client_id, token_path, authority=None):
            captured["path"] = token_path
            captured["authority"] = authority

        def device_code_login(self):
            return {"access_token": "unused"}

    import mailbrief.cli as cli

    monkeypatch.setattr(cli, "OutlookTokenCache", FakeCache)
    monkeypatch.setenv("OUTLOOK_CLIENT_ID", "client-id")
    monkeypatch.setenv("MAILBRIEF_DATA_DIR", "")
    monkeypatch.setenv("OUTLOOK_TOKEN_PATH", "")
    assert main(["auth-outlook"]) == 0
    assert captured["path"] == PACKAGE_ROOT / "data" / "outlook_token.json"


def test_token_cache_silent_refresh_is_atomic_and_0600(
    monkeypatch, tmp_path
) -> None:
    class FakeCache:
        def __init__(self):
            self.has_state_changed = True
            self.serialized = '{"token": "cached"}'

        def serialize(self):
            return self.serialized

        def deserialize(self, text):
            self.serialized = text

    class FakeApp:
        def __init__(self, client_id, authority=None, token_cache=None):
            self.client_id = client_id
            self.authority = authority
            self.cache = token_cache

        def get_accounts(self):
            return [{"home_account_id": "one"}]

        def acquire_token_silent(self, scopes, account=None):
            return {"access_token": "access-token"}

    monkeypatch.setitem(
        sys.modules,
        "msal",
        SimpleNamespace(
            SerializableTokenCache=FakeCache,
            PublicClientApplication=FakeApp,
        ),
    )
    path = tmp_path / "data" / "outlook_token.json"
    cache = OutlookTokenCache("client-id", path)
    assert cache.access_token() == "access-token"
    assert path.exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text() == '{"token": "cached"}'
