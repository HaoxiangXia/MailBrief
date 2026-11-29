#!/usr/bin/env bash
#
# MailBrief Phase 0 preflight checker.
#
# Usage:
#   scripts/phase0_check.sh [--offline] [--env-file PATH]
#
# Modes:
#   --offline   Validate repository assets and deploy/env.example syntax only.
#               No network access and no credentials are used.
#   (default)   Run all checks that are possible. Checks that require
#               credentials are reported as "SKIP (missing credentials)" and do
#               not make the run fail. Any executed check that fails exits 1.
#
# Exit codes:
#   0  All executed checks passed (skips are allowed).
#   1  At least one executed check failed.
#   2  Usage error.
#
# This script never prints secret values.

set -u -o pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
ENV_TEMPLATE="$ROOT_DIR/deploy/env.example"

MODE="online"
ENV_FILE=""

usage() {
    cat <<'EOF'
Usage: scripts/phase0_check.sh [--offline] [--env-file PATH]

  --offline        Validate assets and deploy/env.example only (no network).
  --env-file PATH  Use PATH as the live env file (default: deploy/.env, then .env).
  -h, --help       Show this help.

Exit codes: 0 = pass (skips allowed), 1 = failure, 2 = usage error.
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --offline)
            MODE="offline"
            shift
            ;;
        --env-file)
            if [[ $# -lt 2 ]]; then
                echo "error: --env-file requires a path" >&2
                exit 2
            fi
            ENV_FILE="$2"
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "error: unknown argument: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

PASS=0
FAIL=0
SKIP=0
SKIP_CREDENTIALS=0
FAILED_CHECKS=()

pass()    { PASS=$((PASS + 1)); printf '[PASS] %s\n' "$*"; }
fail()    { FAIL=$((FAIL + 1)); FAILED_CHECKS+=("$*"); printf '[FAIL] %s\n' "$*"; }
skip()    {
    SKIP=$((SKIP + 1))
    case "$*" in
        *"missing credentials"*) SKIP_CREDENTIALS=$((SKIP_CREDENTIALS + 1)) ;;
    esac
    printf '[SKIP] %s\n' "$*"
}
detail()  { printf '       %s\n' "$*"; }
section() { printf '\n== %s ==\n' "$*"; }

# ---------------------------------------------------------------------------
# Required and optional configuration keys.
# ---------------------------------------------------------------------------
REQUIRED_VARS=(
    CLOUDFLARE_API_TOKEN
    CLOUDFLARE_ACCOUNT_ID
    CLOUDFLARE_ZONE_ID
    MAIL_DOMAIN
    API_TOKEN
    TELEGRAM_BOT_TOKEN
    TELEGRAM_CHAT_ID
    OPENAI_BASE_URL
    OPENAI_API_KEY
    OPENAI_MODEL
)

OPTIONAL_VARS=(
    MAILBRIEF_API_BASE_URL
    FEISHU_WEBHOOK_URL
    WECOM_WEBHOOK_URL
    BARK_URL
    IMAP_ENABLED
    IMAP_ACCOUNT
    IMAP_HOST
    IMAP_PORT
    IMAP_USER
    IMAP_PASSWORD
    IMAP_MAILBOX
)

# Fields that must stay empty in the committed template.
SECRET_TEMPLATE_KEYS=(
    CLOUDFLARE_API_TOKEN
    API_TOKEN
    TELEGRAM_BOT_TOKEN
    OPENAI_API_KEY
    IMAP_PASSWORD
    FEISHU_WEBHOOK_URL
    WECOM_WEBHOOK_URL
    BARK_URL
)

ENV_SYNTAX_ERRORS=()
ENV_KEYS=()

# Parse keys and report syntax problems without echoing values.
parse_env_file() {
    local file="$1"
    local line key lineno=0 existing
    ENV_SYNTAX_ERRORS=()
    ENV_KEYS=()

    while IFS= read -r line || [[ -n "$line" ]]; do
        lineno=$((lineno + 1))
        line=${line%$'\r'}
        [[ "$line" =~ ^[[:space:]]*$ ]] && continue
        [[ "$line" =~ ^[[:space:]]*# ]] && continue
        if [[ "$line" != *=* ]]; then
            ENV_SYNTAX_ERRORS+=("line $lineno: missing '='")
            continue
        fi
        key=${line%%=*}
        # trim leading/trailing whitespace from the key
        key="${key#"${key%%[![:space:]]*}"}"
        key="${key%"${key##*[![:space:]]}"}"
        key=${key#export }
        key="${key#"${key%%[![:space:]]*}"}"
        if [[ ! "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
            ENV_SYNTAX_ERRORS+=("line $lineno: invalid variable name")
            continue
        fi
        for existing in "${ENV_KEYS[@]}"; do
            if [[ "$existing" == "$key" ]]; then
                ENV_SYNTAX_ERRORS+=("line $lineno: duplicate key $key")
                break
            fi
        done
        ENV_KEYS+=("$key")
    done < "$file"
}

# Load KEY=value lines into the environment. Existing environment values win.
load_env_file() {
    local file="$1"
    local line key value
    while IFS= read -r line || [[ -n "$line" ]]; do
        line=${line%$'\r'}
        [[ "$line" =~ ^[[:space:]]*$ ]] && continue
        [[ "$line" =~ ^[[:space:]]*# ]] && continue
        [[ "$line" != *=* ]] && continue
        key=${line%%=*}
        value=${line#*=}
        key="${key#"${key%%[![:space:]]*}"}"
        key="${key%"${key##*[![:space:]]}"}"
        key=${key#export }
        key="${key#"${key%%[![:space:]]*}"}"
        if [[ ! "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
            continue
        fi
        if [[ ${#value} -ge 2 ]]; then
            if [[ "${value:0:1}" == '"' && "${value: -1}" == '"' ]]; then
                value=${value:1:${#value}-2}
            elif [[ "${value:0:1}" == "'" && "${value: -1}" == "'" ]]; then
                value=${value:1:${#value}-2}
            fi
        fi
        if [[ -z ${!key+x} ]]; then
            printf -v "$key" '%s' "$value"
            export "$key"
        fi
    done < "$file"
}

env_file_value() {
    local file="$1" key="$2" line
    line=$(grep -E "^[[:space:]]*(export[[:space:]]+)?${key}=" "$file" 2>/dev/null | tail -n 1) || true
    [[ -z "$line" ]] && { printf ''; return; }
    printf '%s' "${line#*=}"
}

# ---------------------------------------------------------------------------
# Asset checks.
# ---------------------------------------------------------------------------
check_asset() {
    local path="$1"
    if [[ -s "$ROOT_DIR/$path" ]]; then
        pass "asset present: $path"
    else
        fail "asset missing or empty: $path"
    fi
}

check_template() {
    local file="$ENV_TEMPLATE" missing=() key found value

    if [[ ! -f "$file" ]]; then
        fail "env template: deploy/env.example not found"
        return
    fi

    parse_env_file "$file"
    if ((${#ENV_SYNTAX_ERRORS[@]} > 0)); then
        fail "env template syntax: ${#ENV_SYNTAX_ERRORS[@]} error(s)"
        local e
        for e in "${ENV_SYNTAX_ERRORS[@]}"; do detail "$e"; done
    else
        pass "env template syntax: valid (${#ENV_KEYS[@]} keys)"
    fi

    for key in "${REQUIRED_VARS[@]}"; do
        found=0
        local k
        for k in "${ENV_KEYS[@]}"; do
            [[ "$k" == "$key" ]] && { found=1; break; }
        done
        ((found == 0)) && missing+=("$key")
    done
    if ((${#missing[@]} > 0)); then
        fail "env template missing required variables: ${missing[*]}"
    else
        pass "env template: all ${#REQUIRED_VARS[@]} required variables documented"
    fi

    missing=()
    for key in "${OPTIONAL_VARS[@]}"; do
        found=0
        local k2
        for k2 in "${ENV_KEYS[@]}"; do
            [[ "$k2" == "$key" ]] && { found=1; break; }
        done
        ((found == 0)) && missing+=("$key")
    done
    if ((${#missing[@]} > 0)); then
        fail "env template missing optional variables: ${missing[*]}"
    else
        pass "env template: all ${#OPTIONAL_VARS[@]} optional variables documented"
    fi

    local leaked=()
    for key in "${SECRET_TEMPLATE_KEYS[@]}"; do
        value=$(env_file_value "$file" "$key")
        [[ -n "$value" ]] && leaked+=("$key")
    done
    if ((${#leaked[@]} > 0)); then
        fail "env template: secret fields must be empty: ${leaked[*]}"
    else
        pass "env template: secret fields are empty"
    fi
}

check_doc_topics() {
    local file="$1" label="$2"
    shift 2
    local missing=() topic
    if [[ ! -s "$ROOT_DIR/$file" ]]; then
        fail "documentation missing or empty: $file"
        return
    fi
    for topic in "$@"; do
        if ! grep -qi -- "$topic" "$ROOT_DIR/$file"; then
            missing+=("$topic")
        fi
    done
    if ((${#missing[@]} > 0)); then
        fail "documentation: $file missing topics: ${missing[*]}"
    else
        pass "documentation coverage: $label"
    fi
}

run_asset_checks() {
    section "Assets"
    check_asset "PRD.md"
    check_asset "deploy/env.example"
    check_asset "scripts/phase0_check.sh"
    check_asset "docs/phase0/deploy-preflight.md"
    check_asset "docs/phase0/manual-steps.md"
    check_asset "docs/phase0/verification-report.md"

    section "Configuration template"
    check_template

    section "Documentation coverage"
    check_doc_topics "docs/phase0/deploy-preflight.md" "deploy-preflight.md" \
        "Cloudflare" "Email Routing" "MX" "Destination" "whitelist" "D1" \
        "Worker secret" "Telegram" "LLM" "VPS" "credential"
    check_doc_topics "docs/phase0/manual-steps.md" "manual-steps.md" \
        "Gmail" "Outlook" "QQ" "Telegram" "reachability"
    check_doc_topics "docs/phase0/verification-report.md" "verification-report.md" \
        "PENDING CREDENTIALS" "Command"
}

# ---------------------------------------------------------------------------
# Live checks. Every check short-circuits cleanly to SKIP when its credentials
# or tools are absent.
# ---------------------------------------------------------------------------
TMP_DIR=""
cleanup() {
    if [[ -n "$TMP_DIR" && -d "$TMP_DIR" ]]; then
        rm -rf "$TMP_DIR"
    fi
}
trap cleanup EXIT

check_mx() {
    local domain="$1" out
    if command -v dig >/dev/null 2>&1; then
        out=$(dig +short MX "$domain" 2>/dev/null) || true
        if printf '%s\n' "$out" | grep -qi 'mx\.cloudflare\.net'; then
            pass "MX: $domain has Cloudflare MX records"
            detail "$(printf '%s' "$out" | tr '\n' ';' | sed 's/;;*/; /g')"
        elif [[ -z "$out" ]]; then
            fail "MX: $domain has no MX records"
        else
            fail "MX: $domain has no *.mx.cloudflare.net record"
            detail "$(printf '%s' "$out" | tr '\n' ';' | sed 's/;;*/; /g')"
        fi
    elif command -v nslookup >/dev/null 2>&1; then
        out=$(nslookup -type=MX "$domain" 2>/dev/null) || true
        if printf '%s\n' "$out" | grep -qi 'mx\.cloudflare\.net'; then
            pass "MX: $domain has Cloudflare MX records (nslookup)"
        else
            fail "MX: $domain has no *.mx.cloudflare.net record (nslookup)"
        fi
    else
        skip "MX: neither dig nor nslookup installed (missing dependency)"
    fi
}

check_cloudflare_token() {
    local http body status
    if ! command -v curl >/dev/null 2>&1; then
        skip "Cloudflare API token: curl not installed (missing dependency)"
        return
    fi
    http=$(curl -sS --max-time 20 -o "$TMP_DIR/cf.json" -w '%{http_code}' \
        -H "Authorization: Bearer ${CLOUDFLARE_API_TOKEN}" \
        https://api.cloudflare.com/client/v4/user/tokens/verify 2>"$TMP_DIR/cf.err") || http="000"
    body=$(cat "$TMP_DIR/cf.json" 2>/dev/null || true)
    if [[ "$http" == "200" ]] && grep -Eq '"success"[[:space:]]*:[[:space:]]*true' <<<"$body"; then
        status=$(sed -n 's/.*"status"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' <<<"$body" | head -n 1)
        pass "Cloudflare API token: verified${status:+ (status: $status)}"
    elif [[ "$http" == "000" ]]; then
        fail "Cloudflare API token: network request failed"
    else
        fail "Cloudflare API token: verification failed (HTTP $http)"
    fi
}

check_telegram_getme() {
    local http body
    if ! command -v curl >/dev/null 2>&1; then
        skip "Telegram getMe: curl not installed (missing dependency)"
        return
    fi
    http=$(curl -sS --max-time 20 -o "$TMP_DIR/tg.json" -w '%{http_code}' \
        "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/getMe" 2>"$TMP_DIR/tg.err") || http="000"
    body=$(cat "$TMP_DIR/tg.json" 2>/dev/null || true)
    if [[ "$http" == "200" ]] && grep -Eq '"ok"[[:space:]]*:[[:space:]]*true' <<<"$body"; then
        pass "Telegram getMe: ok"
    elif [[ "$http" == "000" ]]; then
        fail "Telegram getMe: network request failed"
    else
        fail "Telegram getMe: failed (HTTP $http)"
    fi
}

check_telegram_chat() {
    local http body
    if ! command -v curl >/dev/null 2>&1; then
        skip "Telegram chat: curl not installed (missing dependency)"
        return
    fi
    http=$(curl -sS --max-time 20 -o "$TMP_DIR/tgc.json" -w '%{http_code}' \
        "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/getChat?chat_id=${TELEGRAM_CHAT_ID}" \
        2>"$TMP_DIR/tgc.err") || http="000"
    body=$(cat "$TMP_DIR/tgc.json" 2>/dev/null || true)
    if [[ "$http" == "200" ]] && grep -Eq '"ok"[[:space:]]*:[[:space:]]*true' <<<"$body"; then
        pass "Telegram chat: chat_id reachable"
    elif [[ "$http" == "000" ]]; then
        fail "Telegram chat: network request failed"
    else
        fail "Telegram chat: chat_id check failed (HTTP $http)"
    fi
}

check_imap() {
    local v out rc
    if [[ "${IMAP_ENABLED:-0}" != "1" ]]; then
        skip "IMAP fallback: disabled (IMAP_ENABLED != 1)"
        return
    fi
    for v in IMAP_HOST IMAP_PORT IMAP_USER IMAP_PASSWORD; do
        if [[ -z "${!v:-}" ]]; then
            skip "IMAP fallback: missing $v (missing credentials)"
            return
        fi
    done
    if ! command -v python3 >/dev/null 2>&1; then
        skip "IMAP fallback: python3 not installed (missing dependency)"
        return
    fi

    out=$(IMAP_HOST="$IMAP_HOST" IMAP_PORT="${IMAP_PORT:-993}" IMAP_USER="$IMAP_USER" \
        IMAP_PASSWORD="$IMAP_PASSWORD" IMAP_MAILBOX="${IMAP_MAILBOX:-INBOX}" \
        python3 - <<'PY' 2>&1
import imaplib
import os
import sys

host = os.environ["IMAP_HOST"]
port = int(os.environ.get("IMAP_PORT") or "993")
user = os.environ["IMAP_USER"]
imap_secret = os.environ["IMAP_PASSWORD"]
mailbox = os.environ.get("IMAP_MAILBOX") or "INBOX"

try:
    conn = imaplib.IMAP4_SSL(host, port, timeout=20)
    conn.login(user, imap_secret)
    status, _ = conn.select(mailbox, readonly=True)
    if status != "OK":
        raise RuntimeError("EXAMINE returned %s" % status)
    conn.logout()
    print("OK: login and read-only EXAMINE succeeded")
except Exception as exc:
    text = str(exc)
    if imap_secret:
        text = text.replace(imap_secret, "<redacted>")
    print("ERROR: " + text)
    sys.exit(1)
PY
    ) && rc=0 || rc=$?
    if ((rc == 0)); then
        pass "IMAP fallback: login and read-only EXAMINE succeeded"
    else
        fail "IMAP fallback: login failed"
        detail "$(printf '%s' "$out" | head -n 2)"
    fi
}

check_wrangler() {
    local rc
    if ! command -v wrangler >/dev/null 2>&1; then
        skip "wrangler whoami: wrangler not installed (missing dependency)"
        return
    fi
    if [[ -z "${CLOUDFLARE_API_TOKEN:-}" ]]; then
        skip "wrangler whoami: missing credentials"
        return
    fi
    timeout 30 wrangler whoami >/dev/null 2>&1 && rc=0 || rc=$?
    if ((rc == 0)); then
        pass "wrangler whoami: authenticated"
    else
        fail "wrangler whoami: failed (exit $rc)"
    fi
}

run_live_checks() {
    local env_found="" candidate key count=0 missing=() domain domains

    section "Environment file"
    if [[ -n "$ENV_FILE" ]]; then
        if [[ -f "$ENV_FILE" ]]; then
            env_found="$ENV_FILE"
            pass "env file: $ENV_FILE"
        else
            fail "env file not found: $ENV_FILE"
        fi
    else
        for candidate in "$ROOT_DIR/deploy/.env" "$ROOT_DIR/.env"; do
            if [[ -f "$candidate" ]]; then
                env_found="$candidate"
                break
            fi
        done
        if [[ -n "$env_found" ]]; then
            pass "env file: ${env_found#"$ROOT_DIR"/}"
        else
            skip "env file: deploy/.env or .env not found (missing credentials)"
        fi
    fi

    if [[ -n "$env_found" ]]; then
        parse_env_file "$env_found"
        if ((${#ENV_SYNTAX_ERRORS[@]} > 0)); then
            fail "env file syntax: ${#ENV_SYNTAX_ERRORS[@]} error(s)"
            local e
            for e in "${ENV_SYNTAX_ERRORS[@]}"; do detail "$e"; done
        else
            load_env_file "$env_found"
            pass "env file syntax: valid"
        fi
    fi

    section "Required environment variables"
    for key in "${REQUIRED_VARS[@]}"; do
        if [[ -n "${!key:-}" ]]; then
            count=$((count + 1))
        else
            missing+=("$key")
        fi
    done
    if ((count == 0)); then
        skip "required env vars: none set (missing credentials)"
    elif ((${#missing[@]} == 0)); then
        pass "required env vars: all ${#REQUIRED_VARS[@]} set"
    else
        skip "required env vars: $count/${#REQUIRED_VARS[@]} set; missing: ${missing[*]} (missing credentials)"
    fi

    section "DNS / MX"
    if [[ -n "${MAIL_DOMAIN:-}" ]]; then
        IFS=',' read -r -a domains <<< "$MAIL_DOMAIN"
        for domain in "${domains[@]}"; do
            domain="${domain//[[:space:]]/}"
            [[ -z "$domain" ]] && continue
            check_mx "$domain"
        done
    else
        skip "MX: MAIL_DOMAIN not set (missing credentials)"
    fi

    section "Cloudflare"
    if [[ -n "${CLOUDFLARE_API_TOKEN:-}" ]]; then
        check_cloudflare_token
    else
        skip "Cloudflare API token: missing credentials"
    fi

    section "Telegram"
    if [[ -n "${TELEGRAM_BOT_TOKEN:-}" ]]; then
        check_telegram_getme
        if [[ -n "${TELEGRAM_CHAT_ID:-}" ]]; then
            check_telegram_chat
        else
            skip "Telegram chat: TELEGRAM_CHAT_ID not set (missing credentials)"
        fi
    else
        skip "Telegram getMe: missing credentials"
        skip "Telegram chat: missing credentials"
    fi

    section "IMAP fallback"
    check_imap

    section "Wrangler"
    check_wrangler
}

# ---------------------------------------------------------------------------
# Main.
# ---------------------------------------------------------------------------
printf 'MailBrief Phase 0 preflight checker\n'
printf 'Mode: %s\n' "$MODE"
printf 'Repo: %s\n' "$ROOT_DIR"
printf 'No secret values are printed by this script.\n'

run_asset_checks

if [[ "$MODE" == "online" ]]; then
    if TMP_DIR=$(mktemp -d 2>/dev/null); then
        run_live_checks
    else
        TMP_DIR=""
        section "Live checks"
        skip "live checks: mktemp unavailable (missing dependency)"
    fi
fi

printf '\nSummary: PASS=%d FAIL=%d SKIP=%d\n' "$PASS" "$FAIL" "$SKIP"
if ((SKIP_CREDENTIALS > 0)); then
    printf 'SKIP (missing credentials): %d check(s) not executed\n' "$SKIP_CREDENTIALS"
fi
if ((FAIL > 0)); then
    printf 'RESULT: FAIL\n'
    printf 'Failed checks:\n'
    printf '  - %s\n' "${FAILED_CHECKS[@]}"
    exit 1
fi
printf 'RESULT: PASS'
if ((SKIP > 0)); then
    printf ' (%d skipped: missing credentials or optional dependencies)' "$SKIP"
fi
printf '\n'
exit 0
