"""Local HTTP doubles for the Phase 1 Worker API and an OpenAI-compatible LLM.

Both run on 127.0.0.1 with an ephemeral port, use stdlib http.server, and keep
all state in process memory. They mirror the accepted Phase 1 `/ack` semantics
(body destruction, failed retry counting) and the F2.3 retry/schema cases.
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


class MockWorkerAPI(_Server):
    """Phase 1 Worker API subset with real state transitions."""

    def __init__(self, rows: list[dict[str, Any]], token: str = "test-api-token"):
        super().__init__()
        self.token = token
        self._lock = threading.Lock()
        self.emails: dict[str, dict[str, Any]] = {
            str(row["id"]): copy.deepcopy(row) for row in rows
        }
        self.original_bodies: dict[str, str | None] = {
            str(row["id"]): row.get("body_text") for row in rows
        }
        self.pending_calls: list[dict[str, Any]] = []
        self.ack_payloads: list[dict[str, Any]] = []
        self.briefings: list[dict[str, Any]] = []
        self.briefing_ids: set[str] = set()

    def _auth_ok(self, handler: _QuietHandler) -> bool:
        return handler.headers.get("Authorization") == f"Bearer {self.token}"

    def handle_get(self, handler: _QuietHandler) -> None:
        parsed = urlsplit(handler.path)
        if parsed.path == "/api/briefings/latest":
            if not self._auth_ok(handler):
                handler._send(401, {"ok": False, "error": "unauthorized"})
                return
            with self._lock:
                latest = copy.deepcopy(self.briefings[-1]) if self.briefings else None
            handler._send(200, {"briefing": latest})
            return
        if parsed.path != "/api/emails/pending":
            handler._send(404, {"ok": False, "error": "not found"})
            return
        if not self._auth_ok(handler):
            handler._send(401, {"ok": False, "error": "unauthorized"})
            return
        raw_limit = parse_qs(parsed.query).get("limit", ["50"])[0]
        try:
            limit = max(1, min(200, int(raw_limit)))
        except ValueError:
            limit = 50
        with self._lock:
            self.pending_calls.append(
                {
                    "query": parsed.query,
                    "authorization": handler.headers.get("Authorization"),
                }
            )
            rows = [
                copy.deepcopy(row)
                for row in sorted(self.emails.values(), key=lambda item: item["received_at"])
                if row["status"] in ("pending", "pending_privacy")
                and int(row.get("retry_count", 0)) < 3
            ][:limit]
        handler._send(200, {"count": len(rows), "emails": rows})

    def handle_post(self, handler: _QuietHandler) -> None:
        parsed = urlsplit(handler.path)
        if parsed.path != "/api/emails/ack":
            handler._send(404, {"ok": False, "error": "not found"})
            return
        if not self._auth_ok(handler):
            handler._send(401, {"ok": False, "error": "unauthorized"})
            return
        body = handler._read_json()
        briefing = body.get("briefing")
        if not isinstance(briefing, dict) or not isinstance(briefing.get("id"), str):
            handler._send(400, {"ok": False, "error": "invalid briefing"})
            return
        with self._lock:
            if briefing["id"] in self.briefing_ids:
                handler._send(409, {"ok": False, "error": "duplicate briefing id"})
                return
            self.briefing_ids.add(briefing["id"])
            self.ack_payloads.append(copy.deepcopy(body))
            now = int(time.time())
            record = copy.deepcopy(briefing)
            record["created_at"] = now
            self.briefings.append(record)
            for item in body.get("succeeded") or []:
                row = self.emails.get(str(item.get("id")))
                if row is None:
                    continue
                status = item.get("status")
                if status == "pending_privacy":
                    status = "skipped_privacy"
                row["status"] = status
                row["category"] = item.get("category")
                row["ai_summary"] = item.get("ai_summary")
                row["briefing_id"] = briefing["id"]
                row["processed_at"] = now
                row["body_text"] = None
            for item in body.get("failed") or []:
                row = self.emails.get(str(item.get("id")))
                if row is None:
                    continue
                row["retry_count"] = int(row.get("retry_count", 0)) + 1
                if row["retry_count"] >= 3:
                    row["status"] = "failed"
                    row["body_text"] = None
                    row["processed_at"] = now
        handler._send(200, {"ok": True, "briefing_id": briefing["id"]})

    @property
    def ack_count(self) -> int:
        with self._lock:
            return len(self.ack_payloads)

    def row(self, row_id: str) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self.emails[row_id])

    def add_row(self, row: dict[str, Any]) -> None:
        with self._lock:
            row_id = str(row["id"])
            self.emails[row_id] = copy.deepcopy(row)
            self.original_bodies[row_id] = row.get("body_text")

    def bodies_intact(self, row_ids: list[str]) -> bool:
        with self._lock:
            return all(
                self.emails[row_id].get("body_text") == self.original_bodies[row_id]
                for row_id in row_ids
            )


class MockLLM(_Server):
    """OpenAI-compatible chat-completions double with retry/schema fixtures."""

    _SUBJECT_RE = re.compile(r"^Subject: (.*)$", re.MULTILINE)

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
        if isinstance(messages, list) and messages:
            user = str(messages[-1].get("content", ""))
        match = self._SUBJECT_RE.search(user)
        subject = match.group(1).strip() if match else ""
        with self._lock:
            self.requests.append(copy.deepcopy(payload))
            count = self.calls_by_subject.get(subject, 0) + 1
            self.calls_by_subject[subject] = count
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.delay:
                time.sleep(self.delay)
            if "Always malformed JSON" in subject:
                return self._completion(
                    handler,
                    '{"category":"nonsense","one_line_summary":"","action_needed":"yes"}',
                )
            if "Malformed JSON test" in subject and count == 1:
                return self._completion(
                    handler,
                    '{"category":"info","one_line_summary":',
                )
            if "Retry 429 test" in subject and count == 1:
                handler._send(429, {"error": {"message": "rate limited"}})
                return
            category = "info"
            if subject.startswith("Re:") or subject.startswith("回复"):
                category = "action_required"
            elif "[ALERT]" in subject:
                category = "important"
            result = {
                "category": category,
                "one_line_summary": f"Mock summary: {subject[:100]}",
                "action_needed": category == "action_required",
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
                user = str(messages[-1].get("content", "")) if messages else ""
                if needle in user:
                    return copy.deepcopy(payload)
        return None

    def all_user_contents(self) -> list[str]:
        with self._lock:
            result = []
            for payload in self.requests:
                messages = payload.get("messages") or []
                if messages:
                    result.append(str(messages[-1].get("content", "")))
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
                    "description": f"mock telegram error {status}",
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
