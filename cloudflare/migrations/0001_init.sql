-- MailBrief D1 schema, exactly PRD §4.1.
-- Applied with: wrangler d1 migrations apply mailbrief --local|--remote

CREATE TABLE emails (
    id TEXT PRIMARY KEY,                        -- UUID
    message_id TEXT UNIQUE NOT NULL,            -- 邮件头 Message-ID（缺失时用 SHA-256(from+to+subject+date+rawSize)）
    source_account TEXT NOT NULL,               -- gmail | outlook | qq | imap_fallback
    from_addr TEXT NOT NULL,
    from_name TEXT,
    to_addr TEXT NOT NULL,
    subject TEXT,                               -- 隐私命中时已做 [CODE]/[AMOUNT] 脱敏
    body_text TEXT,                             -- 正文（/ack 成功、死信或超 24h 后置 NULL）
    body_format TEXT NOT NULL DEFAULT 'text',   -- text | html
    is_truncated INTEGER NOT NULL DEFAULT 0,    -- 0/1：是否触发 512KB 或 64KB 截断
    has_attachments INTEGER NOT NULL DEFAULT 0, -- 0/1
    attachment_names TEXT,                      -- JSON 数组，如 '["schedule.pdf"]'
    received_at INTEGER NOT NULL,               -- 收到时间（Unix 秒）

    -- 状态机核心字段
    status TEXT NOT NULL DEFAULT 'pending',     -- pending | pending_privacy | summarized | skipped_privacy | skipped_noise | failed
    category TEXT,                              -- action_required | important | info | privacy | noise
    ai_summary TEXT,                            -- 单封一句话摘要
    briefing_id TEXT,                           -- 关联 briefings.id
    processed_at INTEGER,                       -- 完成时间（Unix 秒）
    retry_count INTEGER NOT NULL DEFAULT 0      -- 失败重试计数（达到 3 次转 failed）
);

CREATE INDEX idx_emails_status_time ON emails(status, received_at ASC);
CREATE INDEX idx_emails_briefing ON emails(briefing_id);
CREATE INDEX idx_emails_ttl ON emails(received_at) WHERE body_text IS NOT NULL;

CREATE TABLE briefings (
    id TEXT PRIMARY KEY,                        -- 格式：YYYYMMDD_HHMMSS_<4位随机hex>，如 '20261129_083015_a3f9'
    trigger_type TEXT NOT NULL,                 -- cron | manual
    total_count INTEGER NOT NULL,
    summarized_count INTEGER NOT NULL,
    privacy_skipped_count INTEGER NOT NULL,
    noise_skipped_count INTEGER NOT NULL,
    failed_count INTEGER NOT NULL DEFAULT 0,
    content_text TEXT NOT NULL,                 -- 最终推送的完整简报内容
    push_channel TEXT NOT NULL,                 -- telegram | feishu | wecom | bark
    push_status TEXT NOT NULL,                  -- sent | failed
    created_at INTEGER NOT NULL
);
