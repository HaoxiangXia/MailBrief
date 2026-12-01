"""Deploy wiring assertions: one writable v3 state dir shared by cron and bot."""

from __future__ import annotations

import os
import pwd
import re
import subprocess
from pathlib import Path

import pytest

from mailbrief.config import Settings

ROOT = Path(__file__).resolve().parents[2]
STATE = "@STATE_DIR@"
LOCK = f"{STATE}/mailbrief.lock"


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _env_keys(text: str) -> set[str]:
    keys: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key = line.split("=", 1)[0].strip()
        if key.startswith("export "):
            key = key[len("export ") :].strip()
        keys.add(key)
    return keys


def _run_installer(
    args: list[str],
    *,
    sudo_user: str,
    home: str,
    state_dir: str,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("SUDO_USER", None)
    env.pop("MAILBRIEF_STATE_DIR", None)
    env["SUDO_USER"] = sudo_user
    env["HOME"] = home
    env["MAILBRIEF_STATE_DIR"] = state_dir
    return subprocess.run(
        ["bash", str(ROOT / "deploy" / "install-vps.sh"), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.skipif(os.geteuid() == 0, reason="requires a non-root login user")
def test_installer_sudo_dry_run_uses_sudo_user_home() -> None:
    user = pwd.getpwuid(os.getuid()).pw_name
    home = pwd.getpwnam(user).pw_dir
    expected = f"{home}/.local/state/mailbrief"

    result = _run_installer(
        ["--dry-run", "--install-bot", "--install-cron"],
        sudo_user=user,
        home="/root",
        state_dir="",
    )

    assert result.returncode == 0, result.stderr
    assert f"state={expected}" in result.stdout
    assert f"Environment=MAILBRIEF_STATE_DIR={expected}" in result.stdout
    assert f"MAILBRIEF_STATE_DIR={expected}" in result.stdout
    assert "/root/.local/state/mailbrief" not in result.stdout
    assert f"owner={user}:" in result.stdout


@pytest.mark.parametrize("bad_state_dir", ["/", "relative/state", "~/.local/state"])
def test_installer_rejects_unsafe_state_dir(bad_state_dir: str) -> None:
    user = pwd.getpwuid(os.getuid()).pw_name

    result = _run_installer(
        ["--dry-run"],
        sudo_user=user,
        home="/root",
        state_dir=bad_state_dir,
    )

    assert result.returncode != 0
    assert "MAILBRIEF_STATE_DIR" in result.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="requires a non-root login user")
def test_installer_rejects_target_home_as_state_dir() -> None:
    user = pwd.getpwuid(os.getuid()).pw_name
    home = pwd.getpwnam(user).pw_dir

    result = _run_installer(
        ["--dry-run"],
        sudo_user=user,
        home="/root",
        state_dir=home,
    )

    assert result.returncode != 0
    assert "target home" in result.stderr


def test_bot_unit_uses_one_writable_state_dir() -> None:
    service = _read("deploy/mailbrief-bot.service")

    assert "ProtectSystem=strict" in service
    assert f"Environment=MAILBRIEF_STATE_DIR={STATE}" in service
    assert f"Environment=MAILBRIEF_LOCK_PATH={LOCK}" in service
    assert f"ReadWritePaths={STATE}" in service
    assert "Documentation=file://@ROOT@/docs/PRD_v3.md" in service
    assert "/tmp/mailbrief.lock" not in service


def test_cron_and_bot_share_env_state_dir_and_lock() -> None:
    cron = _read("deploy/mailbrief.cron")
    service = _read("deploy/mailbrief-bot.service")

    assert "deploy/.env" in cron
    assert f"MAILBRIEF_STATE_DIR={STATE}" in cron
    assert f"MAILBRIEF_LOCK_PATH={LOCK}" in cron
    assert "/tmp/mailbrief.lock" not in cron
    # Both templates point at the installer-provided directory and lock.
    assert STATE in service and STATE in cron
    assert LOCK in service and LOCK in cron


def test_state_dir_defaults_are_inside_readwrite_path(monkeypatch, tmp_path) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv("MAILBRIEF_STATE_DIR", str(state))
    monkeypatch.setenv("OPENAI_API_KEY", "test-llm-key")
    monkeypatch.setenv("OPENAI_MODEL", "test-model")
    monkeypatch.setenv("GMAIL_IMAP_USER", "user@example.com")
    monkeypatch.setenv("GMAIL_IMAP_PASSWORD", "app-password")
    for key in (
        "MAILBRIEF_DATA_DIR",
        "MAILBRIEF_DB_PATH",
        "OUTLOOK_TOKEN_PATH",
        "MAILBRIEF_LOCK_PATH",
        "OUTLOOK_CLIENT_ID",
        "QQ_IMAP_USER",
        "QQ_IMAP_PASSWORD",
    ):
        monkeypatch.delenv(key, raising=False)

    settings = Settings.from_env()

    assert settings.data_dir == state
    assert settings.db_path == state / "mailbrief.db"
    assert settings.outlook_token_path == state / "outlook_token.json"
    assert settings.lock_path == state / "mailbrief.lock"

    service = _read("deploy/mailbrief-bot.service")
    match = re.search(r"^ReadWritePaths=(.+)$", service, re.MULTILINE)
    assert match is not None
    assert match.group(1).strip() == STATE
    for path in (
        settings.db_path,
        settings.outlook_token_path,
        settings.lock_path,
    ):
        assert path.parent == state


def test_env_template_has_no_v1_keys() -> None:
    env = _read("deploy/env.example")
    keys = _env_keys(env)
    forbidden = {
        "CLOUD" "FLARE_",
        "API" "_TOKEN",
        "MAILBRIEF_API" "_BASE_URL",
        "MAIL" "_DOMAIN",
        "IMAP" "_ENABLED",
    }
    assert not any(key.startswith("CLOUD" "FLARE_") for key in keys)
    assert not (keys & forbidden)
    assert {"MAILBRIEF_STATE_DIR", "MAILBRIEF_MAX_EMAILS_PER_RUN"} <= keys
    assert "MAILBRIEF_ALERT_COOLDOWN_SECONDS=0" in env
    assert "MAILBRIEF_MAX_EMAILS_PER_RUN=100" in env
