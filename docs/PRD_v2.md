# 多邮箱 AI 智能简报系统 — 产品需求文档（PRD v2.0）

| 文档属性 | 内容 |
| --- | --- |
| **项目名称** | MailBrief（多邮箱 AI 智能简报系统） |
| **文档版本** | v2.0（全量 VPS 主动拉取版，取代 v1.1） |
| **更新日期** | 2026-11-30 |
| **目标环境** | Azure 1GB RAM Linux VPS（Python / `uv` + 本地 SQLite） |
| **核心约束** | 极低常驻内存、邮件正文零落盘、零原箱状态污染、源级故障隔离 |

---

## 0. v1.1 → v2.0 核心架构变更说明

* **彻底下线 Cloudflare 转发链路**：实测确认 Outlook 自动转发至 Cloudflare Email Routing 时，微软 IPv6 出口网段（`2a01:111:f403:c100::*`）无法通过 Cloudflare 入站 SPF 校验，在 `mx.cloudflare.net` 阶段直接返回 `5.7.1` 拒收。同时，自动转发天然破坏 SPF/DMARC 对齐，Gmail 与 QQ 邮箱同样存在垃圾箱静默漏转、DMARC 拒收及高频转发风控退信隐患。


* **收敛为全量 VPS 主动拉取**：全面停用源邮箱自动转发，移除 Cloudflare Email Routing、Email Worker 与 D1 依赖。三家邮箱（Outlook、Gmail、QQ）统一由 Azure VPS 直接拉取，消除“半推半拉”分裂架构与分布式状态裂脑。


* **状态与游标收口至本地 SQLite**：以本地 `data/mailbrief.db` 替代远程 D1，统一管理邮件去重、摘要归档与各源同步游标。邮件正文全程仅在内存中流转，**永不写入磁盘**，隐私暴露面进一步收窄。



---

## 1. 背景与目标

### 1.1 业务背景

个人日常邮件分散在 Outlook、Gmail、QQ 邮箱等多个平台，高频夹杂验证码、营销推广与低价值通知。需要一套极简、低开销的自动化系统，定时或在用户主动触发时汇总各邮箱增量邮件，生成结构化简报并推送至 Telegram（或国内 Webhook 渠道）。

### 1.2 核心目标

1. **白盒拉取与状态可追溯**：VPS 作为受信客户端直连官方 API / IMAP 增量拉取，彻底规避转发拒收黑盒；用户可追溯每封邮件的处理状态，且绝不修改源邮箱的“已读/未读”状态。


2. **正文零落盘与隐私最小化**：邮件正文不经过第三方边缘节点或云端数据库，在 VPS 内存中完成本地规则拦截与带编号脱敏；高危账号接管及金融隐私邮件正文绝不发往云端 LLM。


3. **极低资源占用**：在 1GB 内存 Azure VPS 上稳定运行，定时模式常驻内存 0MB（峰值控制在 80MB 以内），Telegram Bot 交互模式常驻内存不超过 35MB，拉取 IMAP 时严禁下载附件二进制以防 OOM。
4. **高鲁棒性**：单源故障不阻塞全局简报；防 Graph Delta 变更对象崩溃、防 `msal` 缓存丢失断链、防提示词注入、防告警风暴与 Telegram 推送解析/超长死循环。



### 1.3 非目标（Out of Scope）

* 不构建 Webmail 收件箱或支持邮件发送/回复。
* 不对 PDF/图片附件做 OCR 或内容解析（仅提取并提示非内嵌附件文件名）。
* 不在 VPS 或外部 GPU 集群部署本地深度学习 NER / VLM。
* IMAP 源（Gmail / QQ）仅同步收件箱（`INBOX`），不扫描垃圾邮件目录；`OutlookGraphSource` 同步 **`Inbox` + `JunkEmail`** 两个目录（个人版 Outlook 反垃圾极易误杀首次联系邮件，故放开 `JunkEmail` 并以规则过滤与少量额外 LLM 额度消耗换取零漏信）。



---

## 2. 系统总体架构

系统全部收敛于单台 Azure 1GB RAM VPS，取消外部中转层，数据流呈单向线性管道：

1. **多源适配器层（`src/sources/`）**：
* `OutlookGraphSource`：通过 Microsoft Graph API Delta Query 拉取个人版 Outlook `inbox` 与 `junkemail` 双目录增量。


* `ImapSource`：一套通用只读 IMAP 拉取器，同时对接 Gmail（16 位应用专用密码）与 QQ 邮箱（16 位授权码）。




2. **前置去重与清洗脱敏层（内存态）**：
* 汇总各源返回的 `EmailItem`，先查询本地 SQLite `emails.message_id` 执行前置去重，防止异常重跑导致重复调用 LLM 与重复推送。


* 依次执行 RFC 2047 邮件头解码、`lxml` HTML 清洗与引用剥离、单一规则中心（`rules.yaml`）L1 噪音过滤 / L2 隐私整封拦截 / L3 带编号实体打码、以及正文长度预算截断。


3. **并发摘要与模板拼装层**：
* 针对非 `Re:` / `回复:` 的系统通知做前置同主题风暴折叠；保留 `Re:` 真人讨论串完整上下文。
* 使用 `asyncio` 5 并发调用 OpenAI 兼容 API（`json_object` 模式 + Pydantic 强校验），本地模板引擎拼装最终 HTML 简报。


4. **分段推送与本地单事务闭环**：
* Telegram `parse_mode="HTML"` 自动按 3500 字符分段推送（失败降级纯文本）。
* 全部推送分段返回 `200 OK` 后，在本地 SQLite **单个事务**内原子提交 `briefings`、写入 `emails` 元数据与摘要（不含正文）、并推进成功源的 `sync_cursors`。



---

## 3. 功能需求详细说明

### 3.1 模块一：多源主动拉取适配器

#### F1.1 `OutlookGraphSource`（个人版 Microsoft Graph API）

* **Azure 前置注册要求**：微软自 2024 年 6 月起要求应用注册必须归属 Entra 目录；若个人账号无关联目录，需先创建免费 Entra 目录外壳，再在其中新建 App Registration，选择“仅个人 Microsoft 帐户（PersonalMicrosoftAccount）”，开启“允许公共客户端流”，配置委托权限 `Mail.Read` 与 `offline_access`。


* **认证与 Token 原子持久化**：
* 固定使用个人租户端点 `[https://login.microsoftonline.com/consumers](https://login.microsoftonline.com/consumers)`。


* 提供 CLI 子命令 `uv run mailbrief auth-outlook`，通过 Device Code Flow 完成无头终端首次授权。


* 使用 `msal.SerializableTokenCache` 管理 Token；**每次调用 `acquire_token_silent()` 或 `acquire_token_by_device_code()` 后，必须检查 `if cache.has_state_changed:**`，通过临时文件 + `os.replace` 原子写回 `data/outlook_token.json` 并保持 `0600` 文件权限，防止轮换后的 Refresh Token 丢失导致长期断链。




* **Delta Query 增量拉取与硬伤防护**：
* **首次初始化（跳过历史旧信，无 `$filter`）**：个人租户 Graph Delta 将 `changeType=created` 与 `$filter=receivedDateTime ge ...` 叠加时存在静默漏信及空格/OData 解析风险，故全程不使用 `$filter`（查询参数值亦不含空格）。首次初始化各目录（`GET /v1.0/me/mailFolders/inbox/messages/delta` 与 `GET /v1.0/me/mailFolders/junkemail/messages/delta`）时，仅携带 `changeType=created&$select=id` 沿 `@odata.nextLink` 廉价翻页并丢弃历史条目，仅保存最终 `@odata.deltaLink`（双目录游标以 JSON `{"inbox": "...", "junk": "..."}` 存于 `sync_cursors.cursor_value`；兼容旧版纯字符串游标作为 `inbox` 增量起点并惰性初始化 `junk`）。


* **强制请求头透传**：由于 HTTP Header 不会编码进 `@odata.nextLink` 或 `@odata.deltaLink`，**每一次翻页与增量轮询都必须显式携带** `Prefer: outlook.body-content-type="text"`（由微软服务端直接输出干净纯文本，绕开 Outlook VML/HTML 清洗坑）以及 `Prefer: odata.maxpagesize=50`。


* **防御性解析与字段兜底**：响应循环开头必须过滤掉包含 `@removed` 字段的对象（`debug` 日志跳过）。为避免因 Graph 省略可选字段导致新邮件静默漏信：当缺少 `internetMessageId` 时，使用稳定的合成 ID `graph:{id}` 兜底并输出 `warning` 日志（包含 Graph 行 `id`），仅当行 `id` 与 `internetMessageId` 同时缺失或为空时才输出 `warning` 日志跳过；当缺少或无法解析 `receivedDateTime` 时，回退为同步时钟 `int(clock())` 并输出 `warning` 日志（包含 Graph 行 `id`），保留消息不丢弃；所有异常行均留痕记录，绝不静默丢信或触发 `KeyError`。


* **真实附件名按需拉取**：仅当 `hasAttachments == True` 时，请求 `GET /v1.0/me/messages/{id}/attachments?$select=name,isInline`，**过滤掉 `isInline == True` 的内嵌签名图/追踪图**，仅保留真实附件文件名。


* **`410 Gone` 自动重建**：当微软回收旧 `deltaLink` 返回 `410`（`syncStateNotFound` / `resyncRequired`）时，对该目录重新发起全字段 Delta（`changeType=created&$select=id,internetMessageId,...`，同样不带 `$filter`），在客户端按 `received_at >= (last_sync_at or now) - 300` 过滤回补（配合前置 `message_id` 去重保证不漏不重）并保存新 `deltaLink`；重建过程若再次返回 `410` 则抛出 `delta_gone`。





#### F1.2 `ImapSource`（Gmail + QQ 邮箱统一只读 IMAP）

* **认证配置**：
* **Gmail**（`imap.gmail.com:993` SSL）：开启两步验证后生成 **16 位应用专用密码**，避免 Gmail API 在 GCP Testing 状态下 Refresh Token 每 7 天强制过期的问题。


* **QQ 邮箱**（`imap.qq.com:993` SSL）：网页端「设置 → 账号与安全」开启 IMAP 后生成 **16 位专用授权码**。




* **只读游标增量策略**：
* 连接后必须使用只读命令 `EXAMINE INBOX`（严禁使用 `SELECT` 或依赖 `UNSEEN` 未读标记），确保绝不修改原邮箱已读状态。


* 校验邮箱 `UIDVALIDITY`；首次运行仅记录当前最新 UID（跳过历史旧信），后续仅拉取 `UID SEARCH UID {last_uid + 1}:*`。若 `UIDVALIDITY` 发生变化，重置游标并从最近时间窗口兜底拉取。




* **1GB 内存防 OOM 保护**：
* 严禁直接执行 `FETCH <uid> (RFC822)` 下载整封含附件的原始邮件。
* 单封邮件必须分两步拉取：先 `FETCH <uid> (BODYSTRUCTURE BODY.PEEK[HEADER] RFC822.SIZE)`，解析 MIME 结构提取真实附件文件名并定位 `text/plain`（优先）或 `text/html` 的 Part ID；再仅通过 `BODY.PEEK[<part_id>]` 拉取正文段（超过 64KB 直接截断），**附件二进制一字节不下载**。



#### F1.3 源级故障隔离

* 三个邮箱源独立拉取并捕获异常，返回统一的 `SourceFetchResult(account, items, next_cursor, error)`。
* 任一源失败（如 Outlook `invalid_grant` 授权失效、QQ/Gmail 临时超时）绝不中断其余源的总结与推送，而是在简报顶部插入醒目告警横幅（如 `⚠️ Outlook 同步失败（授权已过期），请 SSH 运行 uv run mailbrief auth-outlook 重新授权`），且该失败源的 `sync_cursors` 保持不推进。

---

### 3.2 模块二：前置去重、清洗与单一规则中心

#### F2.1 前置去重

* 合并所有成功源的 `EmailItem`。若邮件头缺失 `Message-ID`，使用 `SHA-256(from_addr + to_addr + subject + received_at + size)` 生成合成 ID。
* 在进入脱敏和 LLM **之前**，批量查询本地 SQLite `emails` 表，过滤掉已存在的 `message_id`，彻底规避跨邮箱抄送重复与异常重跑时的重复计费/重复推送。



#### F2.2 解码、HTML 清洗与 `rules.yaml`

所有过滤与脱敏规则集中维护于本地 `rules.yaml`，修改即生效：

1. **RFC 2047 邮件头解码**：使用 Python 标准库 `email.header.decode_header()` 统一解码 `subject` 与 `from_name` 并拼接多行折行。
2. **HTML 转纯文本与剥壳**：针对 `body_format == 'html'` 的邮件使用 `lxml` / `BeautifulSoup` 抽取纯文本（自动剥离链接 `href` 中的敏感参数）；正则压缩连续空行并剥离历史回复引用块（如 `-----Original Message-----`、`On ... wrote:` 之后的内容）。
3. **L1 噪音丢弃**：匹配发件人/域名/关键词广告黑名单 → 标记 `skipped_noise`，不发往 LLM，不展示明细（仅计入底部统计）。
4. **L2 隐私整封拦截**：
* 覆盖**账号接管级高危词**（严禁使用裸词 `code`，仅用组合词与高置信中文词：`verification code`、`security code`、`passcode`、`one-time`、`\botp\b`、`reset password`、`magic link`、`login link`、`验证码`、`动态码`、`校验码`、`安全码`、`重置密码`、`登录链接`）以及**金融/敏感词**（银行、支付账单、税单、薪资、合同）。
* 命中后标记 `skipped_privacy`，正文直接丢弃绝不发往 LLM；对 `subject` 中的 4–8 位连续数字替换为 `[CODE]`，金额数字替换为 `[AMOUNT]`，归入简报底部隐私提醒区。


5. **L3 带编号实体脱敏**：针对单封邮件维护局部实体映射表，将同一实体的多次出现替换为同一编号占位符（`[PHONE_1]`、`[PHONE_2]`、`[ID_1]`、`[CARD_1]`、`[SECRET_1]`），覆盖手机号、身份证号、银行卡号、常见 API Key 及 URL 敏感参数。
6. **正文预算截断**：清洗脱敏后若超过 3000 字符，保留**前 2500 字符 + 末尾 500 字符**。

---

### 3.3 模块三：并发 LLM 总结与本地拼装推送

#### F3.1 非 `Re:` 风暴折叠与单封并发 LLM

* **区分告警风暴与真人讨论串**：
* **非 `Re:` / `回复:` 的系统通知**：按 `(from_addr, 标准化 subject)` 分组；同组大于 1 封时仅取最新 1 封送入 LLM，其余复用摘要并标注 `（同主题共 N 封）`。
* **带 `Re:` / `回复:` 的往来讨论**：不丢弃历史单封，逐封进入总结并在展示时按时间顺序归并。


* **并发调用与兼容性兜底**：
* 使用 `asyncio` + `httpx.AsyncClient` + `asyncio.Semaphore(5)` 控制 5 并发调用 OpenAI 兼容 API，单封内置最多 3 次指数退避重试（针对 `429` / `5xx` / JSON 解析异常）。
* Prompt 中使用明确边界分隔符包裹不可信正文防提示词注入；默认使用兼容性最好的 `response_format={"type": "json_object"}`，返回后通过**正则提取 JSON 块 + Pydantic 强校验**双重兜底，确保低成本 API 与开源模型均可稳定运行。
* 3 次重试后仍失败的单封邮件标记 `status = 'failed'`，不阻塞整批简报，并在简报底部追加异常提醒。



#### F3.2 模板拼装、HTML 分段推送与调度

* **本地拼装顺序**：
1. `⚠️ 同步源异常告警`（仅当有源拉取失败时展示）
2. `🔴 待办 / 需回复`
3. `🟡 重要通知`
4. `🔵 一般资讯`
5. `🔒 隐私保护已跳过`（仅展示脱敏后的发件人与主题）
6. `⚠️ 异常未解析提醒`（仅当存在 `failed` 邮件时展示）
7. 底部统计栏（总数 / 总结数 / 隐私跳过数 / 噪音过滤数 / 失败数）


* 含真实附件的条目末尾追加 `📎 附件: 文件名1, 文件名2`。


* **Telegram HTML 模式 + 3500 字自动分段**：统一使用 `parse_mode="HTML"` 与 `html.escape()` 转义 `&`、`<`、`>`；若遇到 `400` 解析错误自动剥标签降级纯文本重推；单条超过 **3500 字符**按分类/条目边界切分多条顺序发送。
* **触发与并发锁**：定时靠系统 `cron`（常驻 0MB）；主动触发靠轻量 Telegram Bot（`/mail` 立即运行、`/last` 查上次简报，常驻不超过 35MB）；入口使用 Linux `flock` 文件锁防重入。

---

## 4. 本地数据模型设计（`data/mailbrief.db` / SQLite）

本地 SQLite 启用 `WAL` 模式，**不存储任何邮件正文 `body_text**`，仅存元数据、摘要与游标：

```sql
-- 1. 同步游标表（统一管理 Graph Delta 与 IMAP UID）
CREATE TABLE sync_cursors (
    account TEXT PRIMARY KEY,                   -- 'outlook' | 'gmail' | 'qq'
    protocol TEXT NOT NULL,                     -- 'graph_delta' | 'imap_uid'
    cursor_value TEXT,                          -- Graph 存 {"inbox","junk"} JSON；IMAP 存 last_uid
    uidvalidity TEXT,                           -- 仅 IMAP 使用
    last_sync_at INTEGER NOT NULL,              -- 上次成功同步的 Unix 秒（Graph 410 重建锚点）
    updated_at INTEGER NOT NULL
);

-- 2. 邮件去重与处理账本（无 body_text 字段，正文零落盘）
CREATE TABLE emails (
    id TEXT PRIMARY KEY,                        -- UUID
    message_id TEXT UNIQUE NOT NULL,            -- 邮件头 Message-ID（缺失时 SHA-256 兜底）
    source_account TEXT NOT NULL,               -- 'outlook' | 'gmail' | 'qq'
    from_addr TEXT NOT NULL,
    from_name TEXT,
    subject TEXT,                               -- 隐私命中时已做 [CODE]/[AMOUNT] 脱敏
    has_attachments INTEGER NOT NULL DEFAULT 0, -- 0/1（已排除 isInline 内嵌图）
    attachment_names TEXT,                      -- JSON 数组，如 '["report.pdf"]'
    received_at INTEGER NOT NULL,               -- 收到时间（Unix 秒）
    status TEXT NOT NULL,                       -- summarized | skipped_privacy | skipped_noise | failed
    category TEXT,                              -- action_required | important | info | privacy | noise
    ai_summary TEXT,                            -- 单封一句话摘要
    briefing_id TEXT,                           -- 关联 briefings.id
    processed_at INTEGER NOT NULL               -- 处理完成时间（Unix 秒）
);

CREATE INDEX idx_emails_briefing ON emails(briefing_id);
CREATE INDEX idx_emails_received ON emails(received_at DESC);

-- 3. 简报推送日志表
CREATE TABLE briefings (
    id TEXT PRIMARY KEY,                        -- 格式：YYYYMMDD_HHMMSS_<4位随机hex>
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

### 单事务提交规则

推送全部返回 `200 OK` 后，在同一个 SQLite 事务中原子执行：

1. `INSERT INTO briefings (...)`；
2. 批量 `INSERT OR IGNORE INTO emails (...)`；
3. 对本次**拉取成功**的邮箱源执行 `INSERT OR REPLACE INTO sync_cursors (...)`（拉取失败的源不更新游标）。

---

## 5. 非功能性需求与安全约束

| 维度 | 指标与硬性要求 |
| --- | --- |
| **VPS 内存开销** | 定时模式常驻 0MB、峰值小于 80MB；常驻 Bot 小于 35MB（适配 Azure 1GB RAM VPS）；IMAP 严禁下载附件二进制。 |
| **隐私与凭证安全** | 邮件正文零落盘；`data/outlook_token.json` 权限强制 `0600` 并使用临时文件原子替换；所有应用密码、授权码、API Key 仅通过 `.env`（权限 `0600`）注入，严禁入库。 |
| **可用性与幂等性** | 单源故障不影响其余邮箱简报；前置 `message_id` 去重防重跑重复计费；Telegram HTML 转义 + 纯文本降级防 `400` 死循环；`briefings.id` 含秒级时间与随机后缀防连按撞主键。 |
| **月度运行成本** | 零 Cloudflare 付费依赖、零邮箱转发额外成本；云端 LLM API 月费控制在 5 元人民币以内。 |

---

## 6. 仓库改造与实施里程碑

| 阶段 | 核心交付物与代码改动 | 验收标准 |
| --- | --- | --- |
| **Phase 1：清理与存储层** | 停用三邮箱自动转发与 Cloudflare Worker；新增 `src/storage.py`（SQLite WAL 初始化、`sync_cursors`、前置批量查重、单事务提交） | 本地 `mailbrief.db` 建表成功，单事务写入与幂等去重单元测试通过。 |
| **Phase 2：拉取适配器** | 新增 `src/sources/base.py`、`src/sources/outlook_graph.py`（含 `auth-outlook` CLI）及升级 `src/sources/imap_client.py`（只读 `BODYSTRUCTURE` + `BODY.PEEK`）；更新 `config.py`

 | 完成 Azure Entra 注册与终端 Device Code 授权，验证 `outlook_token.json` 静默刷新原子落盘；三邮箱均成功跳过历史旧信并仅拉取新测试信，带大附件邮件内存峰值无飙升、原邮箱未读状态不变。 |
| **Phase 3：管道合流与联调** | 更新 `pipeline.py` 接入三源拉取、源级异常告警横幅、前置去重与本地单事务提交；复用既有 `rules.yaml`、风暴折叠、并发 LLM 与 Telegram 分段推送 | 模拟单源断网/授权过期、Outlook 邮件标已读（触发 Delta 变更）、带内嵌图邮件、同主题风暴与超长简报，全部按预期处理且连续 7 天零 OOM / 零漏信。 |

