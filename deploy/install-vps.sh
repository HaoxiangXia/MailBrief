#!/usr/bin/env bash
#
# MailBrief Phase 3 VPS installer.
#
# Syncs the uv lockfile into vps/.venv, creates a private state directory for
# imap_cursor.json/logs/lock, and optionally installs the cron block from
# deploy/mailbrief.cron and the Telegram bot unit from
# deploy/mailbrief-bot.service. It never reads, writes or prints a mail body and
# does not create or copy credentials: deploy/.env is consumed at run time by
# scripts/load_env.sh and by systemd's EnvironmentFile.
#
# Usage:
#   bash deploy/install-vps.sh [--dry-run] [--install-cron] [--install-bot] [--help]
#
set -Eeuo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
VPS_DIR="$ROOT/vps"
STATE_DIR="${MAILBRIEF_STATE_DIR:-$HOME/.local/state/mailbrief}"
CRON_TEMPLATE="$ROOT/deploy/mailbrief.cron"
BOT_TEMPLATE="$ROOT/deploy/mailbrief-bot.service"
BOT_TARGET="/etc/systemd/system/mailbrief-bot.service"

DRY_RUN=0
INSTALL_CRON=0
INSTALL_BOT=0

usage() {
    sed -n '2,14p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=1 ;;
        --install-cron) INSTALL_CRON=1 ;;
        --install-bot) INSTALL_BOT=1 ;;
        -h|--help) usage; exit 0 ;;
        *)
            printf 'install-vps: unknown argument: %s\n' "$arg" >&2
            exit 2
            ;;
    esac
done

die() {
    printf 'install-vps: %s\n' "$*" >&2
    exit 1
}

printf 'install-vps: root=%s state=%s\n' "$ROOT" "$STATE_DIR"

if (( DRY_RUN == 0 )); then
    command -v uv >/dev/null 2>&1 || die "uv not found on PATH"
    [[ -f "$VPS_DIR/uv.lock" ]] || die "vps/uv.lock missing (lockfile must be committed)"
    printf 'install-vps: uv sync --frozen (vps/.venv)\n'
    ( cd "$VPS_DIR" && uv sync --frozen )
    printf 'install-vps: import check\n'
    ( cd "$VPS_DIR" && uv run --frozen python -c 'import mailbrief; print(mailbrief.__version__)' )
else
    printf 'install-vps: dry-run: would run (cd vps && uv sync --frozen)\n'
    printf 'install-vps: dry-run: would verify (cd vps && uv run --frozen python -c "import mailbrief")\n'
fi

if (( DRY_RUN == 0 )); then
    mkdir -p -- "$STATE_DIR"
    chmod 700 -- "$STATE_DIR"
    printf 'install-vps: state directory ready (mode 700): %s\n' "$STATE_DIR"
else
    printf 'install-vps: dry-run: would create mode-700 state directory %s\n' "$STATE_DIR"
fi

TARGET_USER="${SUDO_USER:-$(id -un)}"

if (( INSTALL_CRON == 0 )); then
    printf 'install-vps: cron not installed; merge %s manually or rerun with --install-cron\n' "$CRON_TEMPLATE"
else
    [[ -r "$CRON_TEMPLATE" ]] || die "cron template missing: $CRON_TEMPLATE"
    rendered="$(<"$CRON_TEMPLATE")"
    rendered="${rendered//@ROOT@/$ROOT}"
    rendered="${rendered//@STATE_DIR@/$STATE_DIR}"

    if (( DRY_RUN == 1 )); then
        printf 'install-vps: dry-run: cron block that would be installed:\n%s\n' "$rendered"
    else
        command -v crontab >/dev/null 2>&1 || die "crontab not found; install cron manually"
        existing="$(crontab -l 2>/dev/null || true)"
        temp="$(mktemp)"
        trap 'rm -f -- "$temp"' EXIT
        printf '%s\n' "$existing" | sed '/^# BEGIN MAILBRIEF$/,/^# END MAILBRIEF$/d' >"$temp"
        if [[ -s "$temp" ]]; then
            printf '\n' >>"$temp"
        fi
        printf '%s\n' "$rendered" >>"$temp"
        crontab "$temp"
        printf 'install-vps: installed MailBrief cron block (replaced any prior block)\n'
    fi
fi

if (( INSTALL_BOT == 0 )); then
    printf 'install-vps: bot unit not installed; render %s or rerun with --install-bot (root)\n' "$BOT_TEMPLATE"
else
    [[ -r "$BOT_TEMPLATE" ]] || die "bot unit template missing: $BOT_TEMPLATE"
    rendered="$(<"$BOT_TEMPLATE")"
    rendered="${rendered//@ROOT@/$ROOT}"
    rendered="${rendered//@STATE_DIR@/$STATE_DIR}"
    rendered="${rendered//@USER@/$TARGET_USER}"
    if (( DRY_RUN == 1 )); then
        printf 'install-vps: dry-run: bot unit that would be installed:\n%s\n' "$rendered"
    else
        [[ ${EUID:-$(id -u)} -eq 0 ]] || die "run with sudo for --install-bot (installs a system unit)"
        command -v systemctl >/dev/null 2>&1 || die "systemctl not found"
        printf '%s\n' "$rendered" >"$BOT_TARGET"
        chmod 0644 -- "$BOT_TARGET"
        systemctl daemon-reload
        systemctl enable --now mailbrief-bot.service
        printf 'install-vps: installed and started mailbrief-bot.service (User=%s)\n' "$TARGET_USER"
    fi
fi

