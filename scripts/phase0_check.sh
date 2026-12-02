#!/usr/bin/env bash
#
# MailBrief v3 preflight checker.
#
# Usage:
#   scripts/phase0_check.sh [--offline] [--env-file PATH]
#
# Modes:
#   --offline   Validate repository assets, shell syntax, the Python package,
#               rules.yaml, deploy/env.example and the deploy templates.
#               No credential file is read, no network request is made, and
#               the check set is complete: FAIL=0 and SKIP=0 on success.
#   (default)   Run the same offline checks, then report whether the live env
#               file has the required credential keys. Values are never
#               printed and no network request is made; missing credentials
#               are reported as SKIP.
#
# Exit codes:
#   0  All executed checks passed.
#   1  At least one executed check failed.
#   2  Usage error.
#
# This script never prints secret values. The v1 key and pattern names are
# assembled from shell fragments so this file cannot match its own scan.
set -u -o pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
ENV_TEMPLATE="$ROOT_DIR/deploy/env.example"

MODE="online"
ENV_FILE=""

usage() {
    cat <<'EOF'
Usage: scripts/phase0_check.sh [--offline] [--env-file PATH]

  --offline        Validate assets/templates/package only (no credentials, no network).
  --env-file PATH  Inspect PATH in the default mode (default: deploy/.env, then .env).
  -h, --help       Show this help.

Exit codes: 0 = pass, 1 = failure, 2 = usage error.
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
                printf 'error: --env-file requires a path\n' >&2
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
            printf 'error: unknown argument: %s\n' "$1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

PASS=0
FAIL=0
SKIP=0
FAILED_CHECKS=()

pass()    { PASS=$((PASS + 1)); printf '[PASS] %s\n' "$*"; }
fail()    { FAIL=$((FAIL + 1)); FAILED_CHECKS+=("$*"); printf '[FAIL] %s\n' "$*"; }
skip()    { SKIP=$((SKIP + 1)); printf '[SKIP] %s\n' "$*"; }
detail()  { printf '       %s\n' "$*"; }
section() { printf '\n== %s ==\n' "$*"; }

# ---------------------------------------------------------------------------
# Required assets and removed v1 assets.
# ---------------------------------------------------------------------------
REQUIRED_FILES=(
    "deploy/env.example"
    "deploy/mailbrief-bot.service"
    "deploy/mailbrief.cron"
    "deploy/install-vps.sh"
    "scripts/load_env.sh"
    "scripts/soak_test.sh"
    "vps/pyproject.toml"
    "vps/uv.lock"
    "vps/rules.yaml"
    "vps/src/mailbrief/config.py"
    "vps/src/mailbrief/pipeline.py"
    "vps/src/mailbrief/push.py"
    "vps/src/mailbrief/storage.py"
    "vps/tests/soak_cycles.py"
    "vps/tests/test_deploy_lock_path.py"
    "vps/tests/support/mock_sources.py"
    "vps/tests/zero_body_scan.py"
    "vps/README.md"
    "docs/PRD_v2.md"
    "docs/PRD_v3.md"
)

REMOVED_PATHS=(
    "deploy/deploy-cloud""flare.sh"
    "docs/PRD.md"
    "docs/phase1.md"
    "docs/phase2.md"
    "docs/phase3.md"
    "docs/phase0"
)

# v1-only env keys. Fragments keep the forbidden strings out of this file.
V1_CLOUD='CLOUD''FLARE_'
V1_KEYS=(
    "${V1_CLOUD}API""_TOKEN"
    "${V1_CLOUD}ACCOUNT_ID"
    "${V1_CLOUD}ZONE_ID"
    'API''_TOKEN'
    'MAILBRIEF_API''_BASE_URL'
    'MAIL''_DOMAIN'
    'IMAP''_ENABLED'
    'IMAP''_HOST'
    'IMAP''_PORT'
    'IMAP''_USER'
    'IMAP''_PASSWORD'
    'IMAP''_MAILBOX'
    'IMAP''_ACCOUNT'
)

REQUIRED_KEYS=(
    "TELEGRAM_BOT_TOKEN"
    "TELEGRAM_CHAT_ID"
    "OPENAI_BASE_URL"
    "OPENAI_API_KEY"
    "OPENAI_MODEL"
    "MAILBRIEF_STATE_DIR"
    "MAILBRIEF_MAX_EMAILS_PER_RUN"
    "MAILBRIEF_ALERT_COOLDOWN_SECONDS"
    "MAILBRIEF_DISPLAY_TIMEZONE"
    "OUTLOOK_CLIENT_ID"
    "GMAIL_IMAP_USER"
    "GMAIL_IMAP_PASSWORD"
    "QQ_IMAP_USER"
    "QQ_IMAP_PASSWORD"
)

SECRET_KEYS=(
    "TELEGRAM_BOT_TOKEN"
    "OPENAI_API_KEY"
    "GMAIL_IMAP_PASSWORD"
    "QQ_IMAP_PASSWORD"
    "MAILBRIEF_TRIGGER_TOKEN"
    "FEISHU_WEBHOOK_URL"
    "WECOM_WEBHOOK_URL"
    "BARK_URL"
)

# ---------------------------------------------------------------------------
# Helpers.
# ---------------------------------------------------------------------------
has_key() {
    local needle="$1" key
    for key in "${ENV_KEYS[@]}"; do
        [[ "$key" == "$needle" ]] && return 0
    done
    return 1
}

file_value() {
    local file="$1" key="$2" line
    line=$(grep -E "^[[:space:]]*(export[[:space:]]+)?${key}=" "$file" 2>/dev/null | tail -n 1) || true
    [[ -z "$line" ]] && { printf ''; return; }
    printf '%s' "${line#*=}"
}

parse_env_file() {
    local file="$1" line key lineno=0 existing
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

check_contains() {
    local file="$1" needle="$2" label="$3"
    if grep -Fq -- "$needle" "$file"; then
        pass "$label"
    else
        fail "$label (missing: $needle)"
    fi
}

# ---------------------------------------------------------------------------
# Offline checks.
# ---------------------------------------------------------------------------
check_assets() {
    section "Repository assets"
    local path
    for path in "${REQUIRED_FILES[@]}"; do
        if [[ -s "$ROOT_DIR/$path" ]]; then
            pass "asset present: $path"
        else
            fail "asset missing or empty: $path"
        fi
    done
    for path in "${REMOVED_PATHS[@]}"; do
        if [[ -e "$ROOT_DIR/$path" ]]; then
            fail "v1 asset still present: $path"
        else
            pass "v1 asset removed: $path"
        fi
    done
}

check_shell_syntax() {
    section "Shell syntax"
    local files=(
        "deploy/install-vps.sh"
        "deploy/mailbrief.cron"
        "scripts/phase0_check.sh"
        "scripts/soak_test.sh"
        "scripts/load_env.sh"
    )
    local file out
    for file in "${files[@]}"; do
        if out=$(bash -n "$ROOT_DIR/$file" 2>&1); then
            pass "bash -n: $file"
        else
            fail "bash -n: $file"
            detail "$out"
        fi
    done
}

check_python_package() {
    section "Python package"
    PYTHON_BIN=""
    if [[ -x "$ROOT_DIR/vps/.venv/bin/python" ]]; then
        PYTHON_BIN="$ROOT_DIR/vps/.venv/bin/python"
    else
        fail "python: vps/.venv/bin/python missing (run: cd vps && uv sync --frozen)"
        return
    fi

    local out
    if out=$("$PYTHON_BIN" - <<'PY' 2>&1
import sys
if sys.version_info < (3, 11):
    print(f"python {sys.version.split()[0]} < 3.11")
    raise SystemExit(1)
print(f"python {sys.version.split()[0]}")
PY
    ); then
        pass "Python version: $out"
    else
        fail "Python version: requires >= 3.11 ($out)"
    fi

    if out=$(cd "$ROOT_DIR/vps" && PYTHONPATH="$ROOT_DIR/vps/src" "$PYTHON_BIN" \
        -c 'import mailbrief; print(mailbrief.__version__)' 2>&1); then
        pass "mailbrief import: version $out"
    else
        fail "mailbrief import failed"
        detail "$out"
    fi

    if out=$(cd "$ROOT_DIR" && PYTHONPATH="$ROOT_DIR/vps/src" "$PYTHON_BIN" \
        -c 'from mailbrief.rules_engine import RulesStore; RulesStore("vps/rules.yaml").load()' 2>&1); then
        pass "rules.yaml: loads through RulesStore"
    else
        fail "rules.yaml: RulesStore load failed"
        detail "$out"
    fi

    if out=$(cd "$ROOT_DIR/vps" && PYTHONPATH="$ROOT_DIR/vps/src" "$PYTHON_BIN" \
        tests/zero_body_scan.py --help 2>&1); then
        pass "zero_body_scan.py: executable entrypoint"
    else
        fail "zero_body_scan.py: cannot run --help"
        detail "$out"
    fi
}

check_env_template() {
    section "Environment template"
    local file="$ENV_TEMPLATE"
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

    local forbidden=() key
    for key in "${ENV_KEYS[@]}"; do
        if [[ "$key" == "$V1_CLOUD"* ]]; then
            forbidden+=("$key")
            continue
        fi
        local candidate
        for candidate in "${V1_KEYS[@]}"; do
            [[ "$key" == "$candidate" ]] && forbidden+=("$key")
        done
    done
    if ((${#forbidden[@]} > 0)); then
        fail "env template: v1 keys present: ${forbidden[*]}"
    else
        pass "env template: no v1 deployment keys"
    fi

    local missing=()
    for key in "${REQUIRED_KEYS[@]}"; do
        has_key "$key" || missing+=("$key")
    done
    if ((${#missing[@]} > 0)); then
        fail "env template missing keys: ${missing[*]}"
    else
        pass "env template: all ${#REQUIRED_KEYS[@]} required keys documented"
    fi

    local leaked=() value
    for key in "${SECRET_KEYS[@]}"; do
        value=$(file_value "$file" "$key")
        [[ -n "$value" ]] && leaked+=("$key")
    done
    if ((${#leaked[@]} > 0)); then
        fail "env template: secret fields must be empty: ${leaked[*]}"
    else
        pass "env template: secret fields are empty"
    fi

    local limit cooldown tz
    limit=$(file_value "$file" "MAILBRIEF_MAX_EMAILS_PER_RUN")
    cooldown=$(file_value "$file" "MAILBRIEF_ALERT_COOLDOWN_SECONDS")
    tz=$(file_value "$file" "MAILBRIEF_DISPLAY_TIMEZONE")
    if [[ "$limit" == "100" && "$cooldown" == "0" && "$tz" == "Asia/Shanghai" ]]; then
        pass "env template: run cap 100, alert cooldown 0, display timezone Asia/Shanghai"
    else
        fail "env template: expected MAILBRIEF_MAX_EMAILS_PER_RUN=100, MAILBRIEF_ALERT_COOLDOWN_SECONDS=0 and MAILBRIEF_DISPLAY_TIMEZONE=Asia/Shanghai (got '$limit'/'$cooldown'/'$tz')"
    fi
}

check_deploy_templates() {
    section "Deploy templates"
    local service="$ROOT_DIR/deploy/mailbrief-bot.service"
    local cron="$ROOT_DIR/deploy/mailbrief.cron"
    local installer="$ROOT_DIR/deploy/install-vps.sh"

    local missing=()
    grep -Fq -- "Environment=MAILBRIEF_STATE_DIR=@STATE_DIR@" "$service" || missing+=("Environment=MAILBRIEF_STATE_DIR")
    grep -Fq -- "Environment=MAILBRIEF_LOCK_PATH=@STATE_DIR@/mailbrief.lock" "$service" || missing+=("Environment=MAILBRIEF_LOCK_PATH")
    grep -Fq -- "ReadWritePaths=@STATE_DIR@" "$service" || missing+=("ReadWritePaths")
    grep -Fq -- "ProtectSystem=strict" "$service" || missing+=("ProtectSystem=strict")
    grep -Fq -- "Documentation=file://@ROOT@/docs/PRD_v3.md" "$service" || missing+=("Documentation=PRD_v3")
    grep -Fq -- "/tmp/mailbrief.lock" "$service" && missing+=("state-dir lock (found /tmp lock)")
    if ((${#missing[@]} > 0)); then
        fail "systemd unit: ${missing[*]}"
    else
        pass "systemd unit: state dir, shared lock, ReadWritePaths, PRD docs"
    fi

    missing=()
    grep -Fq -- "MAILBRIEF_STATE_DIR=@STATE_DIR@" "$cron" || missing+=("MAILBRIEF_STATE_DIR")
    grep -Fq -- "MAILBRIEF_LOCK_PATH=@STATE_DIR@/mailbrief.lock" "$cron" || missing+=("MAILBRIEF_LOCK_PATH")
    grep -Fq -- "deploy/.env" "$cron" || missing+=("deploy/.env")
    grep -Fq -- "/tmp/mailbrief.lock" "$cron" && missing+=("state-dir lock (found /tmp lock)")
    if ((${#missing[@]} > 0)); then
        fail "cron template: ${missing[*]}"
    else
        pass "cron template: same env, state dir and lock as the bot"
    fi

    if grep -Fq -- '0 2,6,10,14 * * *' "$cron"; then
        pass "cron template: 4x daily schedule 0 2,6,10,14 * * * (UTC = 10/14/18/22 Asia/Shanghai)"
    else
        fail "cron template: missing exact schedule 0 2,6,10,14 * * *"
    fi
    if grep -Fq -- '*/30' "$cron"; then
        fail "cron template: stale */30 schedule still present"
    else
        pass "cron template: stale */30 schedule removed"
    fi

    missing=()
    grep -Fq -- '@STATE_DIR@' "$installer" || missing+=("@STATE_DIR@ token")
    grep -Fq -- 'rendered//@STATE_DIR@' "$installer" || missing+=("@STATE_DIR@ substitution")
    grep -Fq -- 'rendered//@ROOT@' "$installer" || missing+=("@ROOT@ substitution")
    grep -Fq -- 'mailbrief.db' "$installer" || missing+=("state file description")
    grep -Fq -- 'v3' "$installer" || missing+=("v3 version marker")
    if ((${#missing[@]} > 0)); then
        fail "installer: ${missing[*]}"
    else
        pass "installer: renders @ROOT@/@STATE_DIR@ and describes v3 state"
    fi
}

check_no_v1_references() {
    section "v1 reference scan"
    local pattern file lineno hits=()
    pattern="${V1_CLOUD}|API""_TOKEN|MAILBRIEF_API""_BASE_URL|imap""_cursor|worker""_api|cloud""flare"
    while IFS= read -r -d '' file && IFS=: read -r lineno _; do
        hits+=("${file#"$ROOT_DIR/"}:$lineno v1_reference")
        ((${#hits[@]} < 8)) || break
    done < <(grep -rInEoZ \
        --exclude-dir=.git \
        --exclude-dir=.venv \
        --exclude-dir=__pycache__ \
        --exclude-dir=.pytest_cache \
        --exclude-dir=.wrangler \
        --exclude-dir=node_modules \
        --exclude=.env \
        --exclude='*.log' \
        --exclude='*.db' \
        --exclude='*.db-*' \
        --exclude='*.pyc' \
        -- "$pattern" "$ROOT_DIR" 2>/dev/null)
    if ((${#hits[@]} > 0)); then
        fail "v1 references remain in the repository"
        for file in "${hits[@]}"; do detail "$file"; done
    else
        pass "v1 reference scan: clean"
    fi
}

check_docs() {
    section "Documentation"
    local prd="$ROOT_DIR/docs/PRD_v3.md"
    local readme="$ROOT_DIR/vps/README.md"
    local missing=() needle
    for needle in \
        'summary_points' \
        'synthesize_batch' \
        '本轮概览' \
        '待办清单' \
        'display_timezone' \
        'MAILBRIEF_MAX_EMAILS_PER_RUN' \
        'MAILBRIEF_ALERT_COOLDOWN_SECONDS' \
        '0 2,6,10,14 * * *' \
        '正文零落盘' \
        'commit_failed' \
        'GONE_FALLBACK_SECONDS' \
        'BODY.PEEK' \
        'MAILBRIEF_STATE_DIR'; do
        grep -Fq -- "$needle" "$prd" || missing+=("$needle")
    done
    if ((${#missing[@]} > 0)); then
        fail "PRD_v3.md missing implementation topics: ${missing[*]}"
    else
        pass "PRD_v3.md: two-stage contract, schedule, privacy and exit status"
    fi

    missing=()
    for needle in \
        'phase0_check.sh --offline' \
        'soak_test.sh' \
        'PRD_v3.md' \
        'MAILBRIEF_STATE_DIR' \
        'MAILBRIEF_DISPLAY_TIMEZONE'; do
        grep -Fq -- "$needle" "$readme" || missing+=("$needle")
    done
    if ((${#missing[@]} > 0)); then
        fail "vps/README.md missing topics: ${missing[*]}"
    else
        pass "vps/README.md: v3 architecture, verification commands and state dir"
    fi
}

# Code contract markers land with t1/t2/t3; each check turns green once the
# corresponding module implements the frozen v3 interface.
check_code_contracts() {
    section "Code contract markers"
    local spec file needle
    for spec in \
        "vps/src/mailbrief/models.py|summary_points" \
        "vps/src/mailbrief/llm.py|synthesize_batch" \
        "vps/src/mailbrief/config.py|MAILBRIEF_DISPLAY_TIMEZONE" \
        "vps/src/mailbrief/pipeline.py|batch_overview_fallback" \
        "vps/src/mailbrief/briefing.py|本轮概览"; do
        file=${spec%%|*}
        needle=${spec#*|}
        if [[ ! -f "$ROOT_DIR/$file" ]]; then
            fail "code contract: $file missing"
        elif grep -Fq -- "$needle" "$ROOT_DIR/$file"; then
            pass "code contract: $file contains $needle"
        else
            fail "code contract: $file missing $needle"
        fi
    done
}

run_offline_checks() {
    check_assets
    check_shell_syntax
    check_python_package
    check_env_template
    check_deploy_templates
    check_no_v1_references
    check_docs
    check_code_contracts
}

# ---------------------------------------------------------------------------
# Default-mode credential presence report. No network, no value printing.
# ---------------------------------------------------------------------------
run_credential_report() {
    section "Credential presence (offline inspection)"
    local file="$ENV_FILE" candidate
    if [[ -z "$file" ]]; then
        for candidate in "$ROOT_DIR/deploy/.env" "$ROOT_DIR/.env"; do
            if [[ -f "$candidate" ]]; then
                file="$candidate"
                break
            fi
        done
    fi
    if [[ -z "$file" || ! -f "$file" ]]; then
        skip "env file: not found (missing credentials)"
        return
    fi
    pass "env file: ${file#"$ROOT_DIR"/}"

    parse_env_file "$file"
    if ((${#ENV_SYNTAX_ERRORS[@]} > 0)); then
        fail "env file syntax: ${#ENV_SYNTAX_ERRORS[@]} error(s)"
        local e
        for e in "${ENV_SYNTAX_ERRORS[@]}"; do detail "$e"; done
        return
    fi

    local missing=() key
    for key in OPENAI_API_KEY OPENAI_MODEL TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID; do
        [[ -n "$(file_value "$file" "$key")" ]] || missing+=("$key")
    done
    local outlook gmail qq
    outlook=$(file_value "$file" "OUTLOOK_CLIENT_ID")
    gmail=$(file_value "$file" "GMAIL_IMAP_USER")
    qq=$(file_value "$file" "QQ_IMAP_USER")
    if [[ -z "$outlook" && -z "$gmail" && -z "$qq" ]]; then
        missing+=("one email source")
    fi
    if ((${#missing[@]} > 0)); then
        skip "credentials: incomplete: ${missing[*]} (missing credentials)"
    else
        pass "credentials: required keys present (not verified online)"
    fi
}

# ---------------------------------------------------------------------------
# Main.
# ---------------------------------------------------------------------------
printf 'MailBrief v3 preflight checker\n'
printf 'Mode: %s\n' "$MODE"
printf 'Repo: %s\n' "$ROOT_DIR"
printf 'No secret values are printed by this script.\n'

run_offline_checks

if [[ "$MODE" == "online" ]]; then
    run_credential_report
fi

printf '\nSummary: PASS=%d FAIL=%d SKIP=%d\n' "$PASS" "$FAIL" "$SKIP"
if ((FAIL > 0)); then
    printf 'RESULT: FAIL\n'
    printf 'Failed checks:\n'
    printf '  - %s\n' "${FAILED_CHECKS[@]}"
    exit 1
fi
printf 'RESULT: PASS'
if ((SKIP > 0)); then
    printf ' (%d skipped: missing credentials)' "$SKIP"
fi
printf '\n'
exit 0
