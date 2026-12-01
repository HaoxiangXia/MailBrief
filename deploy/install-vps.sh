#!/usr/bin/env bash
#
# MailBrief v3 VPS installer.
#
# Syncs the uv lockfile into vps/.venv, creates one private state directory that
# holds mailbrief.db, outlook_token.json and mailbrief.lock, and optionally
# installs the cron block from deploy/mailbrief.cron and the Telegram bot unit
# from deploy/mailbrief-bot.service. It never reads, writes or prints a mail
# body and does not create or copy credentials: deploy/.env is consumed at run
# time by scripts/load_env.sh and by systemd's EnvironmentFile.
#
# Usage:
#   bash deploy/install-vps.sh [--dry-run] [--install-cron] [--install-bot] [--help]
#
set -Eeuo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
VPS_DIR="$ROOT/vps"
CRON_TEMPLATE="$ROOT/deploy/mailbrief.cron"
BOT_TEMPLATE="$ROOT/deploy/mailbrief-bot.service"
BOT_TARGET="/etc/systemd/system/mailbrief-bot.service"

DRY_RUN=0
INSTALL_CRON=0
INSTALL_BOT=0

usage() {
    sed -n '3,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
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

# Resolve the account that will run the bot/cron before any path or sync work.
# Under sudo this is the invoking login user, not root; the state directory is
# therefore derived from that user's home rather than sudo's $HOME.
TARGET_USER="${SUDO_USER:-$(id -un)}"
if ! TARGET_GROUP="$(id -gn "$TARGET_USER" 2>/dev/null)"; then
    die "cannot resolve primary group for $TARGET_USER"
fi
TARGET_HOME="$(getent passwd "$TARGET_USER" 2>/dev/null | cut -d: -f6)" || TARGET_HOME=""
[[ -n "$TARGET_HOME" ]] || die "cannot resolve home directory for $TARGET_USER"

if [[ -n "${MAILBRIEF_STATE_DIR:-}" ]]; then
    STATE_DIR="$MAILBRIEF_STATE_DIR"
    [[ "$STATE_DIR" == /* ]] || die "MAILBRIEF_STATE_DIR must be an absolute path: $STATE_DIR"
else
    STATE_DIR="$TARGET_HOME/.local/state/mailbrief"
fi
while [[ "$STATE_DIR" == */ && "$STATE_DIR" != "/" ]]; do
    STATE_DIR="${STATE_DIR%/}"
done
[[ "$STATE_DIR" != "/" ]] || die "MAILBRIEF_STATE_DIR must not be /"
[[ "$STATE_DIR" != "$TARGET_HOME" ]] || die "MAILBRIEF_STATE_DIR must not be the target home directory: $TARGET_HOME"

printf 'install-vps: root=%s state=%s owner=%s:%s\n' \
    "$ROOT" "$STATE_DIR" "$TARGET_USER" "$TARGET_GROUP"

if (( DRY_RUN == 0 )); then
    if [[ ${EUID:-$(id -u)} -eq 0 ]]; then
        install -d -m 700 -o "$TARGET_USER" -g "$TARGET_GROUP" -- "$STATE_DIR"
        chown -R "$TARGET_USER:$TARGET_GROUP" -- "$STATE_DIR"
    else
        mkdir -p -- "$STATE_DIR"
        chmod 700 -- "$STATE_DIR"
    fi
    printf 'install-vps: state directory ready (mode 700, owner %s:%s): %s\n' \
        "$TARGET_USER" "$TARGET_GROUP" "$STATE_DIR"
    printf 'install-vps: state files: mailbrief.db, outlook_token.json, mailbrief.lock\n'
else
    if [[ ${EUID:-$(id -u)} -eq 0 ]]; then
        printf 'install-vps: dry-run: would install -d -m 700 -o %s -g %s %s and chown -R it\n' \
            "$TARGET_USER" "$TARGET_GROUP" "$STATE_DIR"
    else
        printf 'install-vps: dry-run: would create mode-700 state directory %s (owner %s:%s)\n' \
            "$STATE_DIR" "$TARGET_USER" "$TARGET_GROUP"
    fi
    printf 'install-vps: dry-run: state files would be mailbrief.db, outlook_token.json, mailbrief.lock\n'
fi

if (( DRY_RUN == 0 )); then
    command -v uv >/dev/null 2>&1 || die "uv not found on PATH"
    [[ -f "$VPS_DIR/uv.lock" ]] || die "vps/uv.lock missing (lockfile must be committed)"
    printf 'install-vps: uv sync --frozen (vps/.venv)\n'
    ( cd "$VPS_DIR" && uv sync --frozen )
    printf 'install-vps: import check\n'
    ( cd "$VPS_DIR" && uv run --frozen python -c 'import mailbrief; print(mailbrief.__version__)' )
    if [[ ${EUID:-$(id -u)} -eq 0 && -d "$VPS_DIR/.venv" ]]; then
        # A root-run uv sync creates a root-owned venv; hand it to the account
        # that runs the bot so the unit can execute the interpreter.
        chown -R "$TARGET_USER:$TARGET_GROUP" -- "$VPS_DIR/.venv"
        chmod -R u+rwX -- "$VPS_DIR/.venv"
        printf 'install-vps: vps/.venv owner=%s:%s (bot can execute it)\n' \
            "$TARGET_USER" "$TARGET_GROUP"
    fi
else
    printf 'install-vps: dry-run: would run (cd vps && uv sync --frozen)\n'
    printf 'install-vps: dry-run: would verify (cd vps && uv run --frozen python -c "import mailbrief")\n'
fi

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
