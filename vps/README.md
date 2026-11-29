# MailBrief VPS engine (Phase 3)

Processing engine for the pending queue exposed by the Cloudflare Worker.
Bodies stay in process memory: the queue is fetched over HTTP, cleaned and
redacted locally, summarized through an OpenAI-compatible endpoint, rendered
into an escaped Telegram HTML brief, segmented at 3500 characters, pushed, and
acknowledged only after every chunk returns 200. Nothing in this package writes
an email body to disk or logs it.

```bash
cd vps
uv sync
uv run pytest -q

# real push + ack (cron/manual)
uv run python -m mailbrief.cli --once --trigger manual

# resident /mail, /last and optional HTTP trigger
uv run python -m mailbrief.bot
```

The only files this package may persist are `imap_cursor.json` when the
read-only IMAP fallback is enabled, and the PID-only lock file
(`MAILBRIEF_LOCK_PATH`); both contain labels/integers, never message content.

See `../docs/phase3.md` for the template, segmentation, fallback, bot, flock,
deploy and verification details. See `../docs/phase2.md` for the processing
engine internals.
