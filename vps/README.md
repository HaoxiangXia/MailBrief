# MailBrief VPS 引擎（v3 主动拉取 + 两阶段 LLM）

纯 VPS 主动拉取架构：Outlook Graph、Gmail IMAP、QQ IMAP 三个源由本机直接增量拉取。
邮件正文只在进程内存中清洗、脱敏和总结，不写磁盘；本地 SQLite 只保存邮件元数据、
要点摘要与各源游标。规则中心为 `rules.yaml`，推送主通道为 Telegram。

## 架构

1. `sources/outlook_graph.py`：Graph Delta 双目录（Inbox + JunkEmail）拉取；Token 由
   `sources/outlook_auth.py` 通过 msal Device Code 获取并原子写回。
2. `sources/imap_client.py`：Gmail/QQ 只读 `EXAMINE`，`BODYSTRUCTURE` 定位正文 part，
   使用 `BODY.PEEK[<part>]<0.65536>` 真部分拉取，附件二进制不下载。
3. `pipeline.py`：唯一 `Pipeline`，`asyncio.gather` 并发多源拉取并按源推进游标；前置
   `message_id` 去重、本地规则/脱敏、Stage 1 逐封提取、Stage 2 批量汇总、模板渲染、
   Telegram 分段推送，全部分段返回 200 后在单个 SQLite 事务内提交。
4. **Stage 1**（`llm.summarize`）：逐封输出 `summary_points`（1–3 条要点，禁止复述标题）、
   `action_item`、`deadline`、`category` / `action_needed`，Pydantic `strict=True` 校验。
5. **Stage 2**（`llm.synthesize_batch`）：本轮存在 summarized 邮件时调用一次，输入仅
   发件人、脱敏主题、本地时间与 Stage 1 结果，**绝不含正文**；输出本轮概览与去重待办。
   失败时 pipeline 确定性本地降级（概览 + Stage 1 待办），不阻塞推送。
6. `briefing.py`：10 段分级详略模板（概览、待办清单、待办/重要/一般资讯、隐私、失败、
   统计），展示时间按 `display_timezone` 格式化。
7. `storage.py`：SQLite WAL，`emails` 表没有正文字段；`ai_summary` 存 Stage 1 紧凑 JSON，
   列类型 TEXT 向后兼容 v2 纯文本。
8. `bot.py`：常驻 Telegram Bot，提供 `/mail`、`/last` 与可选 HTTP 触发端点，和 cron
   共用同一把 `flock`。

## 调度与推送策略

- 每日 4 次：北京时间 10:00 / 14:00 / 18:00 / 22:00；VPS UTC 下 cron 为
  `0 2,6,10,14 * * *`。
- 单轮最多处理 `MAILBRIEF_MAX_EMAILS_PER_RUN=100` 封新邮件；被截断的源保持旧游标。
- 无新邮件且无源错误时，推送「本轮没有新邮件。」，投递成功后在同一事务内保存简报记录和源游标。`/mail` 触发时以该简报作为回复。
- 纯噪音轮次（有新邮件但全部被噪音规则过滤）仍推送概览与统计。
- `MAILBRIEF_ALERT_COOLDOWN_SECONDS=0`：源异常或解析失败每轮立即提醒，不做静默冷却。
- `MAILBRIEF_DISPLAY_TIMEZONE=Asia/Shanghai`：简报内 `HH:MM` 的统一时区。

## 安装

```bash
cd vps
uv sync --frozen

# 一次安装（dry-run 可先看渲染结果）
bash ../deploy/install-vps.sh --dry-run
# 以 root 安装 bot：状态目录按 SUDO_USER 的 home 计算，并以该用户为属主
sudo bash ../deploy/install-vps.sh --install-bot
# 以目标用户安装 cron：与上面的 bot 使用同一 state dir 与 lock
bash ../deploy/install-vps.sh --install-cron
```

以 `sudo` 运行 `--install-bot` 时，默认状态目录是
`<SUDO_USER 的 home>/.local/state/mailbrief`，不是 root 的 `$HOME`；安装器会以该用户
属主创建/修正目录，并在 root 执行 `uv sync` 后把 `vps/.venv` 交给该用户，保证 bot
可执行。显式 `MAILBRIEF_STATE_DIR` 必须是绝对路径，且不能是 `/` 或目标用户 home
本身。目录（mode 700）中只放 `mailbrief.db`、`outlook_token.json` 和
`mailbrief.lock`，并把 `@ROOT@`、`@STATE_DIR@`、`@USER@` 替换进 systemd/cron 模板。
部署前把 `deploy/env.example` 复制为 `deploy/.env`（`chmod 600`）并填入真实值；不要
提交该文件。

Outlook 首次授权：

```bash
cd vps
uv run --frozen mailbrief auth-outlook
```

## 运行

```bash
# 定时/手动一次（cron 与 /mail 都走这里）
uv run --frozen python -m mailbrief.cli --once --trigger manual

# 只拉取、处理，不投递也不提交
uv run --frozen python -m mailbrief.cli --once --dry-run

# 常驻 Bot：/mail、/last，以及 MAILBRIEF_TRIGGER_PORT 开启时的 POST /trigger
uv run --frozen python -m mailbrief.bot
```

cron 与 Bot 使用同一个 `deploy/.env`、同一个 `MAILBRIEF_STATE_DIR` 和同一个
`MAILBRIEF_LOCK_PATH`（默认 `$MAILBRIEF_STATE_DIR/mailbrief.lock`）。

## 环境变量

完整模板见 `deploy/env.example`。核心键：

- Telegram：`TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`、`TELEGRAM_POLL_TIMEOUT`。
- LLM：`OPENAI_BASE_URL`、`OPENAI_API_KEY`、`OPENAI_MODEL`、`OPENAI_MODEL_FALLBACK`。
- 状态：`MAILBRIEF_STATE_DIR` 同时承载 `mailbrief.db`、`outlook_token.json`、
  `mailbrief.lock`；可用 `MAILBRIEF_DATA_DIR`、`MAILBRIEF_DB_PATH`、
  `OUTLOOK_TOKEN_PATH`、`MAILBRIEF_LOCK_PATH` 单独覆盖。
- 拉取源：`OUTLOOK_CLIENT_ID` 或 `GMAIL_IMAP_USER/GMAIL_IMAP_PASSWORD` 或
  `QQ_IMAP_USER/QQ_IMAP_PASSWORD`；至少配置一个。
- 限额与告警：`MAILBRIEF_MAX_EMAILS_PER_RUN=100`、
  `MAILBRIEF_ALERT_COOLDOWN_SECONDS=0`。
- 展示：`MAILBRIEF_DISPLAY_TIMEZONE=Asia/Shanghai`（非法时区启动即报 `ConfigError`）。
- 触发：`MAILBRIEF_TRIGGER_TOKEN`、`MAILBRIEF_TRIGGER_PORT`、
  `MAILBRIEF_TRIGGER_HOST`。

## 验证

```bash
bash -n deploy/install-vps.sh deploy/mailbrief.cron scripts/phase0_check.sh \
  scripts/soak_test.sh scripts/load_env.sh

scripts/phase0_check.sh --offline      # FAIL=0, SKIP=0
scripts/soak_test.sh 3 5               # leak_hits=0，每轮恰有一条 briefing
cd vps && uv run --frozen pytest -q
cd vps && uv run --frozen python tests/zero_body_scan.py --skip-temp   # leak_hits=0
```

## 退出码

| 退出码 | 语义 |
| --- | --- |
| 0 | 成功（简报已投递并提交，或重复源告警处于冷却期） |
| 2 | 配置/规则/LLM 错误 |
| 3 | 另一个运行持有锁 |
| 4 | Telegram 投递失败，未提交 |
| 5 | 投递成功但本地 SQLite 提交失败（`commit_failed`），游标未推进 |

## 隐私与资源约束

- 邮件正文零落盘：`emails` 表无 `body_text` 列，日志只记录计数与源状态；
  Stage 2 输入仅元数据与 Stage 1 结果。
- 源邮箱只读：IMAP 使用 `EXAMINE`，不修改已读/未读状态；附件二进制不下载。
- `outlook_token.json` 权限 `0600`，临时文件 + `os.replace` 原子替换。
- 1GB VPS：定时进程常驻 0MB，Bot 常驻目标 <35MB；单次运行 100 封上限。
- Outlook 游标失效（`410 Gone`）时按最近时间窗口回补，无游标用
  `GONE_FALLBACK_SECONDS=86400`。

完整需求与契约见 `../docs/PRD_v3.md`。
