"""Deploy wiring assertions: cron and the bot unit share one writable lock."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATE_LOCK = "@STATE_DIR@/mailbrief.lock"


def test_bot_unit_and_cron_export_same_state_dir_lock() -> None:
    service = (ROOT / "deploy" / "mailbrief-bot.service").read_text(encoding="utf-8")
    cron = (ROOT / "deploy" / "mailbrief.cron").read_text(encoding="utf-8")

    assert f"Environment=MAILBRIEF_LOCK_PATH={STATE_LOCK}" in service
    assert f"export MAILBRIEF_LOCK_PATH={STATE_LOCK}" in service
    assert "ReadWritePaths=@STATE_DIR@" in service
    # ProtectSystem=strict makes /tmp read-only in the service namespace.
    assert "/tmp/mailbrief.lock" not in service

    assert f"export MAILBRIEF_LOCK_PATH={STATE_LOCK}" in cron
    assert "/tmp/mailbrief.lock" not in cron
