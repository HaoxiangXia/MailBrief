# 多邮箱 AI 智能简报系统 — 产品需求文档（PRD v1.1）
| 文档属性 | 内容 |
|---|---|
| **项目名称** | MailBrief（多邮箱 AI 智能简报系统） |
| **文档版本** | v1.1（最终定稿，已合入全部架构与边界修正） |
| **更新日期** | 2026-11-29 |
| **目标环境** | Cloudflare Email Routing / Workers / D1 + 1GB RAM Linux VPS（Python / uv） |
| **核心约束** | 极低常驻内存、高隐私水位、零原箱状态污染、免费版 Worker 10ms CPU 预算内运行 |
## 1. 背景与目标
### 1.1 业务背景
个人日常邮件分散在 Gmail、Outlook、QQ 邮箱等多个平台，高频夹杂验证码、营销推广与低价值通知，逐个客户端翻阅耗时且容易漏掉重要事项。需要一套极简、低开销的自动化系统，定时或在用户主动触发时汇总各邮箱增量邮件，生成结构化简报并推送至常用通讯工具。
### 1.2 核心目标
 1. **统一聚合与状态可追溯**：支持多邮箱增量拉取与严格去重，用户可明确知晓每封邮件的处理状态（已总结 / 隐私跳过 / 噪音丢弃 / 异常死信），且绝不修改源邮箱的“已读/未读”状态。
 2. **隐私边界最小化**：账号接管级高危邮件正文绝不落盘云端数据库；其余邮件在进入云端 LLM 前完成本地脱敏，消费后通过原子批处理立即销毁云端正文。
 3. **极低资源占用**：在 1GB 内存 VPS 上稳定运行，定时模式常驻内存为 0MB（运行峰值控制在 80MB 以内），交互推送模式常驻内存不超过 35MB。
 4. **高鲁棒性**：兼容复杂纯 HTML/VML 邮件与大附件邮件，防 Cloudflare Worker 10ms CPU 超限、防退信（Bounce）断流、防提示词注入、防告警风暴与推送解析/超长死循环。
### 1.3 非目标（Out of Scope）
 * 不构建传统 Webmail 收件箱或支持邮件回复/发送功能。
 * 不对 PDF/图片附件进行 OCR 或深度内容解析（仅提取并提示附件文件名）。
 * 不在 VPS 或外部 GPU 集群部署本地深度学习 NER / VLM 模型。
 * 不接入需常驻高内存或存在风控掉线风险的第三方 QQ 协议端（如 OneBot/NapCat）。
## 2. 系统总体架构
系统拆分为**源邮箱接入层**、边缘缓存层（Cloudflare）**与**处理推送层（1G VPS）三段，通过带 Bearer Token 鉴权的私有 HTTP API 解耦：
 1. **源邮箱接入层**：各主力邮箱配置自动转发至托管在 Cloudflare 的自定义域名不同前缀（gmail@domain、outlook@domain、qq@domain），天然识别来源。若个别邮箱因风控或限额无法自动转发，仅对该邮箱在 VPS 端启用只读 IMAP 授权码拉取兜底（配合本地游标文件），汇入同一本地处理管道。
 2. **边缘缓存层（Cloudflare Email Worker + D1）**：负责接收入站邮件、转发验证白名单直通、大附件流截断、基于 HTMLRewriter 的无用节点与 VML 注释清理、账号接管级 10 行安全阀、暂存待处理队列，并对外提供 3 个私有 REST 接口及每日 24 小时硬 TTL 清理任务。
 3. **处理与推送层（1G VPS）**：通过 cron 定时或主动触发入口启动，利用 flock 防并发撞车；拉取增量队列后在本地完成 RFC 2047 邮件头解码、HTML 清洗、单一规则中心（rules.yaml）过滤脱敏、非 Re: 系统通知风暴折叠、单封并发 LLM 结构化摘要、本地模板拼装与自动分段推送，全部成功后通过 /ack 闭环。
## 3. 功能需求详细说明
### 3.1 模块一：Cloudflare Email Worker（边缘接入与安全阀）
#### F1.1 入站处理顺序、防爆雷与防退信
入站邮件严格按以下顺序执行，严禁颠倒：
 1. **大附件流截断**：先检查 message.rawSize。当大于 **512KB** 时，仅从 message.raw 流中读取前 512KB 喂给 postal-mime，并标记 is_truncated = 1，避免大附件 Base64 解码击穿 Worker 10ms CPU 或 128MB 内存上限。
 2. **顶层防退信兜底**：整个 email() 处理器包裹顶层 try/catch。若流截断或异常编码导致 MIME 解析抛错，降级为从原始流前 8KB 通过正则抢救原始 From、Subject、Message-ID 原样入库（RFC 2047 编码解码留给 VPS 端处理，不消耗 Worker CPU），并标 is_truncated = 1。**严禁向外抛出未捕获异常**，防止触发退信导致源邮箱关停自动转发。
 3. **转发验证发件人白名单（必须置于安全阀之前）**：识别各邮箱转发确认发件人（如 forwarding-noreply@google.com 等）。命中白名单时**跳过安全阀**，直接作为普通 pending 邮件正常落库（无需调用受限于 Destination Address 的 message.forward()），用户在首份简报或 D1 查询中直接点击确认链接即可。
#### F1.2 正文提取与 HTMLRewriter 轻量化
 * **纯文本优先**：存在有效 text/plain 时直接保存，标记 body_format = 'text'。
 * **纯 HTML 统一清洗（单一方案）**：无纯文本时，统一使用 Cloudflare 原生 Rust 引擎 HTMLRewriter 对 email.html 进行流式清理：
   * 剔除 head、style、script、svg 节点；
   * 通过 .onDocument({ comments(c) { c.remove(); } }) 同步剔除 Outlook 常见的 VML 条件注释；
   * 清理完毕后截取前 **64KB** 入库，标记 body_format = 'html'。
 * **附件元数据保留**：丢弃所有附件二进制内容，仅提取文件名数组写入 attachment_names（JSON 字符串），同步置 has_attachments = 1。
#### F1.3 账号接管级 10 行安全阀（白名单之后、入库之前执行）
 * **精准匹配规则**：仅校验 from_addr 与 subject，**严禁使用裸词 code**，严格使用组合词与高置信中文词：
   * 英文：verification code、security code、passcode、one-time、\botp\b、reset password、magic link、login link
   * 中文：验证码、动态码、校验码、安全码、重置密码、登录链接
 * **命中处理**：
   * **正文绝不入库**（body_text = NULL）。
   * 对 subject 中的 4 至 8 位连续数字替换为 [CODE]，金额数字（如 5000元、$199.00）替换为 [AMOUNT]。
   * 状态写入 pending_privacy（纳入后续 /pending 拉取与 /ack 闭环）。
#### F1.4 去重、原子销毁与硬 TTL
 * **主键与防碰撞兜底**：若邮件头缺失 Message-ID，使用 SHA-256(from_addr + to_addr + subject + date + rawSize) 生成合成 ID，避免同一秒连发同主题系统告警发生哈希碰撞。SQL 采用 INSERT OR IGNORE 写入（默认全局 message_id 唯一实现跨邮箱抄送去重；若需按账号独立留档，可切换为 (source_account, message_id) 联合唯一）。
 * **原子批量回写与即时清空**：POST /api/emails/ack 必须使用 **env.DB.batch([...])** 一次打包原子执行所有状态更新与 briefings 写入，并在同一批次中将成功条目及达到 3 次重试上限的死信条目的 body_text 立刻置为 NULL。
 * **24 小时硬 TTL**：Worker 配置原生 Cron 每日运行一次，无条件将 received_at 超过 24 小时且 body_text IS NOT NULL 的记录置空正文。
### 3.2 模块二：1G VPS 端处理引擎（Python + uv）
#### F2.1 调度、防重入与 IMAP 兜底游标
 * **定时触发**：系统 cron（或 systemd timer）按设定时间段触发，跑完即退出释放全部内存。
 * **主动触发**：
   * 若 VPS 可直连 Telegram：运行轻量 Telegram Bot（常驻不超过 35MB），支持 /mail（立即生成简报）与 /last（查看上次简报）。
   * 若网络受限：运行极简 HTTP 触发端点配合手机快捷指令，推送走飞书 / 企微 / Bark Webhook。
 * **并发锁**：进程入口使用 Linux flock 文件锁，防止定时任务与手动触发撞车。
 * **IMAP 兜底本地游标（按需启用）**：若某个源邮箱无法自动转发而走本地 IMAP 授权码拉取，在 VPS 本地维护极轻的 imap_cursor.json（按账号记录 uidvalidity 与 last_uid）。每次仅以只读模式（EXAMINE）拉取 UID 大于 last_uid 的增量邮件；若检测到 UIDVALIDITY 变更则自动重置游标，绝不修改原邮箱已读状态。
#### F2.2 编码解码、HTML 清洗与单一规则中心（rules.yaml）
所有业务过滤与脱敏规则统一收口于 VPS 本地 rules.yaml，修改即生效，无需重部署 Worker：
 1. **RFC 2047 邮件头解码**：使用 Python 标准库 email.header.decode_header() 对所有入参的 subject 和 from_name 做统一解码与多行折行拼接，兜底解决 Worker 降级抢救出的 Base64/Quoted-Printable 原始头乱码问题。
 2. **HTML 转文本与剥壳**：对 body_format = 'html' 的邮件使用 lxml / BeautifulSoup 提取纯文本（天然剥离超链接中的敏感 href 参数）；压缩连续空行并剥离历史回复引用块（如 -----Original Message-----、On ... wrote: 之后的内容）。
 3. **L1 噪音丢弃**：匹配发件人/域名/关键词广告黑名单，标记为 skipped_noise，不发往 LLM，不展示明细（仅计入底部统计）。
 4. **L2 隐私兜底拦截**：匹配银行、支付平台、税单、薪资、合同等发件人或正文关键词，标记为 skipped_privacy，对标题做金额/数字脱敏，正文不发往 LLM，归入简报底部隐私提醒区。
 5. **L3 正文与标题带编号脱敏**：针对单封邮件维护局部实体映射表，将同一实体的多次出现映射为同一编号占位符（如 [PHONE_1]、[PHONE_2]、[ID_1]、[CARD_1]、[SECRET_1]），覆盖手机号、身份证号、银行卡号、常见 API Key 及 URL 敏感参数。
 6. **正文预算截断**：清洗脱敏后若正文超过 3000 字符，保留**前 2500 字符 + 末尾 500 字符**，兼顾开头主题与结尾截止时间/结论。
#### F2.3 前置非 Re: 风暴折叠与单封并发 LLM 总结
 * **区分讨论串与告警风暴**：调用 LLM 之前，检查邮件主题是否带有 Re: / 回复: 前缀：
   * **非 Re: 的系统通知/告警**：按 (from_addr, 标准化 subject) 分组。同组大于 1 封时，仅抽最新 1 封发往 LLM，同组其余邮件直接复用该条摘要并在展示时标注 （同主题共 N 封），防止监控或 CI 告警风暴刷爆 API。
   * **带 Re: / 回复: 的真人往来邮件**：**不执行单封丢弃折叠**，保留每封增量邮件独立进入 LLM 总结（或在模板展示时按时间顺序归并到同一讨论串下），避免丢掉前文正事只剩一句“好的收到”。
 * **单封并发与容错**：使用 asyncio + httpx.AsyncClient + asyncio.Semaphore(5) 控制 5 并发调用 OpenAI 兼容 API（带 429 / 5xx 指数退避重试）。
 * **防提示词注入与广泛模型兼容**：
   * Prompt 中使用明确分隔符包裹不可信邮件正文。
   * **不写死 json_schema**：默认使用兼容性最高的 response_format={"type": "json_object"}，把字段要求写在 System Prompt 中，返回后通过**正则提取 JSON 块 + Pydantic 强校验**双重兜底，确保各类高性价比中转 API 与开源模型均可稳定运行。
   * LLM 仅输出单封结构化 JSON（category、one_line_summary、action_needed），不生成整份简报排版文本。
#### F2.4 本地模板拼装、HTML 模式推送与自动分段
 * **本地拼装**：Python 模板引擎按优先级拼装简报，结构依次为：
   1. 🔴 待办 / 需回复
   2. 🟡 重要通知
   3. 🔵 一般资讯
   4. 🔒 隐私保护已跳过（统一汇总 Worker 的 pending_privacy 与 VPS 的 skipped_privacy，仅展示脱敏后的发件人与主题）
   5. ⚠️ 异常未解析提醒（仅当存在达到 3 次重试上限进入 failed 的死信邮件时展示）
   6. 底部统计栏（总数 / 总结数 / 隐私跳过数 / 噪音过滤数）
   * 凡 has_attachments = 1 的条目追加 📎 附件: 文件名1, 文件名2；凡 is_truncated = 1 的条目追加 ✂️ 原邮件过大已截断。
 * **Telegram HTML 模式 + 纯文本降级**：Telegram 推送统一采用 parse_mode="HTML"，所有动态文本仅需经 Python 标准库 html.escape() 转义 &、小于号与大于号，彻底规避 Markdown/MarkdownV2 因邮件标题中的下划线、方括号、星号引发的 400 解析死循环。若接口仍返回 400，自动剥离 HTML 标签降级为纯文本重推一次。
 * **3500 字符自动分段**：发送前检测消息长度，超过 **3500 字符**时按分类或单条邮件边界切分为多条消息顺序推送，全部返回 200 OK 后再调用 /api/emails/ack（并同步更新本地 imap_cursor.json 如已启用）。
## 4. 数据模型设计
### 4.1 Cloudflare D1（SQLite）
```sql
-- 1. 邮件状态与临时缓存表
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

-- 2. 简报推送记录表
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

```
### 4.2 VPS 本地 IMAP 兜底游标（imap_cursor.json，仅启用 IMAP 兜底时创建）
```json
{
  "qq": {
    "uidvalidity": 1701234567,
    "last_uid": 4821,
    "updated_at": 1764376200
  }
}

```
### 4.3 邮件状态机流转矩阵
| 当前状态 | 触发事件 | 目标状态 | body_text 动作 |
|---|---|---|---|
| 入库（普通 / 验证白名单） | Worker 接收 | pending | 写入截断后的纯文本或 HTMLRewriter 精简 HTML |
| 入库（高危安全阀） | Worker 安全阀命中 | pending_privacy | 保持 NULL（永不入库） |
| pending | VPS 噪音过滤命中 | skipped_noise | /ack 批处理置 NULL |
| pending | VPS 隐私规则命中 | skipped_privacy | /ack 批处理置 NULL |
| pending | LLM 总结且推送成功 | summarized | /ack 批处理置 NULL |
| pending | LLM 异常（重试不足 3 次） | pending（retry_count + 1） | 保留供下次重试（受 24h TTL 兜底） |
| pending | LLM 异常（重试达到 3 次） | failed（死信隔离） | /ack 批处理置 NULL |
| pending_privacy | 拉取展示于隐私区并推送成功 | skipped_privacy | 已为 NULL，绑定 briefing_id 闭环 |
## 5. Worker ↔ VPS 接口契约
所有请求须携带请求头 Authorization: Bearer <API_TOKEN>（密钥通过 wrangler secret put 注入）。
### 5.1 拉取待处理队列
 * **Endpoint**：GET /api/emails/pending?limit=50
 * **逻辑**：查询 status IN ('pending', 'pending_privacy') AND retry_count < 3，按 received_at ASC 返回。
### 5.2 原子分轨回写与正文销毁
 * **Endpoint**：POST /api/emails/ack
 * **请求体示例**：
```json
{
  "briefing": {
    "id": "20261129_083015_a3f9",
    "trigger_type": "manual",
    "total_count": 12,
    "summarized_count": 7,
    "privacy_skipped_count": 2,
    "noise_skipped_count": 2,
    "failed_count": 1,
    "content_text": "...",
    "push_channel": "telegram",
    "push_status": "sent"
  },
  "succeeded": [
    {
      "id": "uuid-1",
      "status": "summarized",
      "category": "action_required",
      "ai_summary": "导师提醒周五前提交实验阶段报告。"
    },
    {
      "id": "uuid-2",
      "status": "skipped_privacy",
      "category": "privacy",
      "ai_summary": null
    }
  ],
  "failed": [
    {
      "id": "uuid-3",
      "reason": "llm_json_parse_error"
    }
  ]
}

```
 * **服务端原子动作**：组装所有 SQL 语句并调用 **env.DB.batch(statements)** 一次执行——写入 briefings 表；批量更新 succeeded 条目（含 pending_privacy 转 skipped_privacy）并将 body_text = NULL；对 failed 条目执行 retry_count = retry_count + 1，当新值达到 3 时同步将 status = 'failed' 且 body_text = NULL。
### 5.3 获取最近简报
 * **Endpoint**：GET /api/briefings/latest
 * **用途**：供主动交互渠道（如 Telegram /last）查询最近一次推送内容。
## 6. 非功能性需求与约束
| 维度 | 指标与硬性要求 |
|---|---|
| **VPS 内存开销** | 定时模式常驻 0MB、峰值小于 80MB；常驻触发 Bot 小于 35MB（适配 1GB RAM VPS）。 |
| **Worker 资源预算** | 单次入站解析 CPU 耗时控制在 1–5ms（严格低于免费版 10ms 上限），内存小于 128MB。 |
| **数据安全与隐私** | 账号接管类正文零落盘；D1 任意邮件明文最长留存不超过 24 小时；API Token 与推送密钥全部通过 Secret / 环境变量管理，严禁硬编码入库。 |
| **可用性与幂等性** | 单封邮件失败不阻塞整批；推送失败不发 /ack 下次补偿；Worker 异常绝不触发源邮箱退信；Telegram 推送支持 HTML 转义与纯文本降级。 |
| **月度运行成本** | Cloudflare（Email Routing + Workers + D1）运行于免费额度内；云端 LLM API 月费控制在 5 元人民币以内。 |
## 7. 实施里程碑与验收标准
| 阶段 | 核心交付物 | 验收标准 |
|---|---|---|
| **Phase 0：前置验证** | 三邮箱转发实测 + VPS 至 Telegram 连通性测试 | 确认 Gmail / Outlook / QQ 到达 Cloudflare Email Routing 的实际情况（明确是否需要为个别邮箱开启 IMAP 兜底）；确认最终推送渠道。 |
| **Phase 1：边缘层上线** | D1 Schema、Cloudflare Email Worker（含白名单前置、512KB 截断、HTMLRewriter 清节点与注释、10 行安全阀、env.DB.batch() 分轨 /ack、24h Cron） | 发送验证信、复杂 Outlook HTML、大附件、含验证码主题 4 类测试信，Worker 均无 CPU 超限与退信，D1 记录及脱敏结果符合预期。 |
| **Phase 2：VPS 引擎上线** | Python (uv) 处理脚本、rules.yaml、RFC 2047 解码、非 Re: 风暴折叠、json_object + Pydantic 校验、IMAP 游标模块 | 模拟 20 封混合测试邮件（含告警风暴、Re: 讨论串、隐私账单、超长正文），验证折叠策略、带编号脱敏、pending_privacy 闭环与 /ack 正文销毁全部通过。 |
| **Phase 3：推送与联调** | Telegram HTML 分段推送与纯文本降级、cron + 主动触发、flock 锁 | 构造超过 4000 字且含大量下划线/方括号的简报验证无 400 且自动分段成功；同分钟连按两次 /mail 验证无主键冲突；连续稳定运行 7 天无漏信与 OOM。 |
