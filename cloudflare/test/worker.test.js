import { env } from "cloudflare:test";
import { beforeEach, describe, expect, it } from "vitest";
import worker, { handleFetch } from "../src/index.js";
import { handleEmail, HTML_LIMIT } from "../src/inbound.js";

const TOKEN = "test-token";
const encoder = new TextEncoder();
const CRLF = "\r\n";
let seq = 0;

function nextId(prefix = "test") {
  return `<${prefix}-${Date.now()}-${seq++}@example.com>`;
}

function baseHeaders({
  from = "Sender <sender@example.com>",
  to = "gmail@example.com",
  subject = "Subject",
  messageId = nextId(),
  date = "Sat, 29 Nov 2026 03:00:00 +0800",
  contentType,
}) {
  const lines = [`From: ${from}`, `To: ${to}`, `Subject: ${subject}`];
  if (messageId !== null) lines.push(`Message-ID: ${messageId}`);
  lines.push(`Date: ${date}`, "MIME-Version: 1.0");
  if (contentType) lines.push(`Content-Type: ${contentType}`);
  return lines.join(CRLF);
}

function simpleRaw(opts) {
  return `${baseHeaders(opts)}${CRLF}${CRLF}${opts.body ?? ""}`;
}

function multipartRaw({
  from,
  to,
  subject,
  messageId = nextId(),
  boundary = `B-${seq++}`,
  subtype = "mixed",
  parts,
}) {
  let raw = `${baseHeaders({
    from,
    to,
    subject,
    messageId,
    contentType: `multipart/${subtype}; boundary="${boundary}"`,
  })}${CRLF}${CRLF}`;
  for (const part of parts) {
    raw += `--${boundary}${CRLF}${part.headers}${CRLF}${CRLF}${part.body}${CRLF}`;
  }
  raw += `--${boundary}--${CRLF}`;
  return raw;
}

function messageFor(raw, { to = "gmail@example.com", rawSize } = {}) {
  const bytes = typeof raw === "string" ? encoder.encode(raw) : raw;
  return {
    to,
    rawSize: rawSize ?? bytes.byteLength,
    raw: new ReadableStream({
      start(controller) {
        controller.enqueue(bytes);
        controller.close();
      },
    }),
  };
}

async function send(raw, opts) {
  await handleEmail(messageFor(raw, opts), env);
}

function getRow(messageId) {
  return env.DB.prepare("SELECT * FROM emails WHERE message_id = ?")
    .bind(messageId)
    .first();
}

function countRows(messageId) {
  return env.DB.prepare(
    "SELECT COUNT(*) AS n FROM emails WHERE message_id = ?",
  )
    .bind(messageId)
    .first();
}

function api(path, { method = "GET", token = TOKEN, body } = {}) {
  const headers = {};
  if (token !== null) headers.Authorization = `Bearer ${token}`;
  const init = { method, headers };
  if (body !== undefined) {
    headers["content-type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  return handleFetch(new Request(`https://mailbrief.test${path}`, init), env);
}

function briefingPayload(id, extra = {}) {
  return {
    id,
    trigger_type: "manual",
    total_count: 2,
    summarized_count: 1,
    privacy_skipped_count: 1,
    noise_skipped_count: 0,
    failed_count: 0,
    content_text: "brief body",
    push_channel: "telegram",
    push_status: "sent",
    ...extra,
  };
}

async function insertEmail(overrides = {}) {
  const row = {
    id: `uuid-${seq++}`,
    message_id: nextId("inserted"),
    source_account: "gmail",
    from_addr: "sender@example.com",
    from_name: "Sender",
    to_addr: "gmail@example.com",
    subject: "Subject",
    body_text: "body",
    body_format: "text",
    is_truncated: 0,
    has_attachments: 0,
    attachment_names: null,
    received_at: 1000,
    status: "pending",
    category: null,
    ai_summary: null,
    briefing_id: null,
    processed_at: null,
    retry_count: 0,
    ...overrides,
  };
  await env.DB.prepare(
    `INSERT INTO emails (
       id, message_id, source_account, from_addr, from_name, to_addr, subject,
       body_text, body_format, is_truncated, has_attachments, attachment_names,
       received_at, status, category, ai_summary, briefing_id, processed_at,
       retry_count
     ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
  )
    .bind(
      row.id,
      row.message_id,
      row.source_account,
      row.from_addr,
      row.from_name,
      row.to_addr,
      row.subject,
      row.body_text,
      row.body_format,
      row.is_truncated,
      row.has_attachments,
      row.attachment_names,
      row.received_at,
      row.status,
      row.category,
      row.ai_summary,
      row.briefing_id,
      row.processed_at,
      row.retry_count,
    )
    .run();
  return row;
}

beforeEach(async () => {
  await env.DB.batch([
    env.DB.prepare("DELETE FROM emails"),
    env.DB.prepare("DELETE FROM briefings"),
  ]);
});

describe("inbound email", () => {
  it("lets forwarding-verification whitelist win over the safety valve", async () => {
    const messageId = nextId("whitelist");
    const raw = simpleRaw({
      from: "Gmail Forwarding <forwarding-noreply@google.com>",
      subject: "Gmail Forwarding Confirmation - verification code 1234",
      messageId,
      body: "Click https://mail.google.com/mail/u/0/#settings/fwdandpop to confirm.",
    });
    await send(raw);
    const row = await getRow(messageId);

    expect(row.status).toBe("pending");
    expect(row.body_text).toContain("confirm");
    expect(row.subject).toContain("verification code 1234");
    expect(row.is_truncated).toBe(0);
  });

  it("cleans complex Outlook HTML and drops VML comments", async () => {
    const messageId = nextId("outlook");
    const html = `<!DOCTYPE html>
<html><head><style>.x{color:red}</style><script>alert(1)</script></head>
<body>
<!--[if gte mso 9]><xml><o:OfficeDocumentSettings><o:AllowPNG/></o:OfficeDocumentSettings></xml><![endif]-->
<svg><circle r="5"/></svg>
<div style="font-family:Arial">Hello <b>World</b></div>
<p>End of message</p>
</body></html>`;
    await send(simpleRaw({ messageId, subject: "Outlook HTML", body: html, contentType: "text/html; charset=utf-8" }));
    const row = await getRow(messageId);

    expect(row.body_format).toBe("html");
    expect(row.body_text).toContain("Hello");
    expect(row.body_text).toContain("World");
    expect(row.body_text).not.toContain("<head");
    expect(row.body_text).not.toContain("<style");
    expect(row.body_text).not.toContain("<script");
    expect(row.body_text).not.toContain("<svg");
    expect(row.body_text).not.toContain("<!--");
    expect(row.body_text).not.toContain("[if");
  });

  it("prefers text/plain over HTML in multipart/alternative", async () => {
    const messageId = nextId("alternative");
    const raw = multipartRaw({
      messageId,
      subject: "Alternative",
      subtype: "alternative",
      parts: [
        {
          headers: "Content-Type: text/plain; charset=utf-8",
          body: "plain version",
        },
        {
          headers: "Content-Type: text/html; charset=utf-8",
          body: "<p>html version</p>",
        },
      ],
    });
    await send(raw);
    const row = await getRow(messageId);
    expect(row.body_format).toBe("text");
    expect(row.body_text).toBe("plain version");
  });

  it("truncates raw input over 512KB and marks is_truncated", async () => {
    const messageId = nextId("big");
    const body = "A".repeat(700 * 1024);
    const raw = multipartRaw({
      messageId,
      subject: "Big attachment",
      parts: [
        { headers: "Content-Type: text/plain", body: "hello" },
        {
          headers:
            'Content-Type: application/octet-stream; name="big.bin"\r\nContent-Disposition: attachment; filename="big.bin"\r\nContent-Transfer-Encoding: base64',
          body,
        },
      ],
    });
    expect(raw.length).toBeGreaterThan(512 * 1024);
    await send(raw);
    const row = await getRow(messageId);

    expect(row).toBeTruthy();
    expect(row.is_truncated).toBe(1);
    expect(row.status).toBe("pending");
  });

  it("caps cleaned HTML at 64KB", async () => {
    const messageId = nextId("htmlcap");
    const html = `<html><body><p>${"z".repeat(200 * 1024)}</p></body></html>`;
    const raw = simpleRaw({
      messageId,
      subject: "Huge HTML",
      body: html,
      contentType: "text/html; charset=utf-8",
    });
    expect(raw.length).toBeLessThan(512 * 1024);
    await send(raw);
    const row = await getRow(messageId);

    expect(row.body_format).toBe("html");
    expect(row.body_text.length).toBeLessThanOrEqual(HTML_LIMIT);
    expect(row.is_truncated).toBe(1);
  });

  it("stores attachment names only", async () => {
    const messageId = nextId("attachment");
    const raw = multipartRaw({
      messageId,
      subject: "With attachment",
      parts: [
        { headers: "Content-Type: text/plain", body: "see attached" },
        {
          headers:
            'Content-Type: application/pdf; name="schedule.pdf"\r\nContent-Disposition: attachment; filename="schedule.pdf"\r\nContent-Transfer-Encoding: base64',
          body: "JVBERi0xLjQK",
        },
      ],
    });
    await send(raw);
    const row = await getRow(messageId);

    expect(row.has_attachments).toBe(1);
    expect(JSON.parse(row.attachment_names)).toEqual(["schedule.pdf"]);
    expect(row.body_text).toContain("see attached");
  });

  it("applies the safety valve: no body, [CODE]/[AMOUNT], pending_privacy", async () => {
    const messageId = nextId("code");
    const raw = simpleRaw({
      from: "Alerts <alerts@example.com>",
      subject: "Your verification code is 483920, payment $199.00 due",
      messageId,
      body: "Code 483920, pay $199.00 now.",
    });
    await send(raw);
    const row = await getRow(messageId);

    expect(row.status).toBe("pending_privacy");
    expect(row.body_text).toBeNull();
    expect(row.subject).toContain("[CODE]");
    expect(row.subject).toContain("[AMOUNT]");
    expect(row.subject).not.toContain("483920");
    expect(row.subject).not.toContain("199.00");
  });

  it("matches Chinese high-confidence phrases and amounts in yuan", async () => {
    const messageId = nextId("zh");
    const raw = simpleRaw({
      from: "银行 <bank@example.com>",
      subject: "【验证码】您的校验码是 1234，消费5000元",
      messageId,
      body: "您的校验码是 1234。",
    });
    await send(raw);
    const row = await getRow(messageId);

    expect(row.status).toBe("pending_privacy");
    expect(row.body_text).toBeNull();
    expect(row.subject).toContain("[CODE]");
    expect(row.subject).toContain("[AMOUNT]");
  });

  it("does not match a bare 'code' or scan the body", async () => {
    const messageId = nextId("nofalse");
    const raw = simpleRaw({
      from: "Deals <deals@example.com>",
      subject: "Promo code ABC123 this week",
      messageId,
      body: "The verification code is 998877, but only the subject is checked.",
    });
    await send(raw);
    const row = await getRow(messageId);

    expect(row.status).toBe("pending");
    expect(row.body_text).toContain("verification code");
    expect(row.subject).toBe("Promo code ABC123 this week");
  });

  it("derives source_account from the recipient prefix", async () => {
    const messageId = nextId("source");
    await send(
      simpleRaw({ messageId, subject: "Account mapping", body: "hi" }),
      { to: "outlook@example.com" },
    );
    const row = await getRow(messageId);
    expect(row.source_account).toBe("outlook");
  });
});

describe("malformed email rescue", () => {
  it("rescues raw headers when MIME parsing throws", async () => {
    const messageId = nextId("rescue");
    const raw = simpleRaw({
      from: "Broken <broken@example.com>",
      subject: "Rescued subject",
      messageId,
      body: "body is unparseable",
    });
    const result = await handleEmail(messageFor(raw), env, async () => {
      throw new Error("EPARSE");
    });
    const row = await getRow(messageId);

    expect(result.reason).toContain("EPARSE");
    expect(row.from_addr).toBe("broken@example.com");
    expect(row.from_name).toBeNull();
    expect(row.subject).toBe("Rescued subject");
    expect(row.body_text).toBeNull();
    expect(row.is_truncated).toBe(1);
    expect(row.status).toBe("pending");
  });

  it("rescues a genuinely malformed deeply-nested MIME message", async () => {
    const messageId = nextId("deep");
    let raw = `${baseHeaders({
      subject: "Deeply nested",
      messageId,
      contentType: 'multipart/mixed; boundary="b0"',
    })}${CRLF}${CRLF}`;
    for (let i = 0; i < 300; i++) {
      raw += `--b${i}${CRLF}Content-Type: multipart/mixed; boundary="b${i + 1}"${CRLF}${CRLF}`;
    }
    raw += "content";
    for (let i = 300; i > 0; i--) raw += `${CRLF}--b${i}--`;

    await expect(worker.email(messageFor(raw), env)).resolves.toBeUndefined();
    const row = await getRow(messageId);
    expect(row).toBeTruthy();
    expect(row.is_truncated).toBe(1);
    expect(row.body_text).toBeNull();
  });

  it("never lets the email() handler throw", async () => {
    const message = {
      to: "gmail@example.com",
      rawSize: 10,
      raw: new ReadableStream({
        start(controller) {
          controller.error(new Error("stream broke"));
        },
      }),
    };
    await expect(worker.email(message, env, {})).resolves.toBeUndefined();
  });
});

describe("pending API", () => {
  it("requires the bearer token", async () => {
    expect((await api("/api/emails/pending", { token: null })).status).toBe(401);
    expect((await api("/api/emails/pending", { token: "wrong" })).status).toBe(401);
    expect((await api("/api/emails/pending")).status).toBe(200);
  });

  it("returns pending rows in received_at order, clamps limit, filters states", async () => {
    await insertEmail({ id: "p1", received_at: 1 });
    await insertEmail({ id: "p2", received_at: 2 });
    await insertEmail({ id: "p3", received_at: 3 });
    await insertEmail({ id: "p4", received_at: 4 });
    await insertEmail({ id: "p5", received_at: 5 });
    await insertEmail({ id: "privacy", received_at: 6, status: "pending_privacy", body_text: null });
    await insertEmail({ id: "done", received_at: 2, status: "summarized" });
    await insertEmail({ id: "dead", received_at: 3, status: "pending", retry_count: 3 });

    const two = await api("/api/emails/pending?limit=2");
    const twoBody = await two.json();
    expect(twoBody.count).toBe(2);
    expect(twoBody.emails.map((e) => e.id)).toEqual(["p1", "p2"]);

    const clamp = await (await api("/api/emails/pending?limit=9999")).json();
    expect(clamp.count).toBe(6);
    expect(clamp.emails.map((e) => e.id)).toEqual([
      "p1",
      "p2",
      "p3",
      "p4",
      "p5",
      "privacy",
    ]);
    expect(clamp.emails.some((e) => e.id === "done")).toBe(false);
    expect(clamp.emails.some((e) => e.id === "dead")).toBe(false);

    const zero = await (await api("/api/emails/pending?limit=0")).json();
    expect(zero.count).toBe(1);
    const bad = await (await api("/api/emails/pending?limit=abc")).json();
    expect(bad.count).toBe(6);
  });

  it("404s unknown paths and 405s wrong methods", async () => {
    expect((await api("/api/nope")).status).toBe(404);
    expect((await api("/api/emails/ack", { method: "GET" })).status).toBe(405);
  });
});

describe("ack API", () => {
  it("writes the briefing, closes rows and destroys bodies in one batch", async () => {
    const normal = await insertEmail({ id: "ok-1", body_text: "secret body" });
    const privacy = await insertEmail({
      id: "ok-2",
      status: "pending_privacy",
      body_text: null,
      subject: "Your code [CODE]",
    });
    const res = await api("/api/emails/ack", {
      method: "POST",
      body: {
        briefing: briefingPayload("20261129_030000_abcd"),
        succeeded: [
          {
            id: normal.id,
            status: "summarized",
            category: "action_required",
            ai_summary: "Do the thing.",
          },
          { id: privacy.id, status: "skipped_privacy", category: "privacy" },
        ],
        failed: [],
      },
    });
    expect(res.status).toBe(200);
    const body = await res.json();
    expect(body).toEqual({ ok: true, briefing_id: "20261129_030000_abcd" });

    const row1 = await env.DB.prepare("SELECT * FROM emails WHERE id = ?").bind("ok-1").first();
    expect(row1.status).toBe("summarized");
    expect(row1.category).toBe("action_required");
    expect(row1.ai_summary).toBe("Do the thing.");
    expect(row1.body_text).toBeNull();
    expect(row1.briefing_id).toBe("20261129_030000_abcd");
    expect(row1.processed_at).toBeGreaterThan(0);

    const row2 = await env.DB.prepare("SELECT * FROM emails WHERE id = ?").bind("ok-2").first();
    expect(row2.status).toBe("skipped_privacy");
    expect(row2.body_text).toBeNull();
    expect(row2.briefing_id).toBe("20261129_030000_abcd");

    const briefing = await env.DB.prepare("SELECT * FROM briefings WHERE id = ?")
      .bind("20261129_030000_abcd")
      .first();
    expect(briefing.push_channel).toBe("telegram");
    expect(briefing.summarized_count).toBe(1);
  });

  it("maps a pending_privacy ack to skipped_privacy", async () => {
    await insertEmail({
      id: "privacy-map",
      status: "pending_privacy",
      body_text: null,
    });
    const res = await api("/api/emails/ack", {
      method: "POST",
      body: {
        briefing: briefingPayload("privacy-map-brief"),
        succeeded: [{ id: "privacy-map", status: "pending_privacy" }],
        failed: [],
      },
    });
    expect(res.status).toBe(200);
    const row = await env.DB.prepare("SELECT * FROM emails WHERE id = ?")
      .bind("privacy-map")
      .first();
    expect(row.status).toBe("skipped_privacy");
    expect(row.body_text).toBeNull();
    expect(row.briefing_id).toBe("privacy-map-brief");
  });

  it("rolls the whole batch back when the briefing insert fails", async () => {
    const email = await insertEmail({ id: "rollback", body_text: "still here" });
    await env.DB.prepare(
      `INSERT INTO briefings (
         id, trigger_type, total_count, summarized_count, privacy_skipped_count,
         noise_skipped_count, failed_count, content_text, push_channel,
         push_status, created_at
       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
    )
      .bind("dup-briefing", "manual", 1, 1, 0, 0, 0, "x", "telegram", "sent", 1)
      .run();

    const res = await api("/api/emails/ack", {
      method: "POST",
      body: {
        briefing: briefingPayload("dup-briefing"),
        succeeded: [
          { id: email.id, status: "summarized", category: "info", ai_summary: "x" },
        ],
        failed: [{ id: email.id, reason: "boom" }],
      },
    });
    expect(res.status).toBe(500);

    const row = await env.DB.prepare("SELECT * FROM emails WHERE id = ?").bind("rollback").first();
    expect(row.status).toBe("pending");
    expect(row.body_text).toBe("still here");
    expect(row.briefing_id).toBeNull();
    expect(row.retry_count).toBe(0);
  });

  it("increments failed retries and dead-letters at the third failure", async () => {
    const email = await insertEmail({ id: "retry", body_text: "keep me" });
    for (let i = 1; i <= 3; i++) {
      const res = await api("/api/emails/ack", {
        method: "POST",
        body: {
          briefing: briefingPayload(`retry-brief-${i}`, { total_count: 1 }),
          succeeded: [],
          failed: [{ id: email.id, reason: "llm_json_parse_error" }],
        },
      });
      expect(res.status).toBe(200);
      const row = await env.DB.prepare("SELECT * FROM emails WHERE id = ?").bind("retry").first();
      expect(row.retry_count).toBe(i);
      if (i < 3) {
        expect(row.status).toBe("pending");
        expect(row.body_text).toBe("keep me");
      } else {
        expect(row.status).toBe("failed");
        expect(row.body_text).toBeNull();
        expect(row.processed_at).toBeGreaterThan(0);
      }
    }
  });

  it("rejects malformed ack payloads before touching the database", async () => {
    const badJson = await api("/api/emails/ack", {
      method: "POST",
      body: { briefing: { id: "" } },
    });
    expect(badJson.status).toBe(400);
    const badStatus = await api("/api/emails/ack", {
      method: "POST",
      body: {
        briefing: briefingPayload("bad-status"),
        succeeded: [{ id: "x", status: "pending" }],
      },
    });
    expect(badStatus.status).toBe(400);
  });
});

describe("latest briefing API", () => {
  it("returns the newest briefing", async () => {
    await env.DB.prepare(
      `INSERT INTO briefings (
         id, trigger_type, total_count, summarized_count, privacy_skipped_count,
         noise_skipped_count, failed_count, content_text, push_channel,
         push_status, created_at
       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
    )
      .bind("old", "cron", 1, 1, 0, 0, 0, "old body", "telegram", "sent", 100)
      .run();
    await env.DB.prepare(
      `INSERT INTO briefings (
         id, trigger_type, total_count, summarized_count, privacy_skipped_count,
         noise_skipped_count, failed_count, content_text, push_channel,
         push_status, created_at
       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
    )
      .bind("new", "manual", 1, 1, 0, 0, 0, "new body", "telegram", "sent", 200)
      .run();

    const res = await api("/api/briefings/latest");
    expect(res.status).toBe(200);
    const body = await res.json();
    expect(body.briefing.id).toBe("new");
    expect(body.briefing.content_text).toBe("new body");
  });

  it("breaks created_at ties by insertion order", async () => {
    for (const [id, body] of [
      ["tie-first", "first body"],
      ["tie-second", "second body"],
    ]) {
      await env.DB.prepare(
        `INSERT INTO briefings (
           id, trigger_type, total_count, summarized_count,
           privacy_skipped_count, noise_skipped_count, failed_count,
           content_text, push_channel, push_status, created_at
         ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
      )
        .bind(id, "manual", 1, 1, 0, 0, 0, body, "telegram", "sent", 300)
        .run();
    }

    const res = await api("/api/briefings/latest");
    const body = await res.json();
    expect(body.briefing.id).toBe("tie-second");
    expect(body.briefing.content_text).toBe("second body");
  });
});

describe("daily TTL cron", () => {
  it("clears only bodies older than 24 hours", async () => {
    const now = Math.floor(Date.now() / 1000);
    await insertEmail({ id: "old", received_at: now - 90000, body_text: "old body" });
    await insertEmail({ id: "inside", received_at: now - 86399, body_text: "recent body" });
    await insertEmail({ id: "new", received_at: now - 60, body_text: "fresh body" });
    await insertEmail({ id: "already-null", received_at: now - 90000, body_text: null });

    await worker.scheduled({ cron: "15 3 * * *" }, env, {});

    const old = await env.DB.prepare("SELECT body_text FROM emails WHERE id = 'old'").first();
    const inside = await env.DB.prepare("SELECT body_text FROM emails WHERE id = 'inside'").first();
    const fresh = await env.DB.prepare("SELECT body_text FROM emails WHERE id = 'new'").first();
    expect(old.body_text).toBeNull();
    expect(inside.body_text).toBe("recent body");
    expect(fresh.body_text).toBe("fresh body");
  });
});

describe("deduplication", () => {
  it("INSERT OR IGNORE dedupes an identical Message-ID", async () => {
    const messageId = nextId("dup");
    const raw = simpleRaw({ messageId, subject: "Duplicate", body: "one" });
    await send(raw);
    await send(raw);
    const { n } = await countRows(messageId);
    expect(n).toBe(1);
  });

  it("uses a stable SHA-256 synthetic ID when Message-ID is missing", async () => {
    const raw = simpleRaw({
      messageId: null,
      from: "Sender <same@example.com>",
      to: "gmail@example.com",
      subject: "No message id",
      body: "same bytes",
    });
    await send(raw);
    await send(raw);
    const rows = await env.DB.prepare("SELECT * FROM emails").all();
    expect(rows.results.length).toBe(1);
    expect(rows.results[0].message_id).toMatch(/^[0-9a-f]{64}$/);
  });
});

describe("CPU/memory budget sanity", () => {
  it("processes a 5MB raw message by reading only the first 512KB", async () => {
    const messageId = nextId("huge5mb");
    const body = "A".repeat(5 * 1024 * 1024);
    const raw = multipartRaw({
      messageId,
      subject: "5MB message",
      parts: [
        { headers: "Content-Type: text/plain", body: "hello" },
        {
          headers:
            'Content-Type: application/octet-stream; name="huge.bin"\r\nContent-Disposition: attachment; filename="huge.bin"\r\nContent-Transfer-Encoding: base64',
          body,
        },
      ],
    });
    expect(raw.length).toBeGreaterThan(5 * 1024 * 1024);

    const started = performance.now();
    await send(raw);
    const elapsed = performance.now() - started;
    const row = await getRow(messageId);

    expect(row).toBeTruthy();
    expect(row.is_truncated).toBe(1);
    expect(elapsed).toBeLessThan(5000);
    // Workerd here is not the deployed runtime; wall-clock only, never CPU-ms.
  });
});
