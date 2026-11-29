// MailBrief edge Worker: inbound email, private API, daily TTL cron (PRD §3.1, §5).
import { handleEmail } from "./inbound.js";

const PENDING_LIMIT_DEFAULT = 50;
const PENDING_LIMIT_MAX = 200;
const ACK_SUCCEEDED_MAX = 500;
const ACK_FAILED_MAX = 200;

const ACK_STATUSES = new Set([
  "summarized",
  "skipped_privacy",
  "skipped_noise",
  "pending_privacy",
]);

export function runTtl(env, nowMs = Date.now()) {
  const cutoff = Math.floor(nowMs / 1000) - 86400;
  return env.DB.prepare(
    "UPDATE emails SET body_text = NULL WHERE received_at < ? AND body_text IS NOT NULL",
  )
    .bind(cutoff)
    .run();
}

function json(payload, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "content-type": "application/json; charset=utf-8" },
  });
}

function timingSafeEqual(a, b) {
  let diff = a.length ^ b.length;
  const length = Math.max(a.length, b.length);
  for (let i = 0; i < length; i++) {
    diff |= (a.charCodeAt(i) || 0) ^ (b.charCodeAt(i) || 0);
  }
  return diff === 0;
}

function authorized(request, env) {
  const expected = typeof env.API_TOKEN === "string" ? env.API_TOKEN : "";
  if (!expected) {
    return { status: 500, error: "API_TOKEN is not configured" };
  }
  const header = request.headers.get("Authorization") || "";
  const token = header.startsWith("Bearer ") ? header.slice(7) : "";
  return timingSafeEqual(token, expected)
    ? null
    : { status: 401, error: "unauthorized" };
}

function parseLimit(url) {
  const raw = url.searchParams.get("limit");
  if (raw === null || raw === "") return PENDING_LIMIT_DEFAULT;
  const parsed = Number(raw);
  if (!Number.isFinite(parsed)) return PENDING_LIMIT_DEFAULT;
  return Math.min(PENDING_LIMIT_MAX, Math.max(1, Math.trunc(parsed)));
}

async function listPending(request, env) {
  const limit = parseLimit(new URL(request.url));
  const result = await env.DB.prepare(
    `SELECT id, message_id, source_account, from_addr, from_name, to_addr,
            subject, body_text, body_format, is_truncated, has_attachments,
            attachment_names, received_at, status, retry_count
       FROM emails
      WHERE status IN ('pending', 'pending_privacy') AND retry_count < 3
      ORDER BY received_at ASC
      LIMIT ?`,
  )
    .bind(limit)
    .all();
  const emails = result.results || [];
  return json({ count: emails.length, emails });
}

function validBriefing(briefing) {
  return (
    briefing &&
    typeof briefing === "object" &&
    typeof briefing.id === "string" &&
    briefing.id.length > 0 &&
    briefing.id.length <= 128 &&
    typeof briefing.content_text === "string" &&
    typeof briefing.push_channel === "string" &&
    typeof briefing.push_status === "string" &&
    typeof briefing.trigger_type === "string"
  );
}

function nonNegativeInt(value) {
  return Number.isFinite(value) && value >= 0 ? Math.trunc(value) : 0;
}

async function ack(request, env) {
  let body;
  try {
    body = await request.json();
  } catch {
    return json({ ok: false, error: "invalid JSON body" }, 400);
  }
  const briefing = body?.briefing;
  if (!validBriefing(briefing)) {
    return json({ ok: false, error: "invalid briefing" }, 400);
  }
  const succeeded = body?.succeeded ?? [];
  const failed = body?.failed ?? [];
  if (!Array.isArray(succeeded) || !Array.isArray(failed)) {
    return json({ ok: false, error: "succeeded/failed must be arrays" }, 400);
  }
  if (
    succeeded.length > ACK_SUCCEEDED_MAX ||
    failed.length > ACK_FAILED_MAX
  ) {
    return json({ ok: false, error: "ack batch too large" }, 413);
  }
  for (const item of succeeded) {
    if (!item || typeof item.id !== "string" || !ACK_STATUSES.has(item.status)) {
      return json({ ok: false, error: "invalid succeeded item" }, 400);
    }
  }
  for (const item of failed) {
    if (!item || typeof item.id !== "string") {
      return json({ ok: false, error: "invalid failed item" }, 400);
    }
  }

  const now = Math.floor(Date.now() / 1000);
  const statements = [
    env.DB.prepare(
      `INSERT INTO briefings (
         id, trigger_type, total_count, summarized_count,
         privacy_skipped_count, noise_skipped_count, failed_count,
         content_text, push_channel, push_status, created_at
       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
    ).bind(
      briefing.id,
      briefing.trigger_type,
      nonNegativeInt(briefing.total_count),
      nonNegativeInt(briefing.summarized_count),
      nonNegativeInt(briefing.privacy_skipped_count),
      nonNegativeInt(briefing.noise_skipped_count),
      nonNegativeInt(briefing.failed_count),
      briefing.content_text,
      briefing.push_channel,
      briefing.push_status,
      now,
    ),
  ];

  for (const item of succeeded) {
    // PRD §5.2: a pending_privacy row closed out by the VPS becomes
    // skipped_privacy. Accept either spelling from the caller.
    const status =
      item.status === "pending_privacy" ? "skipped_privacy" : item.status;
    statements.push(
      env.DB.prepare(
        `UPDATE emails
            SET status = ?, category = ?, ai_summary = ?, briefing_id = ?,
                processed_at = ?, body_text = NULL
          WHERE id = ?`,
      ).bind(
        status,
        item.category ?? null,
        item.ai_summary ?? null,
        briefing.id,
        now,
        item.id,
      ),
    );
  }

  for (const item of failed) {
    statements.push(
      env.DB.prepare(
        `UPDATE emails
            SET retry_count = retry_count + 1,
                status = CASE WHEN retry_count + 1 >= 3 THEN 'failed' ELSE status END,
                body_text = CASE WHEN retry_count + 1 >= 3 THEN NULL ELSE body_text END,
                processed_at = CASE WHEN retry_count + 1 >= 3 THEN ? ELSE processed_at END
          WHERE id = ?`,
      ).bind(now, item.id),
    );
  }

  // One D1 batch: briefing insert, all state updates and body destruction are
  // atomic. A forced statement failure rolls the whole batch back (PRD §5.2).
  await env.DB.batch(statements);
  return json({ ok: true, briefing_id: briefing.id });
}

async function latestBriefing(env) {
  const row = await env.DB.prepare(
    "SELECT * FROM briefings ORDER BY created_at DESC, rowid DESC LIMIT 1",
  ).first();
  return json({ briefing: row ?? null });
}

async function route(request, env) {
  const url = new URL(request.url);
  const path = url.pathname;
  const known =
    path === "/api/emails/pending" ||
    path === "/api/emails/ack" ||
    path === "/api/briefings/latest";

  if (!known) return json({ ok: false, error: "not found" }, 404);
  if (request.method === "OPTIONS") return new Response(null, { status: 204 });

  const authError = authorized(request, env);
  if (authError) return json({ ok: false, error: authError.error }, authError.status);

  if (path === "/api/emails/pending") {
    if (request.method !== "GET") return json({ ok: false, error: "method not allowed" }, 405);
    return listPending(request, env);
  }
  if (path === "/api/emails/ack") {
    if (request.method !== "POST") return json({ ok: false, error: "method not allowed" }, 405);
    return ack(request, env);
  }
  if (request.method !== "GET") return json({ ok: false, error: "method not allowed" }, 405);
  return latestBriefing(env);
}

export async function handleFetch(request, env) {
  try {
    return await route(request, env);
  } catch (err) {
    console.error("mailbrief:fetch_failure", String(err));
    return json({ ok: false, error: "internal error" }, 500);
  }
}

export default {
  async fetch(request, env, ctx) {
    return handleFetch(request, env);
  },

  async email(message, env, ctx) {
    try {
      await handleEmail(message, env);
    } catch (err) {
      // Never throw: an uncaught inbound error makes the sending mailbox see a
      // bounce and can get auto-forwarding disabled (PRD §3.1 F1.1.2).
      console.error("mailbrief:email_failure", String(err));
    }
  },

  async scheduled(controller, env, ctx) {
    try {
      await runTtl(env);
    } catch (err) {
      console.error("mailbrief:cron_failure", String(err));
    }
  },
};
