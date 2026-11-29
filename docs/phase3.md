# MailBrief Phase 3 — Telegram push, active trigger, cron, flock

Status: **implementation + local automated verification complete**. Telegram is
exercised against a local Bot API double only; no real bot token, real Worker,
real LLM provider or real 7-day run is claimed. The real 7-day soak is tracked
as **PENDING LONG-RUN** at the end of this document.

Scope: HTML template assembly, 3500-character segmentation, HTTP 400 plain-text
fallback, delivery-gated `/ack`, the real push-and-ack CLI entrypoint, `/mail`
and `/last`, an optional bearer HTTP trigger, `fcntl.flock` serialization, cron
and systemd deployment, and local mock verification.

## 1. Layout

```
vps/src/mailbrief/
  briefing.py       # template sections/stats; escaped HTML; ordered chunks
  telegram.py       # sendMessage HTML; plain-text 400 fallback; getUpdates
  push.py           # locked push-and-ack job shared by CLI and bot
  bot.py            # long-poll /mail, /last; optional POST /trigger
  lock.py           # non-blocking exclusive flock
  cli.py            # `--once` / `run` real entrypoint; `--dry-run`
  pipeline.py       # + DisplayItem.retry_count and briefing-id retry on ack
  worker_api.py     # + GET /api/briefings/latest for /last
deploy/mailbrief.cron              # real `--once` schedule
deploy/mailbrief-bot.service       # systemd long-poll bot
deploy/install-vps.sh              # --install-cron, --install-bot (root)
scripts/soak_test.sh               # accelerated soak (not the 7-day run)
vps/tests/soak_cycles.py           # driver used by soak_test.sh
```

## 2. Push-and-ack flow

1. `python -m mailbrief.cli --once` builds `Settings.from_env()` and calls
   `push.run_once`.
2. `run_once` opens `MAILBRIEF_LOCK_PATH` (`/tmp/mailbrief.lock` for a bare
   manual run; the shipped cron and bot unit force
   `@STATE_DIR@/mailbrief.lock`) with `fcntl.flock(LOCK_EX | LOCK_NB)`. If
   another cron, `/mail` or trigger run owns it, the process prints
   `{"status":"locked"}` and exits 3 **before fetching, pushing or acking**.
3. `Pipeline.run` fetches the pending queue with the Bearer Worker client,
   cleans/classifies/redacts/folds/summarizes, then builds a `BriefingDraft`.
4. The delivery callback calls `BriefingRenderer.render_chunks` and sends every
   chunk with `TelegramClient.send_chunks`. A chunk is successful only after a
   HTTP 200 with `{"ok": true}`. Any exception or non-200 aborts the callback.
5. Only a `DeliveryReceipt(ok=True, push_status="sent")` lets `Pipeline` send
   `/api/emails/ack`. The ack destroys the body of every succeeded row and
   increments failed retry counts atomically in the Worker.
6. Exit codes: `0` ok, `2` configuration/Worker/LLM error, `3` lock held,
   `4` Telegram delivery failed (no ack), `5` pushed but ack failed. A nonzero
   run leaves the queue intact for the next cron run.

The lock is process-scoped; the kernel releases it when the process exits,
including SIGKILL, so no stale-lock cleanup exists or is needed.

## 3. Template (`briefing.py`)

Section order is fixed and empty sections are omitted:

1. `🔴 待办 / 需回复` — category `action_required`
2. `🟡 重要通知` — category `important`
3. `🔵 一般资讯` — category `info`
4. `🔒 隐私保护已跳过` — Worker `pending_privacy` and VPS `skipped_privacy`
   merged; only masked sender/subject are rendered; summary/body never appears
5. `⚠️ 异常未解析提醒` — only failed items whose next ack makes them dead
   letters (`row.retry_count >= 2`, i.e. the third failed attempt)
6. `📊 总数 N · 总结 N · 隐私跳过 N · 噪音过滤 N`

Every dynamic value (subject, display name, address, summary, attachment name)
uses `html.escape(..., quote=True)`, so `_ [ ] * < &` can never become Telegram
markup. Static markers:

- `📎 附件: name1, name2` when `has_attachments=1`
- `✂️ 原邮件过大已截断` when `is_truncated=1`

Privacy entries are masked again in the renderer as defence in depth: amounts
become `[AMOUNT]` and remaining digit runs `[CODE]` in both sender and subject.

## 4. Telegram transport (`telegram.py`)

- `parse_mode="HTML"` for the brief; Telegram's Markdown modes are never used.
- Messages are pre-split at **3500** Python characters and UTF-16 units
  (Telegram counts UTF-16, so emoji cannot overshoot the API limit).
- Segmentation starts a new message at each category boundary when the whole
  brief exceeds 3500. Within a section, a normal email item is atomic; a single
  oversized item is split at line/word/character boundaries without ending
  inside an `&entity;` or a renderer tag.
- Chunks are sent **sequentially** in order. `/ack` happens only after the last
  chunk returns 200.
- If `sendMessage` returns HTTP 400, the exact chunk is stripped of tags
  (renderer tags removed, entities unescaped) and resent **once** without
  `parse_mode`. A second failure raises `TelegramError` and no ack is sent.
- HTTP 5xx, non-JSON responses and transport errors raise; they do not retry the
  chunk (the next cron run retries the whole queue).
- Logs contain only chunk index/count, character count, status and fallback flag.
  Message text and the bot token are never logged; the token lives in the URL
  but is never formatted into a log line.

`send_plain` is used for `/last` and bot replies, with the same 3500 split.

## 5. Bot and HTTP trigger (`bot.py`)

- `python -m mailbrief.bot` long-polls `getUpdates` (no framework, one
  `httpx.AsyncClient`). Only updates from `TELEGRAM_CHAT_ID` are accepted.
- `/mail` calls `push.run_once` with `trigger_type=manual`, so it shares the
  cron lock. Reply: `✅ 简报已推送：总数 …`, `📭 暂无待处理邮件`,
  `⏳ 已有任务正在运行…`, or a failure status (never the brief body).
- `/last` calls `GET /api/briefings/latest` with the Bearer Worker token, strips
  stored HTML tags and sends the plain previous brief in ≤3500 chunks.
- `POST /trigger` (optionally enabled by `MAILBRIEF_TRIGGER_PORT`) requires
  `Authorization: Bearer $MAILBRIEF_TRIGGER_TOKEN` and returns JSON counts/status
  only. It is for phone shortcut apps when Telegram direct access is unreliable.
  Bind defaults to `127.0.0.1`; expose it only behind TLS/reverse proxy.
- Heavy modules (`push`, `worker_api`) are imported lazily inside command
  handlers. Static import baseline measured 25.6 MB RSS (see §8).

## 6. Briefing IDs

`make_briefing_id()` emits `YYYYMMDD_HHMMSS_<4 hex>`. Two `/mail` invocations in
the same second get independent random suffixes. If `/ack` returns 409/500
(the Worker's atomic batch rejects a duplicate `briefings` primary key before
applying any update), `Pipeline` regenerates the id and retries the same ack up
to `MAILBRIEF_ACK_ID_RETRIES` times (default 2). The accepted id replaces
`stats.briefing_id`; no duplicate briefing row or partially applied ack is
observable.

## 7. Deploy

```bash
cp deploy/env.example deploy/.env
chmod 600 deploy/.env
# Fill API_TOKEN, MAILBRIEF_API_BASE_URL, OPENAI_*, TELEGRAM_BOT_TOKEN,
# TELEGRAM_CHAT_ID. Optional: MAILBRIEF_TRIGGER_TOKEN/PORT/HOST.
# The shipped cron/unit force the shared state-dir lock; leave
# MAILBRIEF_LOCK_PATH unset or point it at @STATE_DIR@/mailbrief.lock.

bash deploy/install-vps.sh --dry-run
bash deploy/install-vps.sh                     # uv sync --frozen + state dir
bash deploy/install-vps.sh --install-cron      # real `--once` every 30 min 23:00-15:30 UTC (= 07:00-23:30 Asia/Shanghai; Vixie cron ignores CRON_TZ)
sudo bash deploy/install-vps.sh --install-bot  # systemd bot unit
```

`deploy/mailbrief.cron` sources `deploy/.env` via `scripts/load_env.sh`, then
exports `MAILBRIEF_LOCK_PATH=@STATE_DIR@/mailbrief.lock` before running
`python -m mailbrief.cli --once --trigger cron`. There is **no shell flock**
wrapper because the process lock is inside the entrypoint and must be the same
lock the bot uses. Console output is appended to `@STATE_DIR@/mailbrief.log`
(counts/status only).

`deploy/mailbrief-bot.service` renders `@ROOT@`, `@STATE_DIR@`, `@USER@`.
`ProtectSystem=strict` makes the rest of the filesystem read-only, so both the
unit's `Environment=MAILBRIEF_LOCK_PATH=@STATE_DIR@/mailbrief.lock` and its
`ExecStart` shell `export` point at the writable `ReadWritePaths=@STATE_DIR@`.
The shell export is intentional: systemd `EnvironmentFile=` values override
`Environment=`, so a `/tmp` value still present in `deploy/.env` cannot
reintroduce the read-only-lock failure. `PrivateTmp` stays off; the cron job
and bot share the state-dir lock regardless of `/tmp` mount layout.
`MemoryMax=128M` is above the measured `/mail` peak.

## 8. Local verification

Exact commands and recorded output are in
`~/MailBrief-records/reports/phase3-tests.md`.

```bash
cd ~/MailBrief/vps
uv run pytest -q
uv run python tests/zero_body_scan.py --root . --temp-dir /tmp --since 3600
cd ~/MailBrief
scripts/soak_test.sh 10 10
```

| Requirement | Evidence |
|---|---|
| >4000-char brief with `_ [ ] * < &` | `test_over_4000_char_html_stress...`: escaped, >1 chunk, every chunk ≤3500/UTF-16, all 200, no 400, ack only after callback |
| 400 → plain once | `test_html_400_falls_back...`: statuses `[400, 200]`, second call has no `parse_mode`, tags/entities gone, ack sent |
| 500 / network → no ack | `test_telegram_500...`, `test_telegram_transport_error...`: no ack, body intact |
| Segmentation | `test_category_boundary_chunks`, `test_single_oversized_item_splits_safely` |
| Template order/stats/privacy merge/markers | `test_template_order_stats_privacy_merge_markers` |
| `/mail`, `/last`, same-minute IDs | `test_mail_and_last_handlers`, `test_two_mail_same_minute...` |
| Ack collision retry | `test_same_second_briefing_id_collision_retries` |
| flock | `test_flock_second_process_locked_and_no_push`: second CLI exits 3, zero pending calls, zero Telegram calls |
| 20-mail end-to-end | `test_twenty_mail_fixture_template_telegram_ack_no_leak` |
| HTTP trigger | `test_http_trigger_bearer` (401 without bearer, 200 + ack with) |
| Deploy lock wiring | `test_deploy_lock_path.py`: cron and bot unit export `@STATE_DIR@/mailbrief.lock`; service has `ReadWritePaths=@STATE_DIR@`; rendered unit passes `systemd-analyze verify` |
| Peak RSS | `test_cli_peak_rss_under_80mb`: **50,428 kB** VmHWM |
| Bot baseline | `test_bot_import_baseline_under_35mb`: **25,632 kB** VmHWM |

RSS method: Linux `/proc/<pid>/status` `VmHWM` read inside the measured child
after the run. `resource.getrusage(RUSAGE_SELF).ru_maxrss` was unusable in this
sandbox (it returned the same host-level 458104 kB for every process);
`/usr/bin/time -v` confirmed the 10 MB plain-interpreter baseline. The bot value
is a static import baseline (`python -c 'import mailbrief.bot'`), not a post-
long-poll resident sample.

The 20-mail test drives real `httpx` clients against local HTTP doubles and
asserts: every chunk 200, attachment/truncated/privacy/dead-letter sections,
masked privacy fields, no fixture secret in Telegram text, logs, ack JSON or
recent temp files, all row bodies NULL, fixture-17 dead-lettered at retry 3.

## 9. PENDING real-service / long-run checks

- Real Telegram bot token/chat: sendMessage HTML acceptance, 400 fallback, rate
  limits, long-poll behavior, mobile `/mail` and `/last`.
- Real Worker `/api/briefings/latest` content and `/ack` duplicate conflict
  status in the deployed account (the mock uses 409 for a duplicate PK; the
  current Worker returns 500 from its catch-all, both are retried).
- Real 7-day continuous operation: no missed mail, no duplicate push, no OOM,
  cron/bot lock interaction after reboots and crashes.
  **PENDING LONG-RUN** — not claimed. `scripts/soak_test.sh` is an accelerated
  local substitute only.
