"""Minimal long-poll Telegram bot and optional bearer-authenticated trigger.

Commands:
- `/mail` runs the same locked push job as cron, once;
- `/last` sends the latest locally committed briefing (HTML chunks, with the
  Telegram 400 plain-text fallback inherited from `send_chunks`).

No Telegram framework is used: one `httpx.AsyncClient` for `getUpdates` and
`sendMessage`, plus a tiny asyncio HTTP server for shortcut apps. Imports of
the heavy pipeline modules are lazy so an idle bot's import baseline stays
small. The bot never logs or echoes message bodies.
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import sys
from dataclasses import replace
from http import HTTPStatus

from .config import ConfigError, Settings
from .telegram import TelegramClient, TelegramError

logger = logging.getLogger(__name__)

_ALLOWED_HTTP_PATH = "/trigger"


class Bot:
    def __init__(self, settings: Settings, telegram: TelegramClient | None = None):
        if not settings.telegram_configured():
            raise ConfigError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set")
        self.settings = settings
        self._telegram = telegram or TelegramClient(settings)
        self._owns_telegram = telegram is None
        self._offset = 0
        self._closed = False

    async def close(self) -> None:
        self._closed = True
        if self._owns_telegram:
            await self._telegram.close()

    async def _reply(self, chat_id: int | str, text: str) -> None:
        try:
            await self._telegram.send_plain(text, chat_id=chat_id)
        except TelegramError as exc:
            logger.warning("bot: reply failed status=%s", exc.status)

    async def handle_update(self, update: dict) -> bool:
        message = update.get("message")
        if not isinstance(message, dict):
            return False
        chat = message.get("chat")
        if not isinstance(chat, dict):
            return False
        chat_id = chat.get("id")
        if chat_id is None or str(chat_id) != str(self.settings.telegram_chat_id):
            return False
        text = str(message.get("text") or "").strip()
        if not text:
            return False
        command = text.split()[0].split("@", 1)[0].lower()
        try:
            if command == "/mail":
                await self._handle_mail(chat_id)
                return True
            if command == "/last":
                await self._handle_last(chat_id)
                return True
        except Exception as exc:  # one bad command must not kill the poll loop
            logger.warning(
                "bot: command %s failed: %s", command, type(exc).__name__
            )
            try:
                await self._reply(chat_id, "⚠️ 命令执行失败，请稍后重试")
            except Exception:
                pass
            return True
        return False

    async def _handle_mail(self, chat_id: int | str) -> None:
        # Lazy import keeps `import mailbrief.bot` light.
        from .push import run_once
        from .rules_engine import RuleLoadError

        try:
            result = await run_once(self.settings, trigger_type="manual")
        except (ConfigError, RuleLoadError) as exc:
            await self._reply(chat_id, f"⚠️ 配置错误：{exc}")
            return
        except Exception as exc:  # keep the bot process alive
            logger.warning("bot: /mail failed: %s", type(exc).__name__)
            await self._reply(chat_id, f"❌ 运行失败：{type(exc).__name__}")
            return

        stats = result.stats
        if result.status == "locked":
            await self._reply(chat_id, "⏳ 已有任务正在运行，请稍后再试")
            return
        if result.status == "delivery_failed":
            await self._reply(chat_id, f"❌ 推送失败：{result.error or 'unknown'}")
            return
        if result.status == "commit_failed":
            await self._reply(
                chat_id, f"⚠️ 已推送但本地提交失败：{result.error or 'unknown'}"
            )
            return
        if stats is None or (stats.total == 0 and not stats.source_errors):
            await self._reply(chat_id, "📭 暂无待处理邮件")
            return
        if stats.alert_suppressed:
            await self._reply(chat_id, "ℹ️ 同类同步异常仍在冷却期内，未重复推送")
            return
        if stats.total == 0 and stats.source_errors:
            await self._reply(
                chat_id,
                "⚠️ 同步源异常，已推送告警简报："
                + "；".join(stats.source_errors),
            )
            return
        await self._reply(
            chat_id,
            "✅ 简报已推送："
            f"总数 {stats.total} · 总结 {stats.summarized} · "
            f"隐私 {stats.privacy} · 噪音 {stats.noise}",
        )

    async def _handle_last(self, chat_id: int | str) -> None:
        if not self.settings.db_path.exists():
            await self._reply(chat_id, "📭 暂无历史简报")
            return
        try:
            from .storage import Storage

            with Storage(self.settings.db_path) as storage:
                latest = storage.latest_briefing()
        except Exception as exc:
            logger.warning("bot: local briefing read failed: %s", type(exc).__name__)
            await self._reply(chat_id, "⚠️ 读取简报失败")
            return
        content = latest.content_text if latest else None
        if not content:
            await self._reply(chat_id, "📭 暂无历史简报")
            return
        from .briefing import CHUNK_LIMIT, split_html_balanced

        try:
            await self._telegram.send_chunks(
                split_html_balanced(content, CHUNK_LIMIT), chat_id=chat_id
            )
        except TelegramError as exc:
            await self._reply(chat_id, f"❌ 发送失败：{exc.reason}")

    async def poll_once(self) -> int:
        updates = await self._telegram.get_updates(
            offset=self._offset, timeout=self.settings.telegram_poll_timeout
        )
        handled = 0
        for update in updates:
            try:
                self._offset = max(self._offset, int(update.get("update_id", 0)) + 1)
            except (TypeError, ValueError):
                continue
            if await self.handle_update(update):
                handled += 1
        return handled

    async def run(self) -> None:
        while not self._closed:
            try:
                await self.poll_once()
            except TelegramError as exc:
                logger.warning("bot: poll failed status=%s", exc.status)
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                raise


class HttpTrigger:
    """Optional one-route HTTP trigger (`POST /trigger`, Bearer token)."""

    def __init__(self, settings: Settings):
        if not settings.trigger_token:
            raise ConfigError("MAILBRIEF_TRIGGER_TOKEN is required for HTTP trigger")
        if settings.trigger_port <= 0:
            raise ConfigError("MAILBRIEF_TRIGGER_PORT must be positive")
        self.settings = settings
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._handle,
            host=self.settings.trigger_host,
            port=self.settings.trigger_port,
            limit=16384,
        )
        sockets = self._server.sockets or []
        for socket in sockets:
            logger.info("trigger: listening on %s", socket.getsockname()[:2])

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def serve_forever(self) -> None:
        if self._server is None:
            await self.start()
        assert self._server is not None
        async with self._server:
            await self._server.serve_forever()

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            try:
                head = await asyncio.wait_for(
                    reader.readuntil(b"\r\n\r\n"), timeout=10
                )
            except (asyncio.LimitOverrunError, asyncio.IncompleteReadError, TimeoutError):
                await self._respond(writer, 400, {"ok": False, "error": "bad request"})
                return
            lines = head.decode("latin-1").split("\r\n")
            request = lines[0].split() if lines else []
            method = request[0] if request else ""
            path = request[1].split("?", 1)[0] if len(request) > 1 else ""
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    key, value = line.split(":", 1)
                    headers[key.strip().lower()] = value.strip()
            if method != "POST" or path != _ALLOWED_HTTP_PATH:
                await self._respond(writer, 404, {"ok": False, "error": "not found"})
                return
            provided = headers.get("authorization", "")
            expected = f"Bearer {self.settings.trigger_token}"
            if not hmac.compare_digest(
                provided.encode("utf-8"), expected.encode("utf-8")
            ):
                await self._respond(writer, 401, {"ok": False, "error": "unauthorized"})
                return

            from .push import run_once

            result = await run_once(self.settings, trigger_type="manual")
            status = {
                "ok": 200,
                "locked": 409,
                "delivery_failed": 502,
                "commit_failed": 500,
            }.get(result.status, 500)
            await self._respond(writer, status, {"ok": result.status == "ok", **result.as_dict()})
        except Exception as exc:  # never leak a body/traceback to the caller
            logger.warning("trigger: request failed: %s", type(exc).__name__)
            try:
                await self._respond(writer, 500, {"ok": False, "error": "internal"})
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    @staticmethod
    async def _respond(
        writer: asyncio.StreamWriter, status: int, payload: dict
    ) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        reason = HTTPStatus(status).phrase
        writer.write(
            f"HTTP/1.1 {status} {reason}\r\n"
            "Content-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(data)}\r\n"
            "Connection: close\r\n\r\n".encode("ascii")
            + data
        )
        await writer.drain()


async def _serve(settings: Settings, *, http_only: bool, http_port: int) -> None:
    bot: Bot | None = None
    trigger: HttpTrigger | None = None
    tasks: list[asyncio.Task] = []
    if not http_only:
        bot = Bot(settings)
    if http_port > 0:
        trigger = HttpTrigger(settings)
        await trigger.start()
    if bot is not None:
        tasks.append(asyncio.create_task(bot.run(), name="telegram-poll"))
    if trigger is not None:
        tasks.append(asyncio.create_task(trigger.serve_forever(), name="http-trigger"))
    try:
        if tasks:
            await asyncio.gather(*tasks)
        else:
            raise ConfigError(
                "nothing to run: set Telegram credentials or MAILBRIEF_TRIGGER_PORT"
            )
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if bot is not None:
            await bot.close()
        if trigger is not None:
            await trigger.stop()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mailbrief-bot")
    parser.add_argument("--http-only", action="store_true", help="run only the HTTP trigger")
    parser.add_argument("--http-port", type=int, default=None, help="override trigger port")
    parser.add_argument("--http-host", default=None, help="override trigger host")
    parser.add_argument("--no-http", action="store_true", help="disable the HTTP trigger")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        settings = Settings.from_env()
        http_port = (
            0
            if args.no_http
            else (settings.trigger_port if args.http_port is None else args.http_port)
        )
        if http_port > 0 and not settings.trigger_token:
            raise ConfigError("--http-port requires MAILBRIEF_TRIGGER_TOKEN")
        settings = replace(settings, trigger_port=http_port)
        if args.http_host is not None:
            settings = replace(settings, trigger_host=args.http_host)
        if args.http_only and http_port <= 0:
            raise ConfigError("--http-only requires a trigger port")
        asyncio.run(_serve(settings, http_only=args.http_only, http_port=http_port))
        return 0
    except (ConfigError, TelegramError) as exc:
        print(f"mailbrief-bot: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
