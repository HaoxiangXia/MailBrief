from __future__ import annotations

import stat
import sys
from types import SimpleNamespace

import httpx
import msal

from mailbrief.cli import main
from mailbrief.lock import ProcessLock
from mailbrief.sources.outlook_auth import OutlookTokenCache, SCOPES


def test_auth_outlook_requires_client_id(monkeypatch, capsys) -> None:
    monkeypatch.delenv("OUTLOOK_CLIENT_ID", raising=False)
    assert main(["auth-outlook"]) == 2
    assert "OUTLOOK_CLIENT_ID" in capsys.readouterr().err


def test_scopes_are_accepted_by_real_msal() -> None:
    def discovery(request):
        assert request.url.path.endswith("/.well-known/openid-configuration")
        return httpx.Response(200, json={
            "authorization_endpoint": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
            "token_endpoint": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
        })

    with httpx.Client(transport=httpx.MockTransport(discovery)) as http:
        app = msal.PublicClientApplication("dummy", validate_authority=False, http_client=http)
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
    monkeypatch.setattr(cli, "PACKAGE_ROOT", tmp_path)
    monkeypatch.setenv("OUTLOOK_CLIENT_ID", "client-id")
    monkeypatch.setenv("MAILBRIEF_STATE_DIR", "")
    monkeypatch.setenv("MAILBRIEF_DATA_DIR", "")
    monkeypatch.setenv("OUTLOOK_TOKEN_PATH", "")
    assert main(["auth-outlook"]) == 0
    assert captured["path"] == tmp_path / "data" / "outlook_token.json"


def test_auth_outlook_locks_token_directory(monkeypatch, tmp_path) -> None:
    import mailbrief.cli as cli

    calls = []
    monkeypatch.setenv("OUTLOOK_CLIENT_ID", "client-id")
    monkeypatch.setenv("OUTLOOK_TOKEN_PATH", str(tmp_path / "custom.json"))
    lock_path = tmp_path / "outlook-token.lock"

    def login():
        assert not ProcessLock(lock_path).acquire()
        calls.append("login")

    monkeypatch.setattr(cli, "OutlookTokenCache", lambda *args, **kwargs: SimpleNamespace(device_code_login=login))
    with ProcessLock(lock_path):
        assert main(["auth-outlook"]) == cli.EXIT_LOCKED
        assert not calls
    assert main(["auth-outlook"]) == cli.EXIT_OK
    assert calls == ["login"]
    with ProcessLock(lock_path):
        assert lock_path.exists()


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
