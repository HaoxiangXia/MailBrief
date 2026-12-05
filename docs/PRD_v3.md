# 多邮箱 AI 智能简报系统 — 产品需求文档（PRD v3.0）

| 文档属性 | 内容 |
| --- | --- |
| **项目名称** | MailBrief（多邮箱 AI 智能简报系统） |
| **文档版本** | v3.0（两阶段 LLM + 每日 4 次调度版） |
| **更新日期** | 2026-12-01 |
| **取代关系** | 本文档**取代 v2.0**；`docs/PRD_v2.md` 保留为历史版本，不再作为需求依据 |
| **目标环境** | Azure 1GB RAM Linux VPS（Python / `uv` + 本地 SQLite） |
| **核心约束** | 极低常驻内存、邮件正文零落盘、零原箱状态污染、源级故障隔离、Stage 2 不接触正文 |

---

## 0. 架构原则

* **全量 VPS 主动拉取（v2 基线保留）**：停用源邮箱自动转发，移除邮件边缘路由、入站处理函数与远程数据库依赖。Outlook、Gmail、QQ 三家邮箱统一由 Azure VPS 直接拉取，不存在“半推半拉”的第二条链路。

* **状态与游标收口至本地 SQLite**：`$MAILBRIEF_STATE_DIR/mailbrief.db` 统一管理去重、摘要归档、简报日志与各源同步游标；同一目录承载 `outlook_token.json` 与 `mailbrief.lock`，因此 systemd 沙箱只需开放这一个可写目录。

* **正文零落盘**：邮件正文只在进程内存中流转，永不写入磁盘、日志或 SQLite；Stage 2 也不接收正文，隐私暴露面收窄到单次进程、单封邮件。

* **唯一 Pipeline**：仓库只有一个 `Pipeline(settings, storage, sources)`，cron、`/mail`、HTTP 触发与 `--dry-run` 全部复用同一实现，不存在第二套推送或回退路径。

* **两阶段 LLM，职责单一**：Stage 1 逐封做结构化提取；Stage 2 仅消费元数据与 Stage 1 结果，产出本轮概览与去重待办。Stage 2 失败由 pipeline 确定性降级，绝不阻塞推送。

* **分级详略渲染**：待办/重要/一般资讯三类使用不同详略模板，展示时间统一按 `display_timezone`（默认 `Asia/Shanghai`）格式化。

---

## 1. 背景与目标

### 1.1 业务背景

个人日常邮件分散在 Outlook、Gmail、QQ 邮箱等多个平台，高频夹杂验证码、营销推广与低价值通知。系统定时拉取增量邮件，生成结构化简报推送至 Telegram；v3 在 v2 基础上提高推送频率、降低遗漏，并把“单封摘要”升级为“单封要点 + 本轮全局概览 + 去重待办清单”。

### 1.2 核心目标

1. **白盒拉取与状态可追溯**：VPS 作为受信客户端直连官方 API / IMAP 增量拉取；可追溯每封邮件的处理状态，且绝不修改源邮箱的已读/未读状态。

2. **正文零落盘与隐私最小化**：正文不经过任何边缘节点或云端数据库；高危账号接管与金融隐私邮件整封拦截，正文绝不发往 LLM。

3. **每日 4 次稳定推送**：北京时间 10:00 / 14:00 / 18:00 / 22:00 各推送一轮；单轮最多处理 100 封新邮件，覆盖 4–12 小时窗口积压。

4. **每轮反馈**：无新邮件且各源同步成功时推送「本轮没有新邮件。」，纯噪音轮次推送过滤概览。源异常或待重试邮件每轮立即提醒。

5. **极低资源占用**：1GB 内存 VPS 上定时模式常驻 0MB（峰值 <80MB），Bot 常驻 <35MB；IMAP 严禁下载附件二进制。

6. **高鲁棒性**：单源故障不阻塞全局简报；防提示词注入；Stage 2 失败本地降级；Telegram 超长/解析错误自动分段与降级。

### 1.3 非目标（Out of Scope）

* 不构建 Webmail 收件箱，不支持邮件发送/回复。
* 不对 PDF/图片附件做 OCR 或内容解析（仅提示非内嵌附件文件名）。
* 不在 VPS 或外部 GPU 集群部署本地深度学习 NER / VLM。
* IMAP 源（Gmail / QQ）仅同步 `INBOX`；`OutlookGraphSource` 同步 Inbox + JunkEmail 两个目录。

---

## 2. 系统总体架构

单台 Azure 1GB RAM VPS 上的单向线性管道：

1. **多源适配器层（`src/sources/`）**：`OutlookGraphSource` 通过 Graph Delta Query 拉取 `inbox` 与 `junkemail`；`ImapSource` 以只读 `EXAMINE` 对接 Gmail 与 QQ。

2. **并发拉取、待重试回源与前置去重**：`Pipeline` 以 `asyncio.gather` 并发调用所有源拉取新邮件，单源异常隔离；同时查询本地 `emails` 中 `status='failed'` 且 `retry_count < MAILBRIEF_LLM_RETRY_ROUNDS`（默认 **3**）的待重试邮件，按 `source_item_id`（Graph `id` / IMAP `UID`）向对应源回源拉取正文（若原邮件已删除则标记 `permanently_failed`）。合并后按 `emails.message_id` 过滤已终态邮件（`summarized` / `skipped_*` / `permanently_failed`），按 `received_at` 升序取 `MAILBRIEF_MAX_EMAILS_PER_RUN`（默认 **100**）条，被上限截断的源保持旧游标。

3. **清洗、规则与脱敏**：RFC 2047 邮件头解码、`lxml` HTML 清洗与引用剥离、`rules.yaml` 的 L1 噪音 / L2 隐私 / L3 实体打码、正文长度预算截断。

4. **Stage 1 — 单封结构化提取**：非 `Re:` 系统通知先做同主题风暴折叠；其余逐封 5 并发调用 LLM，得到 `category` / `action_needed` / `summary_points` / `action_item` / `deadline`。

5. **Stage 2 — 批量全局汇总**：当本轮 `summarized > 0` 时发起一次 `synthesize_batch`，输入仅元数据与 Stage 1 结果，输出 `overview` 与去重后的 `action_items`；失败则本地确定性降级。

6. **分级模板渲染**：按固定 10 段顺序拼装 HTML，所有动态字段转义，展示时间按 `display_timezone` 格式化。

7. **分段推送**：Telegram `parse_mode="HTML"`，按 3500 字符（含 UTF-16 单位）平衡分段；`400` 解析错误降级纯文本。

8. **单事务闭环**：全部分段 `200 OK` 后，在一个 SQLite 事务内写 `briefings`、写入/更新 `emails` 元数据与摘要（含待重试邮件状态与 `retry_count`）、推进成功源游标；提交失败记 `commit_failed`，退出码 5。

### 2.1 调度与触发

| 项目 | 规格 |
| --- | --- |
| 每日轮次 | 4 次 |
| 北京时间（`Asia/Shanghai`） | 10:00 / 14:00 / 18:00 / 22:00 |
| VPS UTC（`Etc/UTC`）cron 表达式 | `0 2,6,10,14 * * *` |
| 单轮上限 | `MAILBRIEF_MAX_EMAILS_PER_RUN=100` |
| 告警冷却 | `MAILBRIEF_ALERT_COOLDOWN_SECONDS=0`（每轮有错立即提醒） |
| 无新邮件 | `total == 0` 且无 `source_errors` 时推送「本轮没有新邮件。」 |

---

## 3. 功能需求详细说明

### 3.1 模块一：多源主动拉取（v2 基线保留）

#### F1.1 `OutlookGraphSource`

* 固定个人租户端点 `https://login.microsoftonline.com/consumers`；`uv run mailbrief auth-outlook` 通过 Device Code Flow 首次授权。
* `msal.SerializableTokenCache`：每次 `acquire_token_silent()` / `acquire_token_by_device_code()` 后检查 `cache.has_state_changed`，通过临时文件 + `os.replace` 原子写回 `$MAILBRIEF_STATE_DIR/outlook_token.json`，权限 `0600`。
* Delta 初始化不使用 `$filter`，仅 `changeType=created&$select=id` 廉价翻页并丢弃历史条目，只保存最终 `@odata.deltaLink`；双目录游标以 `{"inbox": "...", "junk": "..."}` 存入 `sync_cursors.cursor_value`。
* 每次翻页与增量轮询显式携带 `Prefer: outlook.body-content-type="text"` 与 `Prefer: odata.maxpagesize=50`。
* `body.content` 最多保留 64 KiB，超限置 `is_truncated=True` 并显示截断提示。
* `410 Gone` / `syncStateNotFound` 时重建 Delta，按 `received_at >= last_sync_at - 300` 回补；无游标时使用源码常量 `GONE_FALLBACK_SECONDS=86400`（24 小时，无对应环境变量）。
* 真实附件名按需请求，过滤 `isInline == True` 的内嵌图。

#### F1.2 `ImapSource`（Gmail + QQ）

* 只读 `EXAMINE INBOX`，绝不使用 `SELECT` 或 `UNSEEN`，不改变已读状态。
* 校验 `UIDVALIDITY`；首次仅记录最新 UID，之后 `UID SEARCH UID {last_uid + 1}:*`。
* 单封两步拉取：先 `FETCH <uid> (BODYSTRUCTURE BODY.PEEK[HEADER] RFC822.SIZE)` 解析 MIME 与附件名，再以 `BODY.PEEK[<part_id>]<0.65536>` 部分拉取正文；**附件二进制一字节不下载**。
* 截断按 BODYSTRUCTURE part size 判定（缺失时按实际字节数）；Base64/Quoted-Printable 残组安全丢弃，解码 `errors="replace"`。

#### F1.3 源级故障隔离

每源独立捕获异常，返回 `SourceFetchResult(account, items, next_cursor, error)`；失败源不推进游标，其余源照常总结与推送，简报顶部展示告警横幅。

### 3.2 模块二：前置去重、清洗与单一规则中心

1. **前置去重**：缺失 `Message-ID` 时用 `SHA-256(from_addr + to_addrs + subject + received_at + size)` 生成合成 ID；在脱敏与 LLM 之前批量查询 `emails.message_id` 过滤已处理邮件。
2. **解码与清洗**：`email.header.decode_header()` 解码主题与发件人；HTML 邮件用 `lxml` 转纯文本并剥离历史引用块。
3. **L1 噪音**：发件人/域名/关键词黑名单命中 → `skipped_noise`，不调用 LLM，不计入明细。
4. **L2 隐私整封拦截**：账号接管级高危组合词与金融/敏感词命中 → `skipped_privacy`，正文直接丢弃；主题中 4–8 位连续数字替换 `[CODE]`，金额替换 `[AMOUNT]`。
5. **L3 实体脱敏**：单封维护局部实体映射，多次出现替换为同一编号（`[PHONE_1]`、`[ID_1]`、`[CARD_1]`、`[SECRET_1]` 等）。
6. **正文预算**：清洗脱敏后超过 3000 字符时保留前 2500 + 末尾 500 字符。

### 3.3 模块三：Stage 1 — 单封结构化提取

#### F3.1 数据模型（`models.LLMResult`）

```python
class LLMResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    category: Literal["action_required", "important", "info"]
    action_needed: StrictBool
    summary_points: list[str]        # 1..3
    action_item: str | None = None
    deadline: str | None = None
```

校验规则：

* `summary_points` 1–3 条，每条非空且 ≤300 字符；`action_required` / `important` 提炼 2–3 条，`info` 恰好 1 条核心结论；**严禁复述邮件标题**，必须给出实质事实、金额、结果或背景。
* `category == "action_required"` 当且仅当 `action_needed is True`；`action_item` 在 `action_needed=True` 时必填且非空，否则必须为 `None`。
* `deadline` 为邮件明确提到的截止日期/时间，无则 `null`。
* 保留 `extra="forbid"`、`strict=True`、`str_strip_whitespace=True`。

#### F3.2 调用约定

* `response_format={"type": "json_object"}`；不可信正文以 `<UNTRUSTED_EMAIL_BODY>` 包裹隔离；JSON 提取顺序为整段解析 → 围栏代码块 → 平衡大括号扫描。
* Pydantic 校验失败或 JSON 解析失败时，把 assistant 原文与纠正指令追加到上下文重发；`429` / `5xx` / transport 错误指数退避，单封最多 3 次。
* 主模型重试耗尽后回退 `OPENAI_MODEL_FALLBACK`；单轮内仍全部失败则标记 `status='failed'` 并记录 `retry_count`（首次为 `1`，跨轮重试失败递增；达到 `MAILBRIEF_LLM_RETRY_ROUNDS` 默认 3 次后转为 `status='permanently_failed'` 不再重试，并在本轮 TG 简报附带一次“已达重试上限、不再自动重试”的额外提醒），不阻塞整批。
* 风暴折叠：非 `Re:` / `回复:` 的同 `(from_addr, 标准化 subject)` 组只取最新一封提取，其余复用结果，并在最后一个 `summary_point` 追加 `（同主题共 N 封）`。若该组 Stage 1 失败，组内成员同步标记 `failed`（共享重试逻辑），TG 简报仅展示 1 条折叠代表项，避免刷屏。

### 3.4 模块四：Stage 2 — 批量全局汇总

#### F4.1 输入契约（`llm.BatchItemSummary`）

```python
@dataclass(frozen=True)
class BatchItemSummary:
    category: str
    from_name: str
    from_addr: str
    subject: str          # 已脱敏主题
    local_time: str       # "HH:MM"，display_timezone
    summary_points: tuple[str, ...]
    action_item: str | None
    deadline: str | None
```

* 仅当本轮 `summarized > 0` 时调用一次 `synthesize_batch`；输入为代表邮件（折叠成员不进 items），`local_time` 用 `settings.display_timezone` 格式化。
* `synthesize_batch` 的 user content **只能是 items 的 JSON**（发件人、主题、本地时间、要点、行动、截止），外层以 `<UNTRUSTED_EMAIL_METADATA>` 包裹；**绝不含任何邮件正文**。
* 空 `items` 抛 `ValueError`；调用失败抛 `LLMError`，由 pipeline 决定降级。主备模型回退同样适用。

#### F4.2 输出契约（`models.BatchOverview` / `models.ActionChecklistItem`）

```python
class ActionChecklistItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    task: str                        # 1..300
    deadline: str | None = None
    ref: str = ""                    # 来源主题/标识，0..200

class BatchOverview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    overview: str                    # 1..800，1–3 句
    action_items: list[ActionChecklistItem] = []   # 最多 30
```

#### F4.3 确定性本地降级

Stage 2 任意异常（`LLMError`、解析/校验失败、超时）时：`logger.warning` 只记录原因/类型，不记录邮件内容；置 `RunStats.batch_overview_fallback = True`；概览与待办改为本地拼装：

* 概览：`本轮共 {total} 封新邮件：待办 {a} 封、重要 {i} 封、一般资讯 {n} 封`，再按非零追加 `，隐私跳过 {p} 封` / `，待重试 {f} 封` / `，噪音过滤 {noise} 封`，以 `。` 结尾。
* 待办：取 Stage 1 `action_required` 且 `action_item` 非空的条目，生成 `ActionChecklistItem(task=action_item, deadline=deadline, ref=subject)`，按 `(task, deadline)` 去重，最多 30 条。

#### F4.4 无 summarized 轮次

`stats.summarized == 0` 时不调用任何 LLM，概览确定性生成：

* 无新邮件且无源错误：`本轮没有新邮件。`
* 纯噪音（`noise>0` 且 `privacy==failed==0`）：`本轮无重点新邮件，已过滤 {noise} 封噪音邮件。`
* 其他：`本轮无重点新邮件`，按非零追加 `，隐私跳过 {p} 封` / `，待重试 {f} 封` / `，噪音过滤 {noise} 封`，以 `。` 结尾。

### 3.5 模块五：分级详略模板（`briefing.py`）

固定 10 段顺序（每块之间空行）：

1. `📬 <b>MailBrief 智能简报</b>`
2. `⚠️ <b>同步源异常</b>`（有 `source_errors` 时）
3. `🧭 <b>本轮概览</b>`（`overview` 非空时；正文 `html.escape`）
4. `✅ <b>待办清单</b>`（`action_items` 非空时；每条 `• task`，有 deadline 时 ` ⏰ deadline`）
5. `🔴 待办 / 需回复`：每条 **主题**、`发件人 <邮箱> · 来源 · HH:MM`、2–3 条 `• 要点`、可选 `👉 行动: ...` / `⏰ 截止: ...`、附件/截断标注
6. `🟡 重要通知`：同上（2–3 条要点，无行动行）
7. `🔵 一般资讯`：1 条 `• 核心结论`
8. `🔒 隐私保护已跳过`：脱敏主题 + 脱敏发件人 `· 来源 · HH:MM`
9. `⏳ 待总结邮件（下次定时重试）`：主题 + 发件人 `· 来源 · HH:MM` + `原因: {具体报错}`（同主题折叠组仅展示 1 条代表项，不刷屏；若某封邮件在本轮连续失败达到 `MAILBRIEF_LLM_RETRY_ROUNDS`（3 轮）转为 `permanently_failed`，需追加额外提醒「已连续失败 3 轮，后续不再自动重试，请前往原邮箱查看」，后续轮次不再重复展示）
10. `📊 总数 ...` 统计栏（其中失败计数文案弱化为 `· 待重试 {n}`）

约束：

* 所有动态字段 `html.escape(..., quote=True)`。
* `HH:MM` 由 `datetime.fromtimestamp(ts, ZoneInfo(draft.display_timezone)).strftime("%H:%M")` 生成；`item_text(item, tz)` 可单测。
* `display_timezone` 默认 `Asia/Shanghai`，由 pipeline 从 `MAILBRIEF_DISPLAY_TIMEZONE` 注入 `BriefingDraft.display_timezone`。
* 保留 `split_html_balanced(text, 3500)`；每个 chunk ≤3500（字符与 UTF-16 单位）、非空、标签平衡；`render_chunks` 的分块顺序与 `render_html` 一致。
* Telegram `400` 解析错误降级纯文本重推。

### 3.6 模块六：存储与提交

* `emails.ai_summary` 存 Stage 1 结果的紧凑 JSON：`{"summary_points":[...],"action_item":...,"deadline":...}`，由 `storage.serialize_ai_summary(summary_points, action_item, deadline)` 生成；无要点返回 `None`。**绝不写正文**。
* 表结构不变：`ai_summary` 仍是 TEXT 列，v2 的纯文本摘要可被 v3 原样读出，历史库无需迁移。
* 推送全部分段 `200 OK` 后，同一事务内：`INSERT briefings`、新邮件批量 `INSERT OR IGNORE emails`（含 `source_item_id` 与 `retry_count`）、跨轮重试邮件 `UPDATE emails`（成功则置 `summarized` 并写入 `category` / `ai_summary` / `briefing_id`；仍失败则 `retry_count += 1`，达到 `MAILBRIEF_LLM_RETRY_ROUNDS` 时置 `permanently_failed`；回源已删除的邮件同步置 `permanently_failed`）、推进“成功且未被上限截断”的源游标。
* 提交失败时游标不推进，`RunStats.commit_error` 记录原因，`JobResult.status='commit_failed'`，CLI 退出码 5，下一轮按 `message_id` 去重重试。
* `RunStats` 字段：`committed`、`commit_error`、`delivered`、`delivery_error`、`source_errors`、`alert_suppressed`、`batch_overview_fallback`。

### 3.7 调度、告警与幂等

* cron 行必须为 `0 2,6,10,14 * * *`（VPS UTC），注释说明它等于北京 10/14/18/22 点；旧 `*/30 23,0-15 * * *` 调度必须移除。
* 无新邮件且无源错误时，推送「本轮没有新邮件。」，投递成功后在同一事务内写入简报记录和源游标。手动 `/mail` 触发时以该简报作为回复。
* 纯噪音轮次（`total>0`、`summarized=privacy=failed=0`、`noise>0`）正常投递并提交，概览显示过滤数量。
* `source_errors` 或 `failed>0` 时每轮立即提醒：`MAILBRIEF_ALERT_COOLDOWN_SECONDS=0` 关闭同指纹冷却；`failed` 走简报待重试区，并在下次定时（cron）或手动 `/mail` 触发总结时自动顺带重试。
* 所有入口共享 `$MAILBRIEF_STATE_DIR/mailbrief.lock` 的 `fcntl.flock`，防 cron 与 `/mail` 重入。
* `briefings.id` 形如 `YYYYMMDD_HHMMSS_<4位随机hex>`，防连按撞主键。

---

## 4. 本地数据模型（`$MAILBRIEF_STATE_DIR/mailbrief.db`）

设置 `MAILBRIEF_STATE_DIR` 时，`MAILBRIEF_DATA_DIR`、`MAILBRIEF_DB_PATH`、`OUTLOOK_TOKEN_PATH`、`MAILBRIEF_LOCK_PATH` 默认全部落在该目录；SQLite 启用 `WAL`，不存正文。

```sql
CREATE TABLE sync_cursors (
    account TEXT PRIMARY KEY,                   -- 'outlook' | 'gmail' | 'qq'
    protocol TEXT NOT NULL,                     -- 'graph_delta' | 'imap_uid'
    cursor_value TEXT,                          -- Graph {"inbox","junk"} JSON；IMAP last_uid
    uidvalidity TEXT,
    last_sync_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE emails (
    id TEXT PRIMARY KEY,
    message_id TEXT UNIQUE NOT NULL,
    source_account TEXT NOT NULL,
    source_item_id TEXT,                        -- Graph message id 或 IMAP UID（仅定位用，不存正文）
    from_addr TEXT NOT NULL,
    from_name TEXT,
    subject TEXT,
    has_attachments INTEGER NOT NULL DEFAULT 0,
    attachment_names TEXT,
    received_at INTEGER NOT NULL,
    status TEXT NOT NULL,                       -- summarized | skipped_privacy | skipped_noise | failed | permanently_failed
    retry_count INTEGER NOT NULL DEFAULT 0,     -- 跨轮重试次数（达到上限转为 permanently_failed）
    category TEXT,                              -- action_required | important | info | privacy | noise
    ai_summary TEXT,                            -- v3: 要点/行动/截止紧凑 JSON；兼容 v2 纯文本
    briefing_id TEXT,
    processed_at INTEGER NOT NULL
);

CREATE INDEX idx_emails_briefing ON emails(briefing_id);
CREATE INDEX idx_emails_received ON emails(received_at DESC);
CREATE INDEX idx_emails_retry ON emails(status, retry_count);

CREATE TABLE briefings (
    id TEXT PRIMARY KEY,
    trigger_type TEXT NOT NULL,                 -- cron | manual
    total_count INTEGER NOT NULL,
    summarized_count INTEGER NOT NULL,
    privacy_skipped_count INTEGER NOT NULL,
    noise_skipped_count INTEGER NOT NULL,
    failed_count INTEGER NOT NULL DEFAULT 0,
    content_text TEXT NOT NULL,
    push_channel TEXT NOT NULL,
    push_status TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE TABLE runtime_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
```

---

## 5. 非功能性需求与安全约束

| 维度 | 指标与硬性要求 |
| --- | --- |
| **VPS 内存开销** | 定时模式常驻 0MB、峰值 <80MB；常驻 Bot <35MB；IMAP 严禁下载附件二进制。 |
| **隐私与凭证** | 邮件正文零落盘；Stage 2 输入不含正文；`outlook_token.json` 权限 `0600` 且原子替换；所有密码、授权码、API Key 仅经 `deploy/.env`（`0600`）注入，严禁入库。 |
| **可用性与幂等** | 单源故障不影响其余源；Stage 2 失败本地降级仍推送；前置 `message_id` 去重防重跑重复计费；HTML 转义 + 纯文本降级防 `400` 死循环。 |
| **可观测性** | 日志只记录计数、源状态与错误类型；不打印正文、密钥或 token。 |
| **成本** | 零邮件边缘服务付费依赖；LLM 月费目标 ≤5 元人民币（4 次/日 + 批内一次汇总）。 |

---

## 6. 部署、迁移与 VPS 验收

### 6.1 状态目录

`MAILBRIEF_STATE_DIR` 是唯一可写状态目录，默认 `~/.local/state/mailbrief`（安装器创建，mode 700），包含：

* `mailbrief.db`（元数据/摘要/游标）
* `outlook_token.json`（msal 缓存，0600）
* `mailbrief.lock`（cron 与 bot 共享的 flock）

cron 与 systemd 都强制 `MAILBRIEF_STATE_DIR` 与 `MAILBRIEF_LOCK_PATH` 指向该目录，不依赖 `/tmp` 锁。

### 6.2 VPS 迁移（`azureuser@100.64.0.35:/home/azureuser/MailBrief`）

1. 部署前把现网 `vps/data/mailbrief.db*` 与 `outlook_token.json` 迁移到 `~/.local/state/mailbrief/`：目录 `0700`，文件 `0600`，属主为运行用户；保留历史游标与 Outlook refresh token。
2. `rsync` 同步仓库，排除 `deploy/.env`、`vps/.venv`、`vps/data`、`.git`、`__pycache__`、`.pytest_cache`；清理 VPS 上残留的 v1 废弃目录/文件。
3. 执行 `bash deploy/install-vps.sh --install-cron`，更新 `vps/.venv` 与 crontab；无免密 sudo 时不强行安装 `mailbrief-bot.service`。
4. 严禁读取/打印/覆盖本地或 VPS 的 `deploy/.env`。

### 6.3 安装器

`deploy/install-vps.sh` 支持 `--dry-run`、`--install-cron`、`--install-bot`，替换 `@ROOT@`、`@STATE_DIR@`、`@USER@`；使用 `uv sync --frozen` 构建 `vps/.venv`。

### 6.4 关键环境变量

| 变量 | 默认/说明 |
| --- | --- |
| `MAILBRIEF_STATE_DIR` | 状态目录；驱动 db/token/lock 默认路径 |
| `MAILBRIEF_MAX_EMAILS_PER_RUN` | **100**；单次新邮件上限 |
| `MAILBRIEF_ALERT_COOLDOWN_SECONDS` | **0**；`0 = 每轮有错立即提醒` |
| `MAILBRIEF_DISPLAY_TIMEZONE` | **Asia/Shanghai**；简报 `HH:MM` 时区，非法值抛 `ConfigError` |
| `MAILBRIEF_LLM_CONCURRENCY` | 5；Stage 1 并发 |
| `MAILBRIEF_LLM_MAX_ATTEMPTS` | 3；单轮内单封重试 |
| `MAILBRIEF_LLM_RETRY_ROUNDS` | 3；跨轮最大重试次数（达上限标记 `permanently_failed`） |
| `MAILBRIEF_LLM_BACKOFF_BASE` | 0.5；指数退避基数 |
| `OUTLOOK_CLIENT_ID` / `OUTLOOK_AUTHORITY` | Outlook Graph 授权 |
| `GMAIL_IMAP_*` / `QQ_IMAP_*` | 两个 IMAP 源（至少配置一个源） |

### 6.5 CLI 退出码

| 退出码 | 语义 |
| --- | --- |
| 0 | 成功（简报已投递并提交，或重复源告警处于冷却期） |
| 2 | 配置 / 规则 / LLM 错误 |
| 3 | 另一个运行持有锁 |
| 4 | Telegram 投递失败，未提交 |
| 5 | 投递成功但本地 SQLite 提交失败（`commit_failed`），游标未推进 |

### 6.6 验收命令

```bash
bash -n deploy/install-vps.sh deploy/mailbrief.cron scripts/phase0_check.sh \
  scripts/soak_test.sh scripts/load_env.sh

scripts/phase0_check.sh --offline      # FAIL=0, SKIP=0
scripts/soak_test.sh 3 5               # leak_hits=0，每轮恰有一条 briefing
cd vps && uv run --frozen pytest -q
cd vps && uv run --frozen python tests/zero_body_scan.py --skip-temp   # leak_hits=0

# VPS 非破坏性验证
crontab -l                             # 含 0 2,6,10,14 * * *
cd ~/MailBrief/vps && uv run --frozen pytest -q
~/MailBrief/scripts/phase0_check.sh --offline
. ~/MailBrief/scripts/load_env.sh ~/MailBrief/deploy/.env
cd ~/MailBrief/vps && uv run --frozen python -m mailbrief.cli --once --dry-run --trigger cron
```

验收要求：`phase0_check.sh --offline` 为 `FAIL=0 SKIP=0`；soak 的 `leak_hits=0` 且每轮恰有一条 briefing；`zero_body_scan.py` 输出 `leak_hits=0`；VPS 上游标与 token 迁移后 `--dry-run` 不推进游标、不发送消息。

---

## 7. v2.0 → v3.0 变更清单

| 项目 | v2.0 | v3.0 |
| --- | --- | --- |
| 调度 | 每 30 分钟（07:00–23:30 北京） | 每日 4 次，`0 2,6,10,14 * * *` UTC |
| 单轮上限 | 50 | 100 |
| 告警冷却 | 21600 秒 | 0（每轮有错立即提醒） |
| 纯噪音轮次 | 静默 | 必须推送概览与统计 |
| LLM | 单阶段单封摘要 | Stage 1 单封 + Stage 2 `synthesize_batch` |
| 渲染 | 7 段 | 10 段（概览、待办清单、分级要点） |
| 时区 | 系统本地时间 | `MAILBRIEF_DISPLAY_TIMEZONE`（默认 Asia/Shanghai） |
| 摘要存储 | 纯文本 | 紧凑 JSON，兼容旧库 |
| Stage 2 失败 | 不存在 | 本地确定性降级，不阻塞推送 |
