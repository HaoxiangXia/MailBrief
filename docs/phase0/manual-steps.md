# MailBrief Phase 0 — Manual Setup Steps

This document is the exact operator runbook for the checks that cannot be
automated: configuring Gmail / Outlook / QQ Mail auto-forwarding to Cloudflare,
discovering the Telegram chat id, and testing VPS network reachability.

Work records and screenshots belong under `~/MailBrief-records/evidence/phase0/`
(outside the repository). Never store credentials or raw confirmation links in
the repository.

## 0. Preparation

1. Copy `deploy/env.example` to `deploy/.env` and fill in `MAIL_DOMAIN`,
   Cloudflare values, Telegram values and LLM values.
2. `chmod 600 deploy/.env`.
3. Confirm Cloudflare Email Routing is **Ready** for `MAIL_DOMAIN` and the
   addresses `gmail@`, `outlook@`, `qq@` exist (see `deploy-preflight.md` §2).
4. Deploy the Phase 1 Worker before starting mailbox forwarding, so every
   confirmation message is captured in D1. Do not use `message.forward()` for
   these messages; retrieve them through the private pending API instead.

### Loading environment values

Load `deploy/.env` through the repository helper, never with shell `.`:

```bash
. scripts/load_env.sh                    # reads deploy/.env next to scripts/
. scripts/load_env.sh /path/to/env-file  # optional explicit file
```

The helper parses `KEY=value` literally — no shell expansion, command
substitution or word splitting — and exports each key, so values containing
`$`, spaces or `#` behave exactly as in `scripts/phase0_check.sh`. Variables
already set in your shell are not overwritten; `unset` them first if a stale
value is present. `set -a; . deploy/.env; set +a` expands and splits values and
must not be used.

Helper for reading the pending queue (do not paste the token into shell history;
load it through the helper first):

```bash
. scripts/load_env.sh
curl -sS -H "Authorization: Bearer $API_TOKEN" \
  "$MAILBRIEF_API_BASE_URL/api/emails/pending?limit=50" | python3 -m json.tool
```

## 1. Gmail → Cloudflare forwarding

1. Sign in to the source Gmail account in a desktop browser.
2. Open **Settings → See all settings → Forwarding and POP/IMAP**.
3. Under **Forwarding**, click **Add a forwarding address**.
4. Enter `gmail@MAIL_DOMAIN` and click **Next → Proceed → OK**.
5. Gmail sends a confirmation message to `gmail@MAIL_DOMAIN` from
   `forwarding-noreply@google.com` with subject
   `Gmail Forwarding Confirmation - Receive Mail from gmail@MAIL_DOMAIN`.
6. Retrieve that message from the MailBrief pending queue (helper above).
   Record `from_addr`, `from_name`, `subject` and `received_at` in the evidence
   log. Open the confirmation link from `body_text` in a browser and confirm.
   If the message contains a confirmation code instead of a link, enter it in
   the Gmail forwarding settings dialog.
7. Return to Gmail **Settings → Forwarding and POP/IMAP**. Under **Forwarding**,
   select **Forward a copy of incoming mail to gmail@MAIL_DOMAIN**, choose
   **keep Gmail's copy in the Inbox**, and click **Save Changes**.
8. Send a test message from an unrelated account to the Gmail address with
   subject `MB-PHASE0-GMAIL-<timestamp>`.

Expected evidence:

- Screenshot of the Gmail Forwarding settings showing the address and
  **Forwarding confirmed**.
- Pending-queue entry for `forwarding-noreply@google.com` before confirmation.
- A D1 `emails` row with `source_account = 'gmail'` for the test message within 60 s.
- If Gmail refuses to add the address: record the exact error; use Gmail IMAP
  fallback (`IMAP_HOST=imap.gmail.com`, provider-issued authorization code required).

## 2. Outlook → Cloudflare forwarding

1. Sign in to the source Outlook.com / Microsoft 365 mailbox in a browser.
2. Open **Settings → Mail → Forwarding**.
3. Select **Enable forwarding**, enter `outlook@MAIL_DOMAIN`, tick
   **Keep a copy of forwarded messages**, and click **Save**.
4. Complete any identity verification prompt (MFA). Microsoft may send a
   verification message to the destination address; if one arrives, retrieve it
   from the pending queue exactly as in step 1.6, open the link, and record the
   actual sender/subject (expected sender: `forwarding-noreply@microsoft.com`,
   but confirm from the received header).
5. For Microsoft 365 tenants: confirm the outbound spam policy / remote domain
   settings allow automatic forwarding to an external domain. If an admin blocks
   external auto-forwarding, record the policy and use Outlook IMAP fallback
   (`IMAP_HOST=outlook.office365.com`, provider-issued authorization code required).
6. Send a test message to the Outlook address with subject
   `MB-PHASE0-OUTLOOK-<timestamp>`.

Expected evidence:

- Screenshot of the Outlook Forwarding settings with forwarding enabled.
- Exact sender/subject of any verification message captured in the pending queue.
- D1 `emails` row with `source_account = 'outlook'` for the test message within 60 s.

## 3. QQ Mail → Cloudflare forwarding

1. Sign in to the QQ Mail web client (`https://mail.qq.com`).
2. Open **设置 (Settings) → 账户 (Accounts) → 自动转发 (Auto-forward)**.
3. Click **添加转发地址 (Add forwarding address)**, enter `qq@MAIL_DOMAIN`,
   and save. Alternatively create a **收信规则 (receive rule)** whose action is
   **自动转发** to the same address.
4. QQ Mail sends a confirmation message to `qq@MAIL_DOMAIN`. QQ requires the
   destination to confirm before the rule becomes active. Retrieve the message
   from the pending queue, open its confirmation link (or enter the code), and
   record the actual `From` header — QQ Mail uses a `qq.com` system notification
   address; pin the exact value in the Worker whitelist.
5. Complete any SMS/WeChat identity verification that QQ prompts for.
6. Send a test message to the QQ address with subject
   `MB-PHASE0-QQ-<timestamp>`.

Expected evidence:

- Screenshot of the QQ Mail auto-forward settings showing the rule enabled.
- Exact sender/subject of the QQ confirmation message from the pending queue.
- D1 `emails` row with `source_account = 'qq'` for the test message within 60 s.
- If QQ cannot enable auto-forward (risk control / feature unavailable):
  enable **设置 → 账户 → POP3/IMAP/SMTP 服务**, generate an authorization code,
  set `IMAP_ENABLED=1`, `IMAP_ACCOUNT=qq`, `IMAP_HOST=imap.qq.com`,
  `IMAP_USER=<qq address>`, `IMAP_PASSWORD=<authorization code>`, and record the
  decision to use IMAP fallback.

## 4. Telegram chat id discovery and test message

1. In Telegram, message **@BotFather** → `/newbot`, follow prompts, and copy the
   HTTP API token into `deploy/.env` as `TELEGRAM_BOT_TOKEN`.
2. From the Telegram account that should receive briefings, send `/start` to the
   new bot (for a group: add the bot to the group and send any message).
3. Discover the chat id:

   ```bash
   . scripts/load_env.sh
   curl -sS "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/getUpdates" \
     | python3 -c 'import json,sys; d=json.load(sys.stdin); print([u["message"]["chat"] for u in d["result"] if "message" in u])'
   ```

   The `id` field is the numeric chat id (group ids are negative). Put it in
   `deploy/.env` as `TELEGRAM_CHAT_ID`.
4. Send a test message using HTML parse mode:

   ```bash
   curl -sS -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
     --data-urlencode "chat_id=${TELEGRAM_CHAT_ID}" \
     --data-urlencode "parse_mode=HTML" \
     --data-urlencode "text=<b>MailBrief</b> Phase 0 connectivity test &amp; HTML escape check"
   ```

   Expected: `"ok": true` and a numeric `result.message_id`.

5. Record: bot username, `getMe` ok status, chat id, message id, screenshot of
   the received message.

## 5. VPS network reachability test

Run these on the target VPS after `deploy/.env` is present (never paste tokens
into shared logs):

```bash
. scripts/load_env.sh

# 1. DNS
dig +short api.telegram.org
dig +short api.cloudflare.com

# 2. Telegram Bot API
curl -sS -o /dev/null -w 'telegram getMe: HTTP %{http_code} in %{time_total}s\n' \
  "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/getMe"

# 3. Cloudflare API
curl -sS -o /dev/null -w 'cloudflare verify: HTTP %{http_code} in %{time_total}s\n' \
  -H "Authorization: Bearer ${CLOUDFLARE_API_TOKEN}" \
  https://api.cloudflare.com/client/v4/user/tokens/verify

# 4. LLM endpoint
curl -sS -o /dev/null -w 'llm models: HTTP %{http_code} in %{time_total}s\n' \
  -H "Authorization: Bearer ${OPENAI_API_KEY}" \
  "${OPENAI_BASE_URL}/models"

# 5. Worker endpoint (after Phase 1 deploy)
curl -sS -o /dev/null -w 'worker: HTTP %{http_code} in %{time_total}s\n' \
  -H "Authorization: Bearer ${API_TOKEN}" \
  "${MAILBRIEF_API_BASE_URL}/api/briefings/latest"
```

Expected evidence: each HTTP code is reachable (200 for authenticated endpoints;
Telegram returns 200 with `ok:true`), latency recorded in seconds, and `dig`
returns at least one address. If `api.telegram.org` is unreachable, repeat the
reachability test against the chosen fallback webhook (Feishu/WeCom/Bark) and
record the decision.

## 6. Evidence capture checklist

For each of Gmail, Outlook, QQ and Telegram store in
`~/MailBrief-records/evidence/phase0/`:

- A screenshot named `<provider>-forwarding-YYYYMMDD.png` or
  `telegram-<chat>-YYYYMMDD.png`.
- The sanitized pending-queue record (`from_addr`, `subject`, `received_at`;
  no body or token).
- The test-message D1 query result showing `source_account`, `status`,
  `received_at`.
- Command output from section 5 with timestamps.

Finally update `docs/phase0/verification-report.md`: change each affected
`PENDING CREDENTIALS` row to `PASS` or `FAIL` with the observed evidence.
