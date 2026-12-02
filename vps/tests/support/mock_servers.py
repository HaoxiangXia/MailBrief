"""Local HTTP doubles for an OpenAI-compatible LLM and the Telegram Bot API.

Both run on 127.0.0.1 with an ephemeral port, use stdlib http.server, and keep
all state in process memory. They cover the LLM retry/schema fixtures and the
Telegram HTML/plain fallback paths of the v2 pull pipeline.
"""

from __future__ import annotations

import copy
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit


class _QuietHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args: Any) -> None:  # no noisy test output
        return

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except BrokenPipeError:
            pass

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def do_GET(self) -> None:  # noqa: N802 - stdlib API
        self.server.owner.handle_get(self)  # type: ignore[attr-defined]

    def do_POST(self) -> None:  # noqa: N802 - stdlib API
        self.server.owner.handle_post(self)  # type: ignore[attr-defined]


class _Server:
    def __init__(self) -> None:
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
        self._httpd.daemon_threads = True
        self._httpd.owner = self  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)

    def handle_get(self, _handler: _QuietHandler) -> None:
        _handler._send(404, {"ok": False, "error": "not found"})

    def handle_post(self, _handler: _QuietHandler) -> None:
        _handler._send(404, {"ok": False, "error": "not found"})


class MockLLM(_Server):
    """OpenAI-compatible chat-completions double with retry/schema fixtures."""

    _SUBJECT_RE = re.compile(r"^Subject: (.*)$", re.MULTILINE)
    _METADATA_RE = re.compile(
        r"<UNTRUSTED_EMAIL_METADATA>\s*(.*?)\s*</UNTRUSTED_EMAIL_METADATA>",
        re.DOTALL,
    )

    def __init__(
        self,
        token: str = "test-llm-key",
        delay: float = 0.03,
        summary_builder: Callable[[str], dict[str, Any]] | None = None,
    ):
        super().__init__()
        self.token = token
        self.delay = delay
        self.summary_builder = summary_builder
        self._lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self.calls_by_subject: dict[str, int] = {}
        self.batch_calls = 0
        self.in_flight = 0
        self.max_in_flight = 0

    def _auth_ok(self, handler: _QuietHandler) -> bool:
        return handler.headers.get("Authorization") == f"Bearer {self.token}"

    def handle_get(self, handler: _QuietHandler) -> None:
        handler._send(404, {"ok": False})

    def handle_post(self, handler: _QuietHandler) -> None:
        parsed = urlsplit(handler.path)
        if parsed.path not in ("/v1/chat/completions", "/chat/completions"):
            handler._send(404, {"ok": False})
            return
        if not self._auth_ok(handler):
            handler._send(401, {"ok": False, "error": "unauthorized"})
            return
        payload = handler._read_json()
        messages = payload.get("messages") or []
        user = ""
        if isinstance(messages, list) and len(messages) >= 2:
            user = str(messages[1].get("content", ""))
        is_batch = "<UNTRUSTED_EMAIL_METADATA>" in user
        match = None if is_batch else self._SUBJECT_RE.search(user)
        subject = match.group(1).strip() if match else ""
        with self._lock:
            self.requests.append(copy.deepcopy(payload))
            if is_batch:
                self.batch_calls += 1
                count = 0
            else:
                count = self.calls_by_subject.get(subject, 0) + 1
                self.calls_by_subject[subject] = count
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.delay:
                time.sleep(self.delay)
            if is_batch:
                return self._completion(
                    handler,
                    json.dumps(self._batch_overview(user), ensure_ascii=False),
                )
            if "Always malformed JSON" in subject:
                return self._completion(
                    handler,
                    '{"category":"nonsense","summary_points":[],"action_needed":"yes"}',
                )
            if "Malformed JSON test" in subject and count == 1:
                return self._completion(
                    handler,
                    '{"category":"info","summary_points":',
                )
            if "Retry 429 test" in subject and count == 1:
                handler._send(429, {"error": {"message": "rate limited"}})
                return
            category = "info"
            if subject.startswith("Re:") or subject.startswith("回复"):
                category = "action_required"
            elif "[ALERT]" in subject:
                category = "important"
            summary = f"Mock summary: {subject[:100]}"
            if category == "action_required":
                result = {
                    "category": "action_required",
                    "action_needed": True,
                    "summary_points": [
                        summary,
                        f"Mock requested action: {subject[:100]}",
                    ],
                    "action_item": f"Reply to the sender about: {subject[:80]}",
                    "deadline": None,
                }
            elif category == "important":
                result = {
                    "category": "important",
                    "action_needed": False,
                    "summary_points": [
                        summary,
                        f"Mock consequence: {subject[:100]}",
                    ],
                    "action_item": None,
                    "deadline": None,
                }
            else:
                result = {
                    "category": "info",
                    "action_needed": False,
                    "summary_points": [summary],
                    "action_item": None,
                    "deadline": None,
                }
            if self.summary_builder is not None:
                result = dict(self.summary_builder(subject))
            return self._completion(handler, json.dumps(result, ensure_ascii=False))
        finally:
            with self._lock:
                self.in_flight -= 1

    def _completion(self, handler: _QuietHandler, content: str) -> None:
        handler._send(
            200,
            {
                "choices": [
                    {"message": {"role": "assistant", "content": content}}
                ]
            },
        )

    @classmethod
    def _batch_items(cls, user: str) -> list[dict[str, Any]]:
        match = cls._METADATA_RE.search(user)
        if match is None:
            return []
        try:
            data = json.loads(match.group(1))
        except ValueError:
            return []
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict)]

    @classmethod
    def _batch_overview(cls, user: str) -> dict[str, Any]:
        items = cls._batch_items(user)
        seen: set[tuple[str, str | None]] = set()
        action_items: list[dict[str, Any]] = []
        for item in items:
            action = item.get("action_item")
            if not isinstance(action, str) or not action:
                continue
            deadline = item.get("deadline")
            if not isinstance(deadline, str):
                deadline = None
            key = (action, deadline)
            if key in seen:
                continue
            seen.add(key)
            subject = item.get("subject")
            action_items.append(
                {
                    "task": action[:300],
                    "deadline": deadline,
                    "ref": subject[:200] if isinstance(subject, str) else "",
                }
            )
        return {
            "overview": f"本轮汇总 {len(items)} 封邮件，共 {len(action_items)} 项待办。",
            "action_items": action_items[:30],
        }

    @property
    def request_count(self) -> int:
        with self._lock:
            return len(self.requests)

    def subject_calls(self, needle: str) -> int:
        with self._lock:
            return sum(count for subject, count in self.calls_by_subject.items() if needle in subject)

    def request_for_subject(self, needle: str) -> dict[str, Any] | None:
        with self._lock:
            for payload in self.requests:
                messages = payload.get("messages") or []
                user = str(messages[1].get("content", "")) if len(messages) >= 2 else ""
                if needle in user:
                    return copy.deepcopy(payload)
        return None

    def all_user_contents(self) -> list[str]:
        with self._lock:
            result = []
            for payload in self.requests:
                messages = payload.get("messages") or []
                if len(messages) >= 2:
                    result.append(str(messages[1].get("content", "")))
            return result

    @property
    def batch_request_count(self) -> int:
        with self._lock:
            return self.batch_calls

    def request_for_batch(self) -> dict[str, Any] | None:
        with self._lock:
            for payload in self.requests:
                messages = payload.get("messages") or []
                user = str(messages[1].get("content", "")) if len(messages) >= 2 else ""
                if "<UNTRUSTED_EMAIL_METADATA>" in user:
                    return copy.deepcopy(payload)
        return None

    def batch_user_contents(self) -> list[str]:
        with self._lock:
            result = []
            for payload in self.requests:
                messages = payload.get("messages") or []
                user = str(messages[1].get("content", "")) if len(messages) >= 2 else ""
                if "<UNTRUSTED_EMAIL_METADATA>" in user:
                    result.append(user)
            return result


class MockTelegramAPI(_Server):
    """Minimal Bot API double: sendMessage plus getUpdates.

    Fault injection is explicit: `fail_first_400` rejects the first
    sendMessage with HTTP 400 (to exercise the plain-text fallback exactly
    once), `fail_status` rejects every sendMessage with that status.
    """

    def __init__(
        self,
        token: str = "test-bot-token",
        *,
        fail_first_400: bool = False,
        fail_status: int | None = None,
        delay: float = 0.0,
    ):
        super().__init__()
        self.token = token
        self.fail_first_400 = fail_first_400
        self.fail_status = fail_status
        self.delay = delay
        self._lock = threading.Lock()
        self.calls: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []
        self._failed_400_once = False
        self._message_id = 0

    def _token_and_method(self, path: str) -> tuple[str, str] | None:
        parts = path.strip("/").split("/")
        if len(parts) != 2 or not parts[0].startswith("bot"):
            return None
        return parts[0][3:], parts[1]

    def _record(self, payload: dict[str, Any], status: int) -> None:
        with self._lock:
            self.calls.append({"payload": copy.deepcopy(payload), "status": status})

    def handle_get(self, handler: _QuietHandler) -> None:
        parsed = urlsplit(handler.path)
        target = self._token_and_method(parsed.path)
        if target is None:
            handler._send(404, {"ok": False})
            return
        token, method = target
        if token != self.token:
            handler._send(401, {"ok": False, "error": "unauthorized"})
            return
        if method != "getUpdates":
            handler._send(404, {"ok": False})
            return
        query = parse_qs(parsed.query)
        try:
            offset = int(query.get("offset", ["0"])[0])
        except ValueError:
            offset = 0
        with self._lock:
            result = [
                copy.deepcopy(update)
                for update in self.updates
                if int(update.get("update_id", 0)) >= offset
            ]
        handler._send(200, {"ok": True, "result": result})

    def handle_post(self, handler: _QuietHandler) -> None:
        parsed = urlsplit(handler.path)
        target = self._token_and_method(parsed.path)
        if target is None:
            handler._send(404, {"ok": False})
            return
        token, method = target
        if token != self.token:
            handler._send(401, {"ok": False, "error": "unauthorized"})
            return
        if method == "getUpdates":
            payload = handler._read_json()
            try:
                offset = int(payload.get("offset", 0))
            except (TypeError, ValueError):
                offset = 0
            with self._lock:
                result = [
                    copy.deepcopy(update)
                    for update in self.updates
                    if int(update.get("update_id", 0)) >= offset
                ]
            handler._send(200, {"ok": True, "result": result})
            return
        if method != "sendMessage":
            handler._send(404, {"ok": False})
            return
        payload = handler._read_json()
        if self.delay:
            time.sleep(self.delay)
        with self._lock:
            if self.fail_status is not None:
                status = self.fail_status
            elif self.fail_first_400 and not self._failed_400_once:
                self._failed_400_once = True
                status = 400
            else:
                status = 200
            self._message_id += 1
            message_id = self._message_id
        self._record(payload, status)
        if status == 200:
            handler._send(200, {"ok": True, "result": {"message_id": message_id}})
        else:
            handler._send(
                status,
                {
                    "ok": False,
                    "error_code": status,
                    "description": "Bad Request: can't parse entities" if status == 400 else f"mock telegram error {status}",
                },
            )

    def push_update(self, update: dict[str, Any]) -> None:
        with self._lock:
            self.updates.append(copy.deepcopy(update))

    @property
    def call_count(self) -> int:
        with self._lock:
            return len(self.calls)

    @property
    def texts(self) -> list[str]:
        with self._lock:
            return [str(call["payload"].get("text", "")) for call in self.calls]

    @property
    def statuses(self) -> list[int]:
        with self._lock:
            return [int(call["status"]) for call in self.calls]
