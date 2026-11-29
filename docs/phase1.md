# MailBrief Phase 1 — Cloudflare Edge Layer

Status: **implementation + local verification complete; D1 and Worker deployed
2026-11-29.** Cloudflare account `<CLOUDFLARE_ACCOUNT_ID>`; D1
`mailbrief` `<D1_DATABASE_ID>` (WNAM); Worker
`<WORKER_URL>`; remote migration applied; `API_TOKEN`
secret set; live `/api/emails/pending` returns `401` without token and `200`
with token. Email Routing rules, real inbox forwarding, and the 24h cron
observation remain **PENDING**: the account currently has no zone/domain.

Scope: D1 schema, Email Worker (whitelist, 512KB truncation, HTMLRewriter
cleanup, safety valve, dedupe, `env.DB.batch()` ack, 24h TTL cron), local tests,
deploy helper, operator runbook. No VPS/Python code here (Phase 2).

## 1. Layout

```
cloudflare/
  package.json              # postal-mime + wrangler/vitest toolchain, scripts
  .npmrc                    # npm 10 peer-graph workaround (see §2)
  wrangler.toml             # DB binding, daily cron 03:15 UTC, compat date
  migrations/0001_init.sql  # PRD §4.1 schema + indexes, verbatim
  src/index.js              # fetch API, email entry, scheduled TTL
  src/inbound.js            # truncation, rescue, HTML cleanup, safety valve
  test/setup.js             # applies real migrations to test D1
  test/worker.test.js       # 27 local tests (no network/credentials)
  vitest.config.js          # vitest-pool-workers (Vitest 4 plugin API)
deploy/deploy-cloudflare.sh # D1 create, migrate, secret, deploy; dry-run mode
docs/phase1.md              # this file
```

`cloudflare/.dev.vars` is intentionally not committed. Create it locally from
`cloudflare/.dev.vars.example` for `wrangler dev`.

## 2. Local install and tests

Requires Node.js 22+ and npm 10+. The `.npmrc` sets `legacy-peer-deps=true`
because npm 10.9's arborist crashes (`Cannot read properties of null (reading
'edgesOut')`) while resolving Vitest 5 optional peers; the graph is pinned to
`vitest@4.1.x` + `@cloudflare/vitest-pool-workers@0.23.x`.

```bash
cd cloudflare
npm install
npm test
```

Expected: `Test Files 1 passed (1)`, `Tests 27 passed (27)`, no network calls.
The recorded run and its output are in
`~/MailBrief-records/reports/phase1-tests.md`.

Coverage mapped to the task sheet:

| Area | Test evidence |
|---|---|
| Forwarding-verification mail | whitelist row is `pending`, body kept |
| Complex Outlook HTML | head/style/script/svg and `<!--[if ...]>` VML comments removed |
| >512KB attachment | first 512KB only, `is_truncated=1` |
| Verification-code subject | `pending_privacy`, `body_text IS NULL`, `[CODE]`/`[AMOUNT]` |
| Whitelist precedence | `forwarding-noreply@google.com` + code subject stays `pending` |
| 64KB HTML cap | stored HTML length ≤ 65536, `is_truncated=1` |
| `/ack` atomicity | duplicate briefing insert rolls every update back |
| Failed retries | 1→2→3, third sets `failed` + `body_text=NULL` |
| 24h cron | clears only `received_at < now-86400` bodies |
| Malformed MIME | deep MIME nesting rescued with raw headers, `is_truncated=1` |
| API auth/limit | 401 without/wrong Bearer, limit clamped to 1..200 |
| Dedupe | duplicate `Message-ID` ignored; synthetic SHA-256 stable |
| Budget sanity | 5MB input truncated; wall clock < 5s, CPU-ms not measurable locally |

The Worker CPU-ms budget (PRD §6) is a Cloudflare runtime metric. Local
workerd/wall-clock numbers are **not** a substitute; confirm with
`wrangler tail`/Dashboard metrics after deploy (PENDING).

## 3. Local D1 and local Worker

Apply the real migration to local D1:

```bash
cd cloudflare
npx wrangler d1 migrations apply mailbrief --local
```

Inspect:

```bash
npx wrangler d1 execute mailbrief --local --command \
  "SELECT id, status, substr(subject,1,40) AS subject FROM emails ORDER BY received_at DESC LIMIT 5"
```

Run the Worker locally with a local token (copy `.dev.vars.example`, do not
commit the real one):

```bash
cp .dev.vars.example .dev.vars
npx wrangler dev --local --test-scheduled
```

In another terminal:

```bash
# API auth check (401/200)
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8787/api/emails/pending
curl -sS -H "Authorization: Bearer dev-token" \
  "http://127.0.0.1:8787/api/emails/pending?limit=5"

# Trigger the scheduled handler locally (wrangler --test-scheduled endpoint)
curl -sS "http://127.0.0.1:8787/__scheduled?cron=15+3+*+*+*"
```

Local `wrangler dev` cannot receive real Email Routing mail. Use
`npm test` (or `vitest`) for inbound email simulation; this is why the inbound
tests call the handler directly with constructed RFC822 messages.

## 4. Deploy

Credentials come from `deploy/.env` (see `deploy/env.example`) or the invoking
environment. Required: `CLOUDFLARE_API_TOKEN` (Workers Scripts Edit + D1 Edit)
and `API_TOKEN` (32+ random bytes, e.g. `openssl rand -hex 32`).
`CLOUDFLARE_ACCOUNT_ID` is optional but recommended.

```bash
cp deploy/env.example deploy/.env
chmod 600 deploy/.env
# edit deploy/.env: CLOUDFLARE_API_TOKEN, CLOUDFLARE_ACCOUNT_ID, MAIL_DOMAIN, API_TOKEN

bash deploy/deploy-cloudflare.sh --dry-run   # prints the plan, no API calls
bash deploy/deploy-cloudflare.sh             # refuses without the two secrets
```

The real run performs, in order:

1. `npm ci`/`npm install` in `cloudflare/` if `node_modules` is absent.
2. Finds the D1 database named `mailbrief` via `wrangler d1 list --json`; creates
   it with `wrangler d1 create mailbrief` if missing.
3. Copies `wrangler.toml` to the ignored `.wrangler.deploy.toml`, writes the
   returned UUID there, and passes that config to wrangler.
4. `wrangler d1 migrations apply mailbrief --remote -y`.
5. `wrangler secret put API_TOKEN` (value piped via stdin, never printed).
6. Optional `FORWARDING_WHITELIST` secret if set (comma-separated addresses).
7. `wrangler deploy`.

Nothing is committed or pushed. The tracked `wrangler.toml` always keeps the
all-zero placeholder; the resolved UUID lives only in the ignored temporary
deploy config.

### Manual Email Routing step (PENDING CREDENTIALS)

After the Worker exists, in Cloudflare Dashboard → the `MAIL_DOMAIN` zone →
**Email Routing**:

1. Enable Email Routing and verify the destination mailbox addresses.
2. Add custom addresses `gmail@MAIL_DOMAIN`, `outlook@MAIL_DOMAIN`,
   `qq@MAIL_DOMAIN`, each with action **Send to a Worker** → `mailbrief`.
3. Keep DNS/MX records as Email Routing configured them.
4. Do **not** add a `message.forward()` call: the Worker stores the
   provider forwarding-confirmation mail as a normal `pending` row so the user
   can confirm from the brief/D1.

Set `MAILBRIEF_API_BASE_URL` in `deploy/.env` to the deployed URL (printed by
`wrangler deploy`), no trailing slash.

## 5. Post-deploy checks (exact commands)

Load the environment through the repo helper (literal parsing, no shell
expansion):

```bash
. scripts/load_env.sh
```

API and schema:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' \
  "$MAILBRIEF_API_BASE_URL/api/emails/pending"                 # expect 401
curl -sS -H "Authorization: Bearer $API_TOKEN" \
  "$MAILBRIEF_API_BASE_URL/api/emails/pending?limit=5" | python3 -m json.tool
curl -sS -H "Authorization: Bearer $API_TOKEN" \
  "$MAILBRIEF_API_BASE_URL/api/briefings/latest" | python3 -m json.tool

cd cloudflare
npx wrangler d1 execute mailbrief --remote --command \
  "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
npx wrangler d1 execute mailbrief --remote --command \
  "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='emails'"
npx wrangler tail mailbrief
```

Expected API shapes (Phase 2 depends on these):

- `GET /api/emails/pending` → `{ "count": n, "emails": [ ... ] }`, rows in
  `received_at ASC`, `status IN ('pending','pending_privacy')`,
  `retry_count < 3`.
- `POST /api/emails/ack` → `{ "ok": true, "briefing_id": "..." }` on success;
  any failed D1 statement → HTTP 500 and no state change.
- `GET /api/briefings/latest` → `{ "briefing": row | null }`.

### Phase 1 acceptance emails

Send the four mails to the three routed addresses (`gmail@`, `outlook@`,
`qq@`). Use `wrangler tail` while sending.

1. **Forwarding verification** — trigger a real Gmail/Outlook/QQ forwarding
   confirmation. Check:
   ```sql
   SELECT source_account, from_addr, status, body_text IS NOT NULL AS has_body
     FROM emails WHERE from_addr LIKE '%forwarding%' OR from_addr LIKE '%noreply%'
     ORDER BY received_at DESC LIMIT 5;
   ```
   Expect `status='pending'` and body present even if the subject contains
   `verification code`.
2. **Complex Outlook HTML** — an Outlook message with VML conditional comments,
   `<style>`, `<script>`, `<svg>`. Check:
   ```sql
   SELECT id, body_format, instr(body_text, '<style') AS style,
          instr(body_text, '<script') AS script, instr(body_text, '<svg') AS svg,
          instr(body_text, '<!--') AS comment
     FROM emails WHERE subject = '<your test subject>';
   ```
   Expect `body_format='html'`, and 0 for every `instr`.
3. **Large attachment** — a message with a >512KB attachment (raw >512KB).
   ```sql
   SELECT subject, is_truncated, has_attachments, attachment_names
     FROM emails WHERE subject = '<large test subject>';
   ```
   Expect `is_truncated=1`, `has_attachments=1`, names only (no binary).
4. **Verification-code subject** — e.g.
   `Your verification code is 123456, $199.00 due`.
   ```sql
   SELECT status, subject, body_text FROM emails
    WHERE subject LIKE '%[CODE]%' OR subject LIKE '%[AMOUNT]%';
   ```
   Expect `status='pending_privacy'`, `body_text` is NULL, subject has
   `[CODE]` and `[AMOUNT]`.

Also confirm no bounce: the source mailbox must show the mail as delivered
(no delivery-failure notification). `wrangler tail` must show no
`mailbrief:email_failure`.

### `POST /api/emails/ack` smoke check

After the four emails exist (this destroys their bodies — do it on test mail):

```bash
curl -sS -X POST -H "Authorization: Bearer $API_TOKEN" \
  -H 'content-type: application/json' \
  "$MAILBRIEF_API_BASE_URL/api/emails/ack" \
  -d '{"briefing":{"id":"phase1_smoke_manual","trigger_type":"manual","total_count":1,"summarized_count":1,"privacy_skipped_count":0,"noise_skipped_count":0,"failed_count":0,"content_text":"smoke","push_channel":"telegram","push_status":"sent"},"succeeded":[{"id":"<uuid>","status":"summarized","category":"info","ai_summary":"smoke"}],"failed":[]}'
```

Then verify the row is `summarized`, `body_text NULL`, `briefing_id` set, and
the briefing row exists.

### 24h TTL cron (PENDING)

Cron `15 3 * * *` UTC is installed by `wrangler.toml`. Verify after a deployed
day:

```sql
SELECT COUNT(*) FROM emails
 WHERE received_at < (strftime('%s','now') - 86400) AND body_text IS NOT NULL;
```

Expect `0`. The automated local test verifies the handler logic; the schedule
itself can only be observed on Cloudflare.

## 6. Security and operational notes

- `API_TOKEN`, `CLOUDFLARE_API_TOKEN`, Telegram/LLM keys live only in
  `deploy/.env`, `cloudflare/.dev.vars`, or Wrangler secrets. None are in the
  Worker source, D1 schema, or tests.
- Account-takeover mail bodies never reach D1; all other bodies are NULLed by
  `/ack` in the same batch and by the daily TTL.
- The safety valve matches only the PRD high-confidence phrases, including
  `reset password`, and never a bare `code`. The check runs on
  `from_addr` + `subject` only; mail bodies are not scanned.
- Inbound `email()` has no uncaught path: parse failures rescue raw headers,
  and stream failures are logged without throwing, so Email Routing does not
  emit a bounce.
- Attachments are never stored; only names are kept.
- `wrangler.toml` pins `compatibility_date = "2026-08-22"`, the newest date the
  locally installed workerd accepts. Raise only after upgrading wrangler/
  workerd and rerunning `npm test`.

## 7. What remains unverified without credentials

- Real D1 database creation and remote migration.
- Real Worker deploy, secret installation, and Email Routing rules.
- The four acceptance mails through real Gmail/Outlook/QQ forwarding.
- Worker CPU-ms/memory metrics and the daily cron schedule in Cloudflare.
- `MAILBRIEF_API_BASE_URL` reachability.

All local verification commands and outputs are recorded in
`~/MailBrief-records/reports/phase1-tests.md`.
