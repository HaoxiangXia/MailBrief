"""Runtime settings, loaded from the environment only.

Secrets are never defaulted, printed, or persisted. `repr()` hides both the
Worker token and the LLM key so an accidental log of a Settings object cannot
leak them.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[2]  # vps/
DEFAULT_RULES_PATH = PACKAGE_ROOT / "rules.yaml"


class ConfigError(RuntimeError):
    pass


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip()


def _positive_int(name: str, default: int) -> int:
    raw = _env(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer") from exc
    if value <= 0:
        raise ConfigError(f"{name} must be positive")
    return value


def _positive_float(name: str, default: float) -> float:
    raw = _env(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number") from exc
    if value <= 0:
        raise ConfigError(f"{name} must be positive")
    return value


def _nonnegative_int(name: str, default: int) -> int:
    raw = _env(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer") from exc
    if value < 0:
        raise ConfigError(f"{name} must not be negative")
    return value


def _imap_account(
    prefix: str, account: str, default_host: str
) -> ImapAccountConfig | None:
    user = _env(f"{prefix}_IMAP_USER")
    password = _env(f"{prefix}_IMAP_PASSWORD")
    if not user or not password:
        return None
    return ImapAccountConfig(
        account=account,
        host=_env(f"{prefix}_IMAP_HOST", default_host) or default_host,
        port=_positive_int(f"{prefix}_IMAP_PORT", 993),
        username=user,
        password=password,
        mailbox=_env(f"{prefix}_IMAP_MAILBOX", "INBOX") or "INBOX",
    )


def _load_imap_accounts() -> tuple[ImapAccountConfig, ...]:
    accounts = (
        _imap_account("GMAIL", "gmail", "imap.gmail.com"),
        _imap_account("QQ", "qq", "imap.qq.com"),
    )
    return tuple(account for account in accounts if account is not None)


@dataclass(frozen=True)
class ImapAccountConfig:
    account: str
    host: str
    port: int
    username: str
    password: str = field(repr=False)
    mailbox: str = "INBOX"


@dataclass(frozen=True)
class Settings:
    api_base_url: str
    api_token: str = field(repr=False)
    llm_base_url: str
    llm_api_key: str = field(repr=False)
    llm_model: str
    llm_model_fallback: str = ""
    # v2 local state and sources.
    data_dir: Path = PACKAGE_ROOT / "data"
    db_path: Path = PACKAGE_ROOT / "data" / "mailbrief.db"
    outlook_client_id: str = ""
    outlook_authority: str = "https://login.microsoftonline.com/consumers"
    outlook_token_path: Path = PACKAGE_ROOT / "data" / "outlook_token.json"
    imap_accounts: tuple[ImapAccountConfig, ...] = ()
    rules_path: Path = DEFAULT_RULES_PATH
    imap_cursor_path: Path = Path("imap_cursor.json")
    pending_limit: int = 50
    llm_concurrency: int = 5
    llm_max_attempts: int = 3
    llm_backoff_base: float = 0.5
    llm_timeout: float = 60.0
    api_timeout: float = 30.0
    # Phase 3: Telegram push, manual trigger, process lock.
    telegram_bot_token: str = field(default="", repr=False)
    telegram_chat_id: str = ""
    telegram_api_base: str = "https://api.telegram.org"
    telegram_timeout: float = 35.0
    telegram_poll_timeout: int = 25
    lock_path: Path = Path("/tmp/mailbrief.lock")
    trigger_token: str = field(default="", repr=False)
    trigger_host: str = "127.0.0.1"
    trigger_port: int = 0
    ack_id_retries: int = 2

    def telegram_configured(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)

    @classmethod
    def from_env(cls) -> "Settings":
        api_base = _env("MAILBRIEF_API_BASE_URL")
        api_token = _env("API_TOKEN")
        llm_base = _env("OPENAI_BASE_URL", "https://api.openai.com/v1")
        llm_key = _env("OPENAI_API_KEY") or _env("LLM_API_KEY")
        llm_model = _env("OPENAI_MODEL") or _env("LLM_MODEL")
        llm_model_fallback = (
            _env("OPENAI_MODEL_FALLBACK") or _env("LLM_MODEL_FALLBACK") or ""
        )
        if not api_base:
            raise ConfigError("MAILBRIEF_API_BASE_URL is not set")
        if not api_token:
            raise ConfigError("API_TOKEN is not set")
        if not llm_key:
            raise ConfigError("OPENAI_API_KEY is not set")
        if not llm_model:
            raise ConfigError("OPENAI_MODEL is not set")

        rules = _env("MAILBRIEF_RULES_PATH")
        state_dir = _env("MAILBRIEF_STATE_DIR")
        cursor = _env("IMAP_CURSOR_PATH")
        cursor_path = (
            Path(cursor)
            if cursor
            else Path(state_dir or ".") / "imap_cursor.json"
        )

        data_dir = Path(
            _env("MAILBRIEF_DATA_DIR", str(PACKAGE_ROOT / "data"))
            or PACKAGE_ROOT / "data"
        )
        db_path = Path(
            _env("MAILBRIEF_DB_PATH", str(data_dir / "mailbrief.db"))
            or data_dir / "mailbrief.db"
        )
        outlook_token_path = Path(
            _env("OUTLOOK_TOKEN_PATH", str(data_dir / "outlook_token.json"))
            or data_dir / "outlook_token.json"
        )
        outlook_client_id = _env("OUTLOOK_CLIENT_ID", "") or ""
        outlook_authority = _env(
            "OUTLOOK_AUTHORITY", "https://login.microsoftonline.com/consumers"
        ) or "https://login.microsoftonline.com/consumers"

        lock = _env("MAILBRIEF_LOCK_PATH")
        trigger_port = _nonnegative_int("MAILBRIEF_TRIGGER_PORT", 0)
        trigger_token = _env("MAILBRIEF_TRIGGER_TOKEN", "")
        trigger_host = _env("MAILBRIEF_TRIGGER_HOST", "127.0.0.1")
        if trigger_port and not trigger_token:
            raise ConfigError(
                "MAILBRIEF_TRIGGER_PORT requires MAILBRIEF_TRIGGER_TOKEN"
            )

        return cls(
            api_base_url=api_base.rstrip("/"),
            api_token=api_token,
            llm_base_url=llm_base.rstrip("/"),
            llm_api_key=llm_key,
            llm_model=llm_model,
            llm_model_fallback=llm_model_fallback,
            data_dir=data_dir,
            db_path=db_path,
            outlook_client_id=outlook_client_id,
            outlook_authority=outlook_authority,
            outlook_token_path=outlook_token_path,
            imap_accounts=_load_imap_accounts(),
            rules_path=Path(rules) if rules else DEFAULT_RULES_PATH,
            imap_cursor_path=cursor_path,
            pending_limit=_positive_int("MAILBRIEF_PENDING_LIMIT", 50),
            llm_concurrency=_positive_int("MAILBRIEF_LLM_CONCURRENCY", 5),
            llm_max_attempts=_positive_int("MAILBRIEF_LLM_MAX_ATTEMPTS", 3),
            llm_backoff_base=_positive_float("MAILBRIEF_LLM_BACKOFF_BASE", 0.5),
            llm_timeout=_positive_float("MAILBRIEF_LLM_TIMEOUT", 60.0),
            api_timeout=_positive_float("MAILBRIEF_API_TIMEOUT", 30.0),
            telegram_bot_token=_env("TELEGRAM_BOT_TOKEN", "") or "",
            telegram_chat_id=_env("TELEGRAM_CHAT_ID", "") or "",
            telegram_api_base=_env(
                "MAILBRIEF_TELEGRAM_API_BASE", "https://api.telegram.org"
            ).rstrip("/"),
            telegram_timeout=_positive_float("MAILBRIEF_TELEGRAM_TIMEOUT", 35.0),
            telegram_poll_timeout=_positive_int("TELEGRAM_POLL_TIMEOUT", 25),
            lock_path=Path(lock) if lock else Path("/tmp/mailbrief.lock"),
            trigger_token=trigger_token,
            trigger_host=trigger_host,
            trigger_port=trigger_port,
            ack_id_retries=_nonnegative_int("MAILBRIEF_ACK_ID_RETRIES", 2),
        )
