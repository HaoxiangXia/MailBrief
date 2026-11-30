from __future__ import annotations

from pathlib import Path

from mailbrief.config import Settings


def _base_env(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MAILBRIEF_API_BASE_URL", "https://worker.example")
    monkeypatch.setenv("API_TOKEN", "api-token")
    monkeypatch.setenv("OPENAI_API_KEY", "llm-key")
    monkeypatch.setenv("OPENAI_MODEL", "model")
    monkeypatch.setenv("MAILBRIEF_DATA_DIR", str(tmp_path / "data"))


def test_v2_data_and_source_paths(monkeypatch, tmp_path: Path) -> None:
    _base_env(monkeypatch, tmp_path)
    monkeypatch.setenv("MAILBRIEF_DB_PATH", str(tmp_path / "state.db"))
    monkeypatch.setenv("OUTLOOK_CLIENT_ID", "client-id")
    monkeypatch.setenv("OUTLOOK_AUTHORITY", "https://login.example/consumers")
    monkeypatch.setenv("OUTLOOK_TOKEN_PATH", str(tmp_path / "outlook.json"))
    monkeypatch.setenv("GMAIL_IMAP_USER", "gmail-user")
    monkeypatch.setenv("GMAIL_IMAP_PASSWORD", "gmail-secret")
    monkeypatch.setenv("QQ_IMAP_USER", "qq-user")
    monkeypatch.setenv("QQ_IMAP_PASSWORD", "qq-secret")
    settings = Settings.from_env()
    assert settings.data_dir == tmp_path / "data"
    assert settings.db_path == tmp_path / "state.db"
    assert settings.outlook_client_id == "client-id"
    assert settings.outlook_authority == "https://login.example/consumers"
    assert settings.outlook_token_path == tmp_path / "outlook.json"
    assert [account.account for account in settings.imap_accounts] == [
        "gmail",
        "qq",
    ]
    gmail = settings.imap_accounts[0]
    assert gmail.host == "imap.gmail.com"
    assert gmail.port == 993
    assert gmail.mailbox == "INBOX"
    assert "gmail-secret" not in repr(settings)


def test_imap_accounts_require_both_user_and_password(
    monkeypatch, tmp_path: Path
) -> None:
    _base_env(monkeypatch, tmp_path)
    monkeypatch.setenv("GMAIL_IMAP_USER", "gmail-user")
    monkeypatch.delenv("GMAIL_IMAP_PASSWORD", raising=False)
    monkeypatch.delenv("QQ_IMAP_USER", raising=False)
    monkeypatch.delenv("QQ_IMAP_PASSWORD", raising=False)
    settings = Settings.from_env()
    assert settings.imap_accounts == ()


def test_default_data_paths_are_package_relative(monkeypatch, tmp_path: Path) -> None:
    _base_env(monkeypatch, tmp_path)
    monkeypatch.delenv("MAILBRIEF_DB_PATH", raising=False)
    monkeypatch.delenv("OUTLOOK_TOKEN_PATH", raising=False)
    settings = Settings.from_env()
    assert settings.db_path == tmp_path / "data" / "mailbrief.db"
    assert (
        settings.outlook_token_path == tmp_path / "data" / "outlook_token.json"
    )
