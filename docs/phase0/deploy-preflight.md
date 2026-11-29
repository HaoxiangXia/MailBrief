# MailBrief Phase 0 — Deployment Preflight Checklist

Status: template for execution. Record every item's final status in
[`verification-report.md`](verification-report.md). Never paste secret values
into this file or any other file inside the repository.

Scope: this checklist gates Phase 1 (Cloudflare edge) and Phase 2 (VPS engine).
Items that need account access are recorded as **PENDING CREDENTIALS** in the
verification report until the corresponding access is available.

## 0. How to use this checklist

1. Copy `deploy/env.example` to `deploy/.env` and fill it in (`chmod 600 deploy/.env`).
2. Work through sections 1–11 once per deployment.
3. Run `scripts/phase0_check.sh --offline` for asset verification.
4. Run `scripts/phase0_check.sh` with `deploy/.env` present for live checks.
5. Record command and observed evidence for every item in `verification-report.md`.
6. Any `FAIL` blocks the phase; every `PENDING CREDENTIALS` item needs an owner
   and the blocking credential recorded (no fabricated verification date).

## 1. Cloudflare account and plan

- [ ] Account email verified and 2FA enabled.
- [ ] Plan confirmed sufficient: Workers Free includes 100,000 requests/day and
      10 ms CPU per invocation (128 MB memory); D1 is available on the free account.
      Confirm current quotas in the dashboard before relying on them.
- [ ] Domain `MAIL_DOMAIN` is added as a zone and status is **Active** (nameservers
      point to Cloudflare).
- [ ] Cloudflare API token created with least privilege:
      Account → Workers Scripts → Edit, Account → D1 → Edit,
      Zone → Email Routing Rules → Edit, Zone → DNS → Edit, Zone → Workers Routes → Edit.
- [ ] `CLOUDFLARE_ACCOUNT_ID` and `CLOUDFLARE_ZONE_ID` copied into `deploy/.env`
      (non-secret identifiers; still not committed).

Evidence: dashboard plan screenshot; `GET /user/tokens/verify` result; zone status.

## 2. Email Routing enablement per domain

- [ ] Email Routing enabled for `MAIL_DOMAIN`; dashboard status **Ready**.
- [ ] Cloudflare-managed MX records present (see section 3); no conflicting MX records.
- [ ] SPF TXT record for Email Routing present (`v=spf1 include:_spf.mx.cloudflare.net ~all`)
      or merged with the existing SPF record without duplicate SPF entries.
- [ ] Custom addresses created for the three sources:
      - `gmail@MAIL_DOMAIN`
      - `outlook@MAIL_DOMAIN`
      - `qq@MAIL_DOMAIN`
- [ ] Each address routed to the MailBrief Email Worker (Phase 1) — or temporarily
      to a verified destination mailbox for a pre-Worker smoke test.
- [ ] If multiple receiving zones are used, repeat every item for each zone.

Evidence: Email Routing → Overview screenshot showing status Ready and the three
custom addresses; `dig` output from section 3.

## 3. MX records

- [ ] `dig +short MX MAIL_DOMAIN` returns the three Cloudflare hosts with priorities:
      `21 route1.mx.cloudflare.net.`, `22 route2.mx.cloudflare.net.`,
      `23 route3.mx.cloudflare.net.`
- [ ] Result is consistent when queried via public resolvers (1.1.1.1, 8.8.8.8).
- [ ] No stale or additional MX records remain from the previous mail provider.

Command:

```bash
dig +short MX "$MAIL_DOMAIN"
dig @1.1.1.1 +short MX "$MAIL_DOMAIN"
```

Evidence: exact MX lines and timestamp.

## 4. Destination address verification

- [ ] For every Cloudflare Email Routing rule that forwards to a mailbox outside
      Cloudflare, the destination address is added under Email Routing → Destination
      addresses and shows **Verified**.
- [ ] Verification email was opened from the destination mailbox and the link
      confirmed before any production forwarding is enabled.
- [ ] For Worker-only ingestion (no forward-to-destination rule), document that
      destination verification is not on the ingest path; still verify the
      destination if it is used for test messages or alerts.

Evidence: Destination addresses screenshot with each address marked Verified.

## 5. Forwarding confirmation sender whitelist

The Worker must recognize forwarding-confirmation messages and bypass the
account-takeover safety valve for them (PRD F1.1). Exact `From` values are
provider-controlled; capture the actual header from the first received
confirmation and pin it in the Worker configuration before Phase 1 tests.

| Source | Sender address | Typical subject | Notes |
|---|---|---|---|
| Gmail | `forwarding-noreply@google.com` | `Gmail Forwarding Confirmation - Receive Mail from ...` | Known Gmail sender; whitelist before safety valve. |
| Outlook | `forwarding-noreply@microsoft.com` (expected — confirm exact `From` in the captured message) | Microsoft forwarding verification | Exact local part must be confirmed from the real message; do not whitelist a whole public domain. |
| QQ Mail | QQ Mail system notification address on `qq.com` (confirm exact `From` in the captured message) | QQ Mail auto-forward confirmation | QQ Mail uses a system notification sender; record the exact address from the received header. |

- [ ] First confirmation message captured per provider; `from_addr`, `from_name`
      and `subject` recorded in the verification report.
- [ ] Exact sender addresses added to the Worker whitelist constant
      `FORWARDING_CONFIRMATION_SENDERS` (Phase 1).
- [ ] Whitelist is checked before the safety valve, and only for exact sender
      addresses — never a bare domain wildcard.

Evidence: raw header excerpt (redact any personal data) + whitelist diff.

## 6. D1 database

- [ ] D1 database created (suggested name `mailbrief`):
      `wrangler d1 create mailbrief`.
- [ ] `database_id` from the command output used in the ignored temporary deploy
      config (`binding = "DB"`); tracked `wrangler.toml` stays all-zero. Not in
      `deploy/.env` (it is not a secret).
- [ ] Schema from PRD §4.1 applied to the remote database in Phase 1 via migration.
- [ ] `wrangler d1 execute mailbrief --remote --command "SELECT 1"` succeeds.

Evidence: D1 database id (non-secret) and query result.

## 7. Worker secrets and variables

- [ ] `API_TOKEN` generated with `openssl rand -hex 32` (32 random bytes, 64 hex chars).
- [ ] Secret installed with `wrangler secret put API_TOKEN`.
- [ ] `wrangler secret list` shows `API_TOKEN` (names only; values are never shown).
- [ ] Non-secret Worker vars (if any) live in `wrangler.toml` `[vars]`, not in this file.
- [ ] `deploy/.env` is excluded by `.gitignore`; no secret appears in git history.

Evidence: `wrangler secret list` output (name only) and `.gitignore` line.

## 8. Telegram bot

- [ ] Bot created via @BotFather (`/newbot`); token stored only in `deploy/.env`
      (`TELEGRAM_BOT_TOKEN`).
- [ ] `getMe` returns `"ok": true` (see `scripts/phase0_check.sh`).
- [ ] Bot can receive a direct message from the intended user; `getUpdates`
      yields the numeric `chat.id`, stored as `TELEGRAM_CHAT_ID`.
- [ ] Test message sent to the chat with `parse_mode=HTML` returns `"ok": true`
      and a `message_id`.
- [ ] If api.telegram.org is unreachable from the VPS, a fallback channel
      (Feishu / WeCom / Bark) is selected and recorded as the Phase 3 push channel.

Evidence: `getMe` response summary, chat id, `sendMessage` message_id, screenshot.

## 9. LLM endpoint

- [ ] OpenAI-compatible base URL and API key available; model name recorded.
- [ ] `GET ${OPENAI_BASE_URL}/models` returns HTTP 200 and lists the chosen model.
- [ ] A minimal chat completion succeeds and returns a JSON object when requested
      with `response_format={"type":"json_object"}`.
- [ ] Latency and token pricing recorded; projected monthly cost within the ¥5 target.
- [ ] Provider/model supports the volume of at most one request per email with
      concurrency 5 (Phase 2).

Evidence: status codes, model list excerpt, sample JSON key names, measured latency.

## 10. VPS prerequisites

- [ ] 1 GB RAM (or more), 64-bit Linux, at least 5 GB free disk.
- [ ] Python 3.11+ and `uv` installed (`uv --version`).
- [ ] `cron` (or systemd timer) available; `flock` present (`flock --version`).
- [ ] Timezone and NTP synchronization correct (`timedatectl`).
- [ ] Outbound HTTPS (443) reachability to Cloudflare API, the deployed Worker URL,
      the LLM endpoint, and api.telegram.org. If Telegram is blocked, fallback
      webhook reachability verified instead.
- [ ] `curl`, `dig` or `nslookup`, `openssl` available for diagnostics.
- [ ] Baseline memory recorded: `free -m` (target: cron peak < 80 MB, bot resident < 35 MB).
- [ ] IMAP fallback (only if needed): provider IMAP enabled, provider-issued authorization code generated,
      port 993 TLS reachable, cursor directory writable.

Evidence: `free -m`, `uv --version`, `flock --version`, `timedatectl`, curl exit codes.

## 11. Credential prerequisites

All values live in `deploy/.env` (mode 600) or the VPS secret store — never in git.

| Credential / access | Needed for | Where obtained |
|---|---|---|
| Cloudflare API token | Wrangler deploy, D1, Email Routing, DNS | Dashboard → My Profile → API Tokens |
| Cloudflare account ID | Wrangler commands | Dashboard URL / `wrangler whoami` |
| Cloudflare zone ID | Zone-scoped API calls | Dashboard → domain → Overview |
| Domain registrar / nameserver access | Moving `MAIL_DOMAIN` to Cloudflare | Registrar account |
| Gmail account login | Configure forwarding to `gmail@MAIL_DOMAIN` | Google account |
| Outlook account login | Configure forwarding to `outlook@MAIL_DOMAIN` | Microsoft account |
| QQ Mail account login | Configure forwarding to `qq@MAIL_DOMAIN` | QQ account |
| QQ Mail authorization code | IMAP fallback only | QQ Mail settings → POP3/IMAP service |
| Telegram bot token + chat id | Push channel | @BotFather + `getUpdates` |
| LLM API key / base URL / model | Summarization | LLM provider console |
| Feishu/WeCom/Bark webhook | Optional fallback push | Channel admin console |

- [ ] Every credential above that is required for the selected deployment mode
      is present in `deploy/.env` and validated by `scripts/phase0_check.sh`.
- [ ] The user has explicitly approved which mailbox is used for IMAP fallback,
      if any.

## 12. Go / no-go gate

- [ ] `bash -n scripts/phase0_check.sh` exits 0.
- [ ] `scripts/phase0_check.sh --offline` exits 0.
- [ ] `scripts/phase0_check.sh` exits 0 with no `FAIL` records.
- [ ] Every `PENDING CREDENTIALS` item has an owner and the blocking credential
      recorded (verification happens once that credential is supplied; no date is
      fabricated).
- [ ] Phase 1 may start only when Cloudflare/D1 credentials and the receiving domain
      are available. Mailbox forwarding and Telegram verification may continue in
      parallel and must be complete before Phase 3 acceptance.
