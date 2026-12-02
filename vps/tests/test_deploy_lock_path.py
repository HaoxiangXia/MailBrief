"""Deploy wiring assertions: one writable v3 state dir shared by cron and bot."""

from __future__ import annotations

import os
import pwd
import re
import shutil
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
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("SUDO_USER", None)
    env.pop("MAILBRIEF_STATE_DIR", None)
    env["SUDO_USER"] = sudo_user
    env["HOME"] = home
    env["MAILBRIEF_STATE_DIR"] = state_dir
    env.update(extra_env or {})
    return subprocess.run(
        ["bash", str(ROOT / "deploy" / "install-vps.sh"), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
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


@pytest.mark.parametrize("bad_state_dir", ["/", "/tmp/..", "relative/state", "~/.local/state"])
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


@pytest.mark.parametrize("suffix", ["", "/missing/.."])
def test_installer_rejects_target_home_as_state_dir(suffix) -> None:
    user = pwd.getpwuid(os.getuid()).pw_name
    home = pwd.getpwnam(user).pw_dir

    result = _run_installer(
        ["--dry-run"],
        sudo_user=user,
        home="/root",
        state_dir=home + suffix,
    )

    assert result.returncode != 0
    assert "target home" in result.stderr


@pytest.mark.parametrize("list_succeeds", [True, False])
def test_installer_only_replaces_cron_after_read_or_missing_table(tmp_path, list_succeeds) -> None:
    user = pwd.getpwuid(os.getuid()).pw_name
    mock_bin = tmp_path / "bin"
    mock_bin.mkdir()
    uv = mock_bin / "uv"
    uv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    uv.chmod(0o700)
    crontab = mock_bin / "crontab"
    crontab.write_text(
        '#!/bin/sh\nif [ "$1" = -l ]; then\n'
        '    printf "%s\\n" "$CRON_LIST_ERROR" >&2\n    exit 1\nfi\n'
        'cat > "$CRON_CAPTURE"\n',
        encoding="utf-8",
    )
    crontab.chmod(0o700)
    capture = tmp_path / "installed.cron"
    state = tmp_path / "state"
    result = _run_installer(
        ["--install-cron"], sudo_user=user, home="/root", state_dir=str(state),
        extra_env={
            "PATH": f"{mock_bin}:{os.environ['PATH']}",
            "CRON_LIST_ERROR": f"no crontab for {user}" if list_succeeds else "Permission denied",
            "CRON_CAPTURE": str(capture),
        },
    )
    if list_succeeds:
        assert result.returncode == 0, result.stderr
        assert "# BEGIN MAILBRIEF" in capture.read_text(encoding="utf-8")
        assert state.stat().st_mode & 0o777 == 0o700
    else:
        assert result.returncode != 0
        assert "could not read crontab" in result.stderr
        assert not capture.exists()


def test_preflight_prints_only_location_and_rule_on_scan_hit(tmp_path) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = shutil.copyfile(ROOT / "scripts" / "phase0_check.sh", scripts / "phase0_check.sh")
    sample = tmp_path / "scan.sample"
    sensitive_value = "never-print-this-value"
    sample.write_text(f"header\nAPI{'_TOKEN'}={sensitive_value}\n", encoding="utf-8")
    result = subprocess.run(
        ["bash", str(script), "--offline"], capture_output=True, text=True, check=False, timeout=10,
    )
    assert result.returncode == 1
    assert "scan.sample:2 v1_reference" in result.stdout
    assert sensitive_value not in result.stdout + result.stderr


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
