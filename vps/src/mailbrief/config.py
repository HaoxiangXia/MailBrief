"""Runtime settings, loaded from the environment only.

Secrets are never defaulted, printed, or persisted. `repr()` hides both the
LLM key and the IMAP passwords so an accidental log of a Settings object
cannot leak them.

The v2 deployment has no Worker: at least one mailbox source (Outlook Graph or
a Gmail/QQ IMAP account) must be configured, and LLM credentials are required.
When `MAILBRIEF_STATE_DIR` is set, the data directory, database, Outlook token
cache and process lock all default beneath it so the systemd sandbox only has
to expose one writable directory.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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
    llm_base_url: str
    llm_api_key: str = field(repr=False)
    llm_model: str
    llm_model_fallback: str = ""
    # Local state. `from_env()` collapses these beneath MAILBRIEF_STATE_DIR.
    data_dir: Path = PACKAGE_ROOT / "data"
    db_path: Path = PACKAGE_ROOT / "data" / "mailbrief.db"
    # Pull sources.
    outlook_client_id: str = ""
    outlook_authority: str = "https://login.microsoftonline.com/consumers"
    outlook_token_path: Path = PACKAGE_ROOT / "data" / "outlook_token.json"
    imap_accounts: tuple[ImapAccountConfig, ...] = ()
    rules_path: Path = DEFAULT_RULES_PATH
    # Hard cap on new emails processed per run (protects a 1GB VPS from an
    # unbounded backlog). Sources cut by this cap keep their old cursor.
    # 100 covers a 4-12h window between the four daily cron runs.
    max_emails_per_run: int = 100
    # LLM budget.
    llm_concurrency: int = 5
    llm_max_attempts: int = 3
    # Maximum number of runs that may retry an LLM-failed email before it is
    # marked permanently_failed. The first failure counts as round 1.
    llm_retry_rounds: int = 3
    llm_backoff_base: float = 0.5
    llm_timeout: float = 60.0
    # Telegram push, manual trigger, process lock.
    telegram_bot_token: str = field(default="", repr=False)
    telegram_chat_id: str = ""
    telegram_api_base: str = "https://api.telegram.org"
    telegram_timeout: float = 35.0
    telegram_poll_timeout: int = 25
    lock_path: Path = Path("/tmp/mailbrief.lock")
    trigger_token: str = field(default="", repr=False)
    trigger_host: str = "127.0.0.1"
    trigger_port: int = 0
    # Source-error/alarm repeats are suppressed for this long unless the
    # fingerprint changes. 0 (default) alerts on every run immediately.
    alert_cooldown_seconds: int = 0
    # IANA zone used for every `HH:MM` shown to the user and fed to Stage 2.
    display_timezone: str = "Asia/Shanghai"

    def telegram_configured(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)

    @classmethod
    def from_env(cls) -> "Settings":
        llm_base = _env("OPENAI_BASE_URL", "https://api.openai.com/v1")
        llm_key = _env("OPENAI_API_KEY") or _env("LLM_API_KEY")
        llm_model = _env("OPENAI_MODEL") or _env("LLM_MODEL")
        llm_model_fallback = (
            _env("OPENAI_MODEL_FALLBACK") or _env("LLM_MODEL_FALLBACK") or ""
        )
        if not llm_key:
            raise ConfigError("OPENAI_API_KEY is not set")
        if not llm_model:
            raise ConfigError("OPENAI_MODEL is not set")

        state_raw = _env("MAILBRIEF_STATE_DIR")
        state_dir = Path(state_raw) if state_raw else None
        data_raw = _env("MAILBRIEF_DATA_DIR")
        data_dir = Path(data_raw) if data_raw else (state_dir or PACKAGE_ROOT / "data")
        db_raw = _env("MAILBRIEF_DB_PATH")
        db_path = Path(db_raw) if db_raw else data_dir / "mailbrief.db"
        token_raw = _env("OUTLOOK_TOKEN_PATH")
        outlook_token_path = (
            Path(token_raw) if token_raw else data_dir / "outlook_token.json"
        )
        lock_raw = _env("MAILBRIEF_LOCK_PATH")
        if lock_raw:
            lock_path = Path(lock_raw)
        elif state_dir is not None:
            lock_path = state_dir / "mailbrief.lock"
        else:
            lock_path = Path("/tmp/mailbrief.lock")

        rules = _env("MAILBRIEF_RULES_PATH")
        outlook_client_id = _env("OUTLOOK_CLIENT_ID", "") or ""
        outlook_authority = _env(
            "OUTLOOK_AUTHORITY", "https://login.microsoftonline.com/consumers"
        ) or "https://login.microsoftonline.com/consumers"
        imap_accounts = _load_imap_accounts()
        if not outlook_client_id and not imap_accounts:
            raise ConfigError(
                "no email source configured: set OUTLOOK_CLIENT_ID or "
                "GMAIL_IMAP_USER/GMAIL_IMAP_PASSWORD or "
                "QQ_IMAP_USER/QQ_IMAP_PASSWORD"
            )

        trigger_port = _nonnegative_int("MAILBRIEF_TRIGGER_PORT", 0)
        trigger_token = _env("MAILBRIEF_TRIGGER_TOKEN", "")
        trigger_host = _env("MAILBRIEF_TRIGGER_HOST", "127.0.0.1")
        if trigger_port and not trigger_token:
            raise ConfigError(
                "MAILBRIEF_TRIGGER_PORT requires MAILBRIEF_TRIGGER_TOKEN"
            )

        display_timezone = (
            _env("MAILBRIEF_DISPLAY_TIMEZONE", "Asia/Shanghai")
            or "Asia/Shanghai"
        )
        try:
            ZoneInfo(display_timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ConfigError(
                "MAILBRIEF_DISPLAY_TIMEZONE must be a valid IANA timezone"
            ) from exc

        return cls(
            llm_base_url=llm_base.rstrip("/"),
            llm_api_key=llm_key,
            llm_model=llm_model,
            llm_model_fallback=llm_model_fallback,
            data_dir=data_dir,
            db_path=db_path,
            outlook_client_id=outlook_client_id,
            outlook_authority=outlook_authority,
            outlook_token_path=outlook_token_path,
            imap_accounts=imap_accounts,
            rules_path=Path(rules) if rules else DEFAULT_RULES_PATH,
            max_emails_per_run=_positive_int("MAILBRIEF_MAX_EMAILS_PER_RUN", 100),
            llm_concurrency=_positive_int("MAILBRIEF_LLM_CONCURRENCY", 5),
            llm_max_attempts=_positive_int("MAILBRIEF_LLM_MAX_ATTEMPTS", 3),
            llm_retry_rounds=_positive_int("MAILBRIEF_LLM_RETRY_ROUNDS", 3),
            llm_backoff_base=_positive_float("MAILBRIEF_LLM_BACKOFF_BASE", 0.5),
            llm_timeout=_positive_float("MAILBRIEF_LLM_TIMEOUT", 60.0),
            telegram_bot_token=_env("TELEGRAM_BOT_TOKEN", "") or "",
            telegram_chat_id=_env("TELEGRAM_CHAT_ID", "") or "",
            telegram_api_base=_env(
                "MAILBRIEF_TELEGRAM_API_BASE", "https://api.telegram.org"
            ).rstrip("/"),
            telegram_timeout=_positive_float("MAILBRIEF_TELEGRAM_TIMEOUT", 35.0),
            telegram_poll_timeout=_positive_int("TELEGRAM_POLL_TIMEOUT", 25),
            lock_path=lock_path,
            trigger_token=trigger_token,
            trigger_host=trigger_host,
            trigger_port=trigger_port,
            alert_cooldown_seconds=_nonnegative_int(
                "MAILBRIEF_ALERT_COOLDOWN_SECONDS", 0
            ),
            display_timezone=display_timezone,
        )
