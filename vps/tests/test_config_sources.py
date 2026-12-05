from __future__ import annotations

from pathlib import Path

import pytest

from mailbrief.config import PACKAGE_ROOT, ConfigError, Settings

_ENV_KEYS = (
    "MAILBRIEF_STATE_DIR",
    "MAILBRIEF_DATA_DIR",
    "MAILBRIEF_DB_PATH",
    "OUTLOOK_TOKEN_PATH",
    "MAILBRIEF_LOCK_PATH",
    "MAILBRIEF_RULES_PATH",
    "OPENAI_API_KEY",
    "LLM_API_KEY",
    "OPENAI_MODEL",
    "LLM_MODEL",
    "OPENAI_MODEL_FALLBACK",
    "LLM_MODEL_FALLBACK",
    "OPENAI_BASE_URL",
    "OUTLOOK_CLIENT_ID",
    "OUTLOOK_AUTHORITY",
    "GMAIL_IMAP_USER",
    "GMAIL_IMAP_PASSWORD",
    "GMAIL_IMAP_HOST",
    "GMAIL_IMAP_PORT",
    "GMAIL_IMAP_MAILBOX",
    "QQ_IMAP_USER",
    "QQ_IMAP_PASSWORD",
    "QQ_IMAP_HOST",
    "QQ_IMAP_PORT",
    "QQ_IMAP_MAILBOX",
    "MAILBRIEF_ALERT_COOLDOWN_SECONDS",
    "MAILBRIEF_MAX_EMAILS_PER_RUN",
    "MAILBRIEF_LLM_RETRY_ROUNDS",
    "MAILBRIEF_DISPLAY_TIMEZONE",
    "MAILBRIEF_TRIGGER_PORT",
    "MAILBRIEF_TRIGGER_TOKEN",
)


def _base_env(monkeypatch) -> None:
    for name in _ENV_KEYS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "llm-key")
    monkeypatch.setenv("OPENAI_MODEL", "model")
    monkeypatch.setenv("GMAIL_IMAP_USER", "gmail-user")
    monkeypatch.setenv("GMAIL_IMAP_PASSWORD", "gmail-secret")


def test_state_dir_drives_all_default_state_paths(monkeypatch, tmp_path: Path) -> None:
    _base_env(monkeypatch)
    monkeypatch.setenv("MAILBRIEF_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("OUTLOOK_CLIENT_ID", "client-id")
    settings = Settings.from_env()
    state = tmp_path / "state"
    assert settings.data_dir == state
    assert settings.db_path == state / "mailbrief.db"
    assert settings.outlook_token_path == state / "outlook_token.json"
    assert settings.lock_path == state / "mailbrief.lock"


def test_explicit_paths_win_over_state_dir(monkeypatch, tmp_path: Path) -> None:
    _base_env(monkeypatch)
    monkeypatch.setenv("MAILBRIEF_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MAILBRIEF_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MAILBRIEF_DB_PATH", str(tmp_path / "state.db"))
    monkeypatch.setenv("OUTLOOK_TOKEN_PATH", str(tmp_path / "outlook.json"))
    monkeypatch.setenv("MAILBRIEF_LOCK_PATH", str(tmp_path / "custom.lock"))
    settings = Settings.from_env()
    assert settings.data_dir == tmp_path / "data"
    assert settings.db_path == tmp_path / "state.db"
    assert settings.outlook_token_path == tmp_path / "outlook.json"
    assert settings.lock_path == tmp_path / "custom.lock"


def test_without_state_dir_keeps_package_and_tmp_defaults(
    monkeypatch, tmp_path: Path
) -> None:
    _base_env(monkeypatch)
    settings = Settings.from_env()
    assert settings.data_dir == PACKAGE_ROOT / "data"
    assert settings.db_path == PACKAGE_ROOT / "data" / "mailbrief.db"
    assert settings.outlook_token_path == PACKAGE_ROOT / "data" / "outlook_token.json"
    assert settings.lock_path == Path("/tmp/mailbrief.lock")


def test_no_email_source_is_a_clear_config_error(monkeypatch) -> None:
    for name in _ENV_KEYS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "llm-key")
    monkeypatch.setenv("OPENAI_MODEL", "model")
    with pytest.raises(ConfigError) as raised:
        Settings.from_env()
    assert "email source" in str(raised.value)


def test_imap_account_requires_user_and_password(monkeypatch) -> None:
    _base_env(monkeypatch)
    monkeypatch.setenv("OUTLOOK_CLIENT_ID", "client-id")
    monkeypatch.setenv("GMAIL_IMAP_USER", "gmail-user")
    monkeypatch.delenv("GMAIL_IMAP_PASSWORD")
    monkeypatch.setenv("QQ_IMAP_USER", "qq-user")
    monkeypatch.setenv("QQ_IMAP_PASSWORD", "qq-secret")
    settings = Settings.from_env()
    assert [account.account for account in settings.imap_accounts] == ["qq"]


def test_imap_account_fields_and_secret_repr(monkeypatch) -> None:
    _base_env(monkeypatch)
    monkeypatch.setenv("OUTLOOK_AUTHORITY", "https://login.example/consumers")
    monkeypatch.setenv("OUTLOOK_CLIENT_ID", "client-id")
    monkeypatch.setenv("QQ_IMAP_USER", "qq-user")
    monkeypatch.setenv("QQ_IMAP_PASSWORD", "qq-secret")
    settings = Settings.from_env()
    assert settings.outlook_authority == "https://login.example/consumers"
    assert [account.account for account in settings.imap_accounts] == ["gmail", "qq"]
    gmail = settings.imap_accounts[0]
    assert gmail.host == "imap.gmail.com"
    assert gmail.port == 993
    assert gmail.mailbox == "INBOX"
    assert "gmail-secret" not in repr(settings)
    assert "qq-secret" not in repr(settings)
    assert "llm-key" not in repr(settings)


def test_limits_and_alert_cooldown(monkeypatch) -> None:
    _base_env(monkeypatch)
    settings = Settings.from_env()
    assert settings.alert_cooldown_seconds == 0
    assert settings.max_emails_per_run == 100
    monkeypatch.setenv("MAILBRIEF_ALERT_COOLDOWN_SECONDS", "120")
    monkeypatch.setenv("MAILBRIEF_MAX_EMAILS_PER_RUN", "7")
    tuned = Settings.from_env()
    assert tuned.alert_cooldown_seconds == 120
    assert tuned.max_emails_per_run == 7
    # 0 is a legal cooldown: every run alerts immediately.
    monkeypatch.setenv("MAILBRIEF_ALERT_COOLDOWN_SECONDS", "0")
    assert Settings.from_env().alert_cooldown_seconds == 0
    monkeypatch.setenv("MAILBRIEF_ALERT_COOLDOWN_SECONDS", "-1")
    with pytest.raises(ConfigError):
        Settings.from_env()


def test_llm_retry_rounds_default_override_and_validation(monkeypatch) -> None:
    _base_env(monkeypatch)
    assert Settings.from_env().llm_retry_rounds == 3
    monkeypatch.setenv("MAILBRIEF_LLM_RETRY_ROUNDS", "5")
    assert Settings.from_env().llm_retry_rounds == 5
    monkeypatch.setenv("MAILBRIEF_LLM_RETRY_ROUNDS", "0")
    with pytest.raises(ConfigError):
        Settings.from_env()


def test_display_timezone_default_override_and_validation(monkeypatch) -> None:
    _base_env(monkeypatch)
    assert Settings.from_env().display_timezone == "Asia/Shanghai"
    monkeypatch.setenv("MAILBRIEF_DISPLAY_TIMEZONE", "UTC")
    assert Settings.from_env().display_timezone == "UTC"
    monkeypatch.setenv("MAILBRIEF_DISPLAY_TIMEZONE", "Mars/Olympus_Mons")
    with pytest.raises(ConfigError) as raised:
        Settings.from_env()
    assert "MAILBRIEF_DISPLAY_TIMEZONE" in str(raised.value)


def test_llm_credentials_are_still_required(monkeypatch) -> None:
    _base_env(monkeypatch)
    monkeypatch.delenv("OPENAI_API_KEY")
    with pytest.raises(ConfigError):
        Settings.from_env()
