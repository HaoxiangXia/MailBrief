# MailBrief Phase 2 — VPS processing engine

Status: **implementation + local automated verification complete**. All
commands in this document were run against local mocks only. Real Worker
endpoint, real LLM provider, real IMAP account and real delivery channel are
**PENDING CREDENTIALS** and are not claimed as verified.

Scope: Python/uv queue consumer, RFC 2047 decoding, HTML cleanup, `rules.yaml`
classification/redaction, storm folding, async LLM summarization with strict
validation, IMAP read-only cursor, and the delivery-gated `/ack` closure.
Phase 3 owns Telegram HTML assembly/segmentation, `/mail` `/last`, the
process-level flock module, and the real push entrypoint.

## 1. Layout

```
vps/
  pyproject.toml, uv.lock       # lightweight deps: httpx, lxml, pydantic, PyYAML
  rules.yaml                    # single, hot-reloadable rule center
  src/mailbrief/
    config.py                   # env-only settings; secret fields hidden from repr
    models.py                   # Worker API + strict LLM Pydantic models
    worker_api.py               # Bearer GET pending / POST ack
    headers.py                  # decode_header + folded words + raw B64/QP rescue
    html_text.py                # lxml text extraction, href stripping, dequote
    rules_engine.py             # mtime/size hot reload; L1/L2 matching
    redaction.py                # per-mail numbered L3 map + 3000-char budget
    folding.py                  # non-Re storm grouping; Re/回复 never folded
    llm.py                      # AsyncClient + Semaphore(5), json_object, retries
    imap_cursor.py              # EXAMINE/BODY.PEEK only; UIDVALIDITY reset
    pipeline.py                 # orchestration, stats, delivery-gated ack
    cli.py                      # Phase 2 dry-run (no push, no ack)
  tests/
    fixtures/emails.json        # 20 mixed API rows (one long body is expanded)
    fixtures/*.eml              # folded RFC 2047 + raw QP/Base64 rescue
    support/mock_servers.py     # local Worker API and LLM doubles
    zero_body_scan.py           # standalone disk/log secret scan
deploy/install-vps.sh
deploy/mailbrief.cron
docs/phase2.md
```

No test reaches the internet. The Worker and LLM doubles bind `127.0.0.1` on
ephemeral ports and keep all state in process memory.

## 2. Processing flow

1. `WorkerAPI.fetch_pending(50)` calls
   `GET /api/emails/pending?limit=50` with
   `Authorization: Bearer $API_TOKEN`; the response is validated as
   `PendingResponse` / `EmailRow`.
2. Every subject and `from_name` goes through `decode_header_value()`
   (`email.header.decode_header`). Adjacent encoded words join without an
   injected space; raw Base64/Quoted-Printable rescue headers are decoded as a
   fallback; hostile headers never raise.
3. `body_format=html` is parsed by lxml: head/style/script/svg are removed and
   only text nodes are extracted, so `href` parameters never reach the model.
   Blank runs collapse; quoted history from `-----Original Message-----`,
   `On ... wrote:`, `在 ... 写道：` and `发件人:` blocks is removed.
4. `rules.yaml` is the only rule source. L1 noise is checked first, then L2
   privacy, then L3 redaction:
   - L1 → `skipped_noise`, no LLM, no display item.
   - L2 → `skipped_privacy`, subject amounts become `[AMOUNT]` and remaining
     digits `[CODE]`, body discarded and never sent to the LLM.
   - Worker `pending_privacy` rows skip classification and close as
     `skipped_privacy` on ack.
   - L3 uses one `Redactor` per email for subject then body. The same entity
     keeps its number (`[PHONE_1]`, `[ID_1]`, `[CARD_1]`, `[SECRET_1]`); a
     different entity in the same category increments. URL parameter values
     are replaced while the parameter name remains (`?token=[SECRET_1]`).
5. After redaction, bodies over 3000 chars keep the first 2500 + an explicit
   separator + the last 500 (total includes the separator).
6. Non-Re candidates group by `(from_addr, normalized subject)`. A group >1
   sends only the newest to the LLM; the others reuse its summary and the
   representative is annotated `（同主题共 N 封）`. Subjects with `Re:` /
   `回复:` never enter a fold group and are summarized separately.
7. LLM: `httpx.AsyncClient`, `asyncio.Semaphore(5)`,
   `response_format={"type":"json_object"}`, fields specified in the system
   prompt, untrusted body inside `<UNTRUSTED_EMAIL_BODY>` delimiters, regex
   JSON extraction, strict Pydantic (`extra=forbid`, no stringly booleans).
   429/5xx/transport retries use exponential backoff; malformed/invalid JSON
   is re-asked; exhaustion marks only that mail failed.
8. A `DeliveryReceipt` callback receives a `BriefingDraft` (counts + masked
   display items). `/ack` is sent **only if** the callback returns
   `ok=True, push_status="sent"`. The ack carries the briefing with
   `succeeded` (summarized, skipped_noise, and
   pending_privacy→skipped_privacy) and `failed` entries. The Worker's atomic
   batch destroys bodies and increments failed retry counts.
9. `RunStats` exposes total/summarized/privacy/noise/failed plus folded-group
   counts, representative count, delivery and ack status.

`Pipeline.run(delivery=None)` performs no ack. The Phase 2 CLI used that mode
as a diagnostic; Phase 3's `python -m mailbrief.cli --once` / `run` supplies the
Telegram delivery callback, and `--dry-run` preserves the no-push/no-ack
diagnostic. Briefing IDs are produced in `YYYYMMDD_HHMMSS_<4 hex>` form by
`make_briefing_id`; Phase 3 retries with a regenerated id on an `/ack`
collision (see `docs/phase3.md`).

## 3. `rules.yaml`

- `noise`: sender/domain regexes plus subject/body keyword lists.
- `privacy`: sender/domain regexes plus subject/body keyword lists.
- `redaction.categories`: ordered category → regex list. Named `value` groups
  replace only the captured secret (preserving `Bearer ` / `api_key=`).
- `redaction.url_param_pattern`: URL query parameter names and a named
  `value` group.
- `budget`: `max_chars=3000`, `lead_chars=2500`, `tail_chars=500`, separator.
- `folding`: reply prefixes and the `{count}` annotation template.

`RulesStore` compares `(st_mtime_ns, st_size)` on every run and re-parses
`rules.yaml`, so edits apply to the next cron/manual run without a restart or
Worker redeploy. Invalid YAML/regex fails the run rather than silently
degrading.

## 4. Security and body lifetime

- A body exists only in the queue response, the in-process row/prepared
  objects, and the LLM request. The pipeline clears `row.body_text` as soon as
  the cleaned copy exists.
- No module opens a file for a body. The only persistent VPS file is
  optional `imap_cursor.json` (account label, integer UIDVALIDITY/last UID,
  timestamp; written atomically with mode 0600).
- Logs contain only counts/status/IDs and exception classes. Worker/LLM
  secrets and bodies are never logged. Deliveries must return content built
  from sanitized summaries/non-body metadata, not raw bodies.
- `imap_cursor` issues `select(..., readonly=True)` (EXAMINE) and
  `BODY.PEEK[]` fetches; it never calls `STORE` or sets `\Seen`. The cursor is
  committed by the caller only after delivery/ack, so a crash retains mail.
- Tests assert no fixture secret appears in LLM prompts, ack JSON, captured
  logs, source/config files, or temp files touched during the run.

## 5. Local verification

```bash
cd ~/MailBrief/vps
uv sync
uv run pytest -q
uv run python tests/zero_body_scan.py --root . --temp-dir /tmp --since 3600
```

The exact recorded output (37 passing tests, no skips, zero leak hits) is in
`~/MailBrief-records/reports/phase2-tests.md`. Coverage includes:

| Requirement | Evidence |
|---|---|
| 20 mixed fixtures | `tests/fixtures/emails.json`; full pipeline run |
| 5-mail non-Re alert storm | one LLM call, `（同主题共 5 封）`, 4 folded |
| 3-mail `Re:` thread | three separate summarization calls; no fold |
| Bank bill / ad noise | L2/L1 classifications; zero LLM calls; masked subject |
| >3000 body | exactly first 2500 + separator + last 500 |
| RFC 2047 Chinese + emoji | folded `.eml`, raw QP/Base64 rescue tests |
| HTML tracking links | href token absent; anchor text retained |
| Phone/ID/card/API key/URL | numbered, stable, incrementing, raw values absent |
| pending_privacy | closed as `skipped_privacy` on ack |
| LLM malformed JSON | invalid then valid = 2 calls; always invalid = failure |
| LLM 429 | retry succeeds; exponential sleep `[0.01, 0.02]` |
| Concurrency | server-side max in-flight ≤ 5 |
| Attachments/truncated | metadata/names retained; truncation marker available |
| IMAP | EXAMINE only, UID > cursor, UIDVALIDITY resets, no STORE |
| Delivery gate | no ack on failure/exception; bodies intact |
| Ack destruction | every succeeded body NULL; failed reaches retry 3 → `failed` |
| Zero body on disk/logs | runtime scan and captured logs |

The full end-to-end test drives the real `httpx` clients against local HTTP
doubles, not ASGI shortcuts. The Worker double mirrors Phase 1's `/ack`
status transition and body destruction.

## 6. Deploy / operations

```bash
cp deploy/env.example deploy/.env
chmod 600 deploy/.env
# Fill API_TOKEN, MAILBRIEF_API_BASE_URL, OPENAI_API_KEY/OPENAI_BASE_URL/OPENAI_MODEL
# (+ optional OPENAI_MODEL_FALLBACK).
# v2 pull sources: GMAIL_IMAP_* and QQ_IMAP_*; Outlook client via
# OUTLOOK_CLIENT_ID + `uv run mailbrief auth-outlook`.

bash deploy/install-vps.sh --dry-run
bash deploy/install-vps.sh                  # uv sync --frozen + state dir
bash deploy/install-vps.sh --install-cron   # replaces the BEGIN/END MAILBRIEF block
```

`install-vps.sh` creates a mode-700 state directory
(default `~/.local/state/mailbrief`), runs `uv sync --frozen`, and verifies
`import mailbrief`. It does not read or create secrets. `deploy/mailbrief.cron`
runs every 30 minutes in 07:00–23:00 server-local time and invokes the whole
job through `/bin/bash -c '<command>'`, so cron's default `/bin/sh` (dash on
Debian/Ubuntu) never executes the bash-only `scripts/load_env.sh`; the command
sources that loader. Phase 3's process-level `flock` lives in
`mailbrief.lock`/`cli --once`, so the Phase 2 shell `flock -n` wrapper is
removed; cron, `/mail` and the HTTP trigger share one lock path.

The Phase 2 CLI dry run is now `python -m mailbrief.cli --dry-run`. Plain
`run` / `--once` performs the real Telegram push and `/ack`; see
`docs/phase3.md`.

Manual dry-run smoke (no real credentials required if pointed at mocks):

```bash
cd vps
MAILBRIEF_API_BASE_URL=http://127.0.0.1:8787 \
API_TOKEN=dev-token \
OPENAI_BASE_URL=http://127.0.0.1:8080/v1 \
OPENAI_API_KEY=dev-key OPENAI_MODEL=mock \
uv run python -m mailbrief.cli run --dry-run --trigger manual
```

The CLI prints one JSON stats line and no subject/body.

## 7. PENDING real-service checks

- Real Worker `/api/emails/pending` and `/api/emails/ack` with the deployed
  `API_TOKEN`; verify ack returns `{ok:true,briefing_id}` and D1 bodies become
  NULL.
- Real OpenAI-compatible provider: `json_object` support, 429/5xx behavior,
  latency and cost.
- Real IMAP mailbox: UIDVALIDITY/UID values, EXAMINE-only proof via server
  logs, no `\Seen` mutation observed from another client.
- Real Phase 3 delivery channel and the 24h TTL interaction with retries.
- VPS peak RSS (<80MB target) and Telegram bot resident memory (<35MB) are
  Phase 3 measurements.

Local mocks verify logic only; they cannot certify provider or mailbox
behavior.
