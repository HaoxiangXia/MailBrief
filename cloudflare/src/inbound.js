// MailBrief inbound email handling (PRD §3.1).
//
// Order is load-bearing and must not be rearranged:
//   1. read at most 512KB of message.raw,
//   2. parse; on any parse/body failure rescue raw headers and still insert,
//   3. forwarding-verification whitelist (before the safety valve),
//   4. account-takeover safety valve (body never stored),
//   5. one INSERT OR IGNORE row keyed by message_id.

import PostalMime from "postal-mime";

const RAW_LIMIT = 512 * 1024;
const HTML_LIMIT = 64 * 1024;

// Senders of mailbox-provider forwarding confirmation mail. They are
// whitelisted so the confirmation link reaches the user through the normal
// brief; they must skip the safety valve (PRD §3.1 F1.1.3).
// Extend at deploy time with the comma-separated FORWARDING_WHITELIST var.
const DEFAULT_FORWARDING_SENDERS = [
  "forwarding-noreply@google.com",
  "forwarding-noreply@microsoft.com",
  "forward-noreply@microsoft.com",
  "no-reply@microsoft.com",
  "qq@example.com",
  "qq@example.com",
];

// PRD §3.1 F1.3. Deliberately no bare "code": only high-confidence phrases.
const SAFETY_VALVE_PATTERNS = [
  /verification\s+code/i,
  /security\s+code/i,
  /passcode/i,
  /one-time/i,
  /\botp\b/i,
  /reset\s+password/i,
  /magic\s+link/i,
  /login\s+link/i,
  /验证码/,
  /动态码/,
  /校验码/,
  /安全码/,
  /重置密码/,
  /登录链接/,
];

// Money first, then bare 4-8 digit codes, so a code rule never eats an amount.
const AMOUNT_PATTERN =
  /(?:(?:US)?\$|￥|¥)\s*\d+(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:,\d{3})*(?:\.\d{1,2})?\s*(?:元|美元|RMB|CNY|USD)/gi;
const CODE_PATTERN = /(?<!\d)\d{4,8}(?!\d)/g;

const KNOWN_ACCOUNTS = new Set(["gmail", "outlook", "qq"]);

const INSERT_SQL = `INSERT OR IGNORE INTO emails (
  id, message_id, source_account, from_addr, from_name, to_addr, subject,
  body_text, body_format, is_truncated, has_attachments, attachment_names,
  received_at, status
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`;

export function sanitizeSubject(subject) {
  if (subject == null) return null;
  return subject
    .replace(AMOUNT_PATTERN, "[AMOUNT]")
    .replace(CODE_PATTERN, "[CODE]");
}

export function isSafetyValveHit(fromAddr, subject) {
  const haystack = `${fromAddr || ""}\n${subject || ""}`;
  return SAFETY_VALVE_PATTERNS.some((re) => re.test(haystack));
}

export function isForwardingVerification(fromAddr, env) {
  const addr = (fromAddr || "").trim().toLowerCase();
  if (!addr) return false;
  const extra = (env?.FORWARDING_WHITELIST || "")
    .split(",")
    .map((s) => s.trim().toLowerCase())
    .filter(Boolean);
  return DEFAULT_FORWARDING_SENDERS.includes(addr) || extra.includes(addr);
}

function sourceAccountFor(toAddr) {
  const local = (toAddr || "").split("@")[0].toLowerCase();
  return KNOWN_ACCOUNTS.has(local) ? local : "imap_fallback";
}

async function sha256Hex(input) {
  const digest = await crypto.subtle.digest(
    "SHA-256",
    new TextEncoder().encode(input),
  );
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

// Read up to `limit` bytes from a web stream. Reads one chunk past the limit on
// purpose so exact-limit input is not mistaken for truncated input.
async function readCapped(stream, limit) {
  const reader = stream.getReader();
  const chunks = [];
  let total = 0;
  let overflow = false;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      const chunk =
        value instanceof Uint8Array ? value : new Uint8Array(value);
      if (total >= limit) {
        overflow = true;
        break;
      }
      const room = limit - total;
      if (chunk.byteLength <= room) {
        chunks.push(chunk);
        total += chunk.byteLength;
      } else {
        chunks.push(chunk.subarray(0, room));
        total = limit;
        overflow = true;
        break;
      }
    }
  } finally {
    if (overflow) {
      try {
        await reader.cancel();
      } catch {
        // Stream already errored/closed; nothing to release.
      }
    }
  }
  const bytes = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.length;
  }
  return { bytes, overflow };
}

// Split the first 8KB into unfolded raw headers. Values stay raw on purpose:
// RFC 2047 decoding belongs to the VPS (PRD §3.1 F1.1.2).
function rawHeaders(bytes) {
  const head = new TextDecoder().decode(bytes.subarray(0, 8 * 1024));
  const headers = new Map();
  let current = null;
  for (const line of head.split(/\r?\n/)) {
    if (line === "") break;
    if (/^[ \t]/.test(line) && current) {
      headers.set(current, `${headers.get(current)}${line}`.trimStart());
      continue;
    }
    const colon = line.indexOf(":");
    if (colon <= 0) continue;
    current = line.slice(0, colon).trim().toLowerCase();
    headers.set(current, line.slice(colon + 1).trim());
  }
  return headers;
}

function addressOf(value) {
  if (!value) return "";
  const angle = value.match(/<([^<>]+)>/);
  return (angle ? angle[1] : value).trim();
}

async function cleanHtml(html) {
  const transformed = new HTMLRewriter()
    .on("head, style, script, svg", {
      element(el) {
        el.remove();
      },
    })
    .onDocument({
      comments(comment) {
        comment.remove();
      },
    })
    .transform(
      new Response(html, {
        headers: { "content-type": "text/html; charset=utf-8" },
      }),
    );
  const { bytes, overflow } = await readCapped(transformed.body, HTML_LIMIT);
  return {
    text: new TextDecoder().decode(bytes),
    truncated: overflow,
  };
}

function attachmentInfo(attachments) {
  const list = Array.isArray(attachments) ? attachments : [];
  const names = list
    .map((a) => (a && typeof a.filename === "string" ? a.filename : ""))
    .filter(Boolean);
  return {
    hasAttachments: list.length > 0,
    namesJson: list.length > 0 ? JSON.stringify(names) : null,
  };
}

async function insertRow(env, row) {
  await env.DB.prepare(INSERT_SQL)
    .bind(
      row.id,
      row.messageId,
      row.sourceAccount,
      row.fromAddr,
      row.fromName,
      row.toAddr,
      row.subject,
      row.bodyText,
      row.bodyFormat,
      row.isTruncated ? 1 : 0,
      row.hasAttachments ? 1 : 0,
      row.attachmentNames,
      row.receivedAt,
      row.status,
    )
    .run();
}

function baseFields(message, rawSize) {
  const toAddr = message.to || "user@example.com";
  return {
    id: crypto.randomUUID(),
    toAddr,
    sourceAccount: sourceAccountFor(toAddr),
    receivedAt: Math.floor(Date.now() / 1000),
    rawSize,
  };
}

async function syntheticId(fields) {
  return sha256Hex(
    `${fields.fromAddr}${fields.toAddr}${fields.subject ?? ""}${
      fields.date ?? ""
    }${fields.rawSize}`,
  );
}

// PRD §3.1 F1.1.2. Always inserts, body stays NULL, is_truncated=1.
async function rescueInsert(message, env, bytes, rawSize, reason) {
  const headers = rawHeaders(bytes);
  const fallbackFrom = addressOf(headers.get("from")) || "user@example.com";
  const subject = headers.get("subject") ?? null;
  const messageId = headers.get("message-id") || null;
  const date = headers.get("date") || null;

  const whitelisted = isForwardingVerification(fallbackFrom, env);
  const valveHit = !whitelisted && isSafetyValveHit(fallbackFrom, subject);

  const fields = {
    ...baseFields(message, rawSize),
    fromAddr: fallbackFrom,
    subject: valveHit ? sanitizeSubject(subject) : subject,
  };

  const row = {
    ...fields,
    fromName: null,
    messageId:
      messageId ||
      (await syntheticId({ ...fields, subject: subject ?? "", date })),
    bodyText: null,
    bodyFormat: "text",
    isTruncated: true,
    hasAttachments: false,
    attachmentNames: null,
    status: valveHit ? "pending_privacy" : "pending",
  };
  await insertRow(env, row);
  return { row, reason };
}

function parseMime(bytes) {
  return new PostalMime().parse(bytes);
}

async function buildParsedRow(message, env, parsed, raw) {
  const fromAddrRaw = parsed.from?.address || "";
  const subjectRaw = parsed.subject ?? null;
  const messageIdRaw = parsed.messageId || null;
  const headers = rawHeaders(raw.bytes);
  const fromAddr =
    addressOf(fromAddrRaw) || addressOf(headers.get("from")) || "user@example.com";
  const subject = subjectRaw ?? headers.get("subject") ?? null;
  const date = parsed.date || headers.get("date") || "";

  const whitelisted = isForwardingVerification(fromAddr, env);
  const valveHit = !whitelisted && isSafetyValveHit(fromAddr, subject);
  const finalSubject = valveHit ? sanitizeSubject(subject) : subject;

  let bodyText = null;
  let bodyFormat = "text";
  let htmlTruncated = false;
  if (!valveHit) {
    const text = parsed.text;
    if (typeof text === "string" && text.trim().length > 0) {
      bodyText = text;
    } else if (typeof parsed.html === "string" && parsed.html.trim()) {
      const cleaned = await cleanHtml(parsed.html);
      bodyText = cleaned.text;
      bodyFormat = "html";
      htmlTruncated = cleaned.truncated;
    }
  }

  const attachments = attachmentInfo(parsed.attachments);
  const fields = {
    ...baseFields(message, raw.rawSize),
    fromAddr,
    subject: finalSubject,
  };

  return {
    id: fields.id,
    messageId:
      messageIdRaw ||
      (await syntheticId({ ...fields, subject, date })),
    sourceAccount: fields.sourceAccount,
    fromAddr,
    fromName: parsed.from?.name || null,
    toAddr: fields.toAddr,
    subject: finalSubject,
    bodyText,
    bodyFormat,
    isTruncated: raw.truncated || htmlTruncated,
    hasAttachments: attachments.hasAttachments,
    attachmentNames: attachments.namesJson,
    receivedAt: fields.receivedAt,
    status: valveHit ? "pending_privacy" : "pending",
  };
}

async function readRaw(message) {
  const rawSize =
    typeof message.rawSize === "number"
      ? message.rawSize
      : null;
  const stream = message.raw;
  if (!stream || typeof stream.getReader !== "function") {
    throw new Error("message.raw is not a readable stream");
  }
  const { bytes, overflow } = await readCapped(stream, RAW_LIMIT);
  return {
    bytes,
    rawSize: rawSize ?? bytes.byteLength,
    truncated: overflow || (rawSize !== null && rawSize > RAW_LIMIT),
  };
}

// Test seam: parseEmail may be replaced to exercise the rescue path. The
// production default is postal-mime on the already-truncated raw bytes.
export async function handleEmail(message, env, parseEmail = parseMime) {
  const raw = await readRaw(message);

  let parsed;
  try {
    parsed = await parseEmail(raw.bytes);
  } catch (err) {
    return rescueInsert(message, env, raw.bytes, raw.rawSize, String(err));
  }

  try {
    const row = await buildParsedRow(message, env, parsed, raw);
    await insertRow(env, row);
    return { row };
  } catch (err) {
    // A body-cleanup failure must still leave a trace, never a bounce.
    return rescueInsert(message, env, raw.bytes, raw.rawSize, String(err));
  }
}

export { RAW_LIMIT, HTML_LIMIT };
