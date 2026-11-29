#!/usr/bin/env bash
#
# MailBrief Phase 1 deploy helper.
#
# Creates (idempotently) the D1 database, copies wrangler.toml to an ignored
# temporary config with the resolved UUID, applies remote migrations, installs
# the API_TOKEN secret and deploys the Worker. The tracked wrangler.toml is
# never modified. It never prints secret values and refuses to touch Cloudflare
# unless CLOUDFLARE_API_TOKEN and API_TOKEN are present.
#
# Usage:
#   bash deploy/deploy-cloudflare.sh [--dry-run] [--help]
#
# Configuration comes from deploy/.env (see deploy/env.example) or from the
# invoking environment; existing environment variables win.
#
# Cloudflare Email Routing rules and domain/DNS setup are deliberately manual:
# they depend on the account's verified zones and destination addresses.
set -Eeuo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
CF_DIR="$ROOT/cloudflare"
DEPLOY_CONFIG="$CF_DIR/.wrangler.deploy.toml"
ENV_FILE="${MAILBRIEF_ENV_FILE:-$ROOT/deploy/.env}"
DB_NAME="${D1_DATABASE_NAME:-mailbrief}"

DRY_RUN=0

cleanup() { rm -f -- "$DEPLOY_CONFIG"; }
trap cleanup EXIT

usage() {
    sed -n '2,18p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=1 ;;
        -h|--help) usage; exit 0 ;;
        *)
            printf 'unknown argument: %s\n' "$arg" >&2
            exit 2
            ;;
    esac
done

die() {
    printf 'deploy: %s\n' "$*" >&2
    exit 1
}

if [[ -f "$ENV_FILE" ]]; then
    # shellcheck source=../scripts/load_env.sh
    . "$ROOT/scripts/load_env.sh" "$ENV_FILE"
elif [[ "$DRY_RUN" -eq 0 ]]; then
    printf 'deploy: note: %s not found; using the current environment\n' "$ENV_FILE" >&2
fi

missing=()
[[ -n "${CLOUDFLARE_API_TOKEN:-}" ]] || missing+=(CLOUDFLARE_API_TOKEN)
[[ -n "${API_TOKEN:-}" ]] || missing+=(API_TOKEN)

if (( ${#missing[@]} > 0 )); then
    if [[ "$DRY_RUN" -eq 1 ]]; then
        printf 'deploy: dry-run: missing %s; a real run would refuse\n' \
            "${missing[*]}" >&2
    else
        die "refusing to run: missing ${missing[*]} (set them in $ENV_FILE or the environment)"
    fi
fi

if [[ -n "${CLOUDFLARE_ACCOUNT_ID:-}" ]]; then
    export CLOUDFLARE_ACCOUNT_ID
fi

resolve_db_id() {
    npx --no-install wrangler d1 list --json 2>/dev/null |
        node -e '
            const fs = require("fs");
            const name = process.argv[1];
            let parsed;
            try { parsed = JSON.parse(fs.readFileSync(0, "utf8")); } catch { process.exit(0); }
            const rows = Array.isArray(parsed) ? parsed : (Array.isArray(parsed.result) ? parsed.result : []);
            const hit = rows.find((r) => r && r.name === name);
            if (hit) process.stdout.write(hit.uuid || hit.id || "");
        ' "$DB_NAME"
}

create_db() {
    local out id
    printf 'Creating D1 database "%s"\n' "$DB_NAME" >&2
    if ! out="$(npx --no-install wrangler d1 create "$DB_NAME" 2>&1)"; then
        printf '%s\n' "$out" >&2
        return 1
    fi
    printf '%s\n' "$out" >&2
    id="$(printf '%s\n' "$out" | sed -n 's/^database_id = "\([^"]*\)".*/\1/p' | head -n 1)"
    printf '%s' "$id"
}

if [[ "$DRY_RUN" -eq 1 ]]; then
    printf 'DRY RUN: no Cloudflare API calls, migrations or deploys will run.\n'
    printf '  1. cd %s && npm ci (or npm install)\n' "$CF_DIR"
    printf '  2. npx wrangler d1 list --json | find "%s", else npx wrangler d1 create "%s"\n' "$DB_NAME" "$DB_NAME"
    printf '  3. copy wrangler.toml to .wrangler.deploy.toml, set database_id there, and pass --config to wrangler\n'
    printf '  4. npx wrangler d1 migrations apply "%s" --remote -y --config .wrangler.deploy.toml\n' "$DB_NAME"
    printf '  5. printf %%s "$API_TOKEN" | npx wrangler secret put API_TOKEN --config .wrangler.deploy.toml\n'
    if [[ -n "${FORWARDING_WHITELIST:-}" ]]; then
        printf '  6. printf %%s "$FORWARDING_WHITELIST" | npx wrangler secret put FORWARDING_WHITELIST --config .wrangler.deploy.toml\n'
    fi
    printf '  *. npx wrangler deploy --config .wrangler.deploy.toml\n'
    exit 0
fi

cd "$CF_DIR"

if [[ ! -d node_modules ]]; then
    npm ci --no-audit --no-fund || npm install --no-audit --no-fund
fi

DB_ID="$(resolve_db_id || true)"
if [[ -z "$DB_ID" ]]; then
    DB_ID="$(create_db || true)"
    if [[ -z "$DB_ID" ]]; then
        DB_ID="$(resolve_db_id || true)"
    fi
fi
[[ -n "$DB_ID" ]] || die "could not create or resolve D1 database \"$DB_NAME\""

if ! grep -Eq '^database_id = ".*"$' "$CF_DIR/wrangler.toml"; then
    die "wrangler.toml has no database_id line"
fi
cp -- "$CF_DIR/wrangler.toml" "$DEPLOY_CONFIG"
sed -i -E "s|^database_id = \".*\"$|database_id = \"${DB_ID}\"|" "$DEPLOY_CONFIG"
printf 'D1 database "%s" -> %s (temporary config; wrangler.toml unchanged)\n' "$DB_NAME" "$DB_ID"

printf 'Applying D1 migrations to the remote database\n'
npx --no-install wrangler d1 migrations apply "$DB_NAME" --remote -y --config "$DEPLOY_CONFIG"

printf 'Installing API_TOKEN secret (value not printed)\n'
printf '%s' "$API_TOKEN" | npx --no-install wrangler secret put API_TOKEN --config "$DEPLOY_CONFIG"

if [[ -n "${FORWARDING_WHITELIST:-}" ]]; then
    printf 'Installing optional FORWARDING_WHITELIST secret (value not printed)\n'
    printf '%s' "$FORWARDING_WHITELIST" | npx --no-install wrangler secret put FORWARDING_WHITELIST --config "$DEPLOY_CONFIG"
fi

printf 'Deploying Worker\n'
npx --no-install wrangler deploy --config "$DEPLOY_CONFIG"

cat <<'EOF'

Deployed. Remaining account/domain-dependent steps are MANUAL (PENDING):
  1. Cloudflare dashboard -> Email Routing -> enable for MAIL_DOMAIN, verify
     destination addresses, then create routing rules:
       gmail@MAIL_DOMAIN   -> Worker mailbrief
       outlook@MAIL_DOMAIN -> Worker mailbrief
       qq@MAIL_DOMAIN      -> Worker mailbrief
     The rules must be in place before sending the Phase 1 test mails.
  2. Set MAILBRIEF_API_BASE_URL in deploy/.env to the deployed Worker URL and
     run the post-deploy checks in docs/phase1.md.
EOF
