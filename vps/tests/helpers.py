"""Shared test helpers: the 20-mail fixture set and a temp-file secret scanner."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Iterable

from mailbrief.sources.base import EmailItem

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
LONG_BODY = "LONG_START_" + ("x" * 3990) + "_LONG_END"

SECRET_PATTERNS = (
    re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    re.compile(r"(?<!\w)\d{17}[\dXx](?!\w)"),
    re.compile(r"(?<!\d)(?:\d[ -]?){15,18}\d(?!\d)"),
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"[?&]token=([^&\s\"'<>]+)"),
)


def load_fixture_rows() -> list[dict]:
    document = json.loads((FIXTURES_DIR / "emails.json").read_text(encoding="utf-8"))
    rows = document["emails"]
    for row in rows:
        if row.get("body_text") == "__LONG_BODY__":
            row["body_text"] = LONG_BODY
    return rows


def load_fixture_items() -> list[EmailItem]:
    """Convert the JSON fixture rows into pull-source EmailItems."""
    items: list[EmailItem] = []
    for row in load_fixture_rows():
        to_addr = row.get("to_addr")
        names = row.get("attachment_names") or ()
        if isinstance(names, str):
            try:
                names = json.loads(names)
            except ValueError:
                names = ()
        items.append(
            EmailItem(
                account=row["source_account"],
                message_id=row["message_id"],
                from_addr=row["from_addr"],
                from_name=row.get("from_name"),
                to_addrs=(to_addr,) if to_addr else (),
                subject=row.get("subject"),
                received_at=int(row["received_at"]),
                body_text=row.get("body_text") or "",
                body_format=row.get("body_format") or "text",
                has_attachments=bool(row.get("has_attachments")),
                attachment_names=tuple(names),
                is_truncated=bool(row.get("is_truncated")),
            )
        )
    return items


def fixture_secret_values(rows: list[dict]) -> list[str]:
    values: set[str] = set()
    for row in rows:
        text = str(row.get("body_text") or "")
        for pattern in SECRET_PATTERNS:
            for match in pattern.finditer(text):
                value = match.group(1) if match.groups() else match.group(0)
                if value and len(value) >= 8:
                    values.add(value)
                    # A card written with spaces also leaks without them.
                    values.add(value.replace(" ", ""))
    return sorted(values)


def scan_files_for_secrets(
    roots: Iterable[Path],
    secrets: Iterable[str],
    *,
    exclude_dirs: Iterable[str] = (),
    modified_after: float | None = None,
    max_bytes: int = 2 * 1024 * 1024,
) -> list[tuple[str, str]]:
    """Return (path, secret) pairs for files containing any secret string."""
    needles = [secret.encode("utf-8") for secret in secrets if secret]
    excluded = set(exclude_dirs)
    hits: list[tuple[str, str]] = []
    for root in roots:
        root = Path(root)
        if not root.exists():
            continue
        if root.is_file():
            candidates = [root]
        else:
            candidates = [p for p in root.rglob("*") if p.is_file()]
        for path in candidates:
            parts = set(path.parts)
            if parts & excluded:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if stat.st_size > max_bytes:
                continue
            if modified_after is not None and stat.st_mtime < modified_after:
                continue
            try:
                data = path.read_bytes()
            except OSError:
                continue
            for needle, secret in zip(needles, secrets):
                if needle and needle in data:
                    hits.append((str(path), secret))
                    break
    return hits


def runtime_secret_values(rows: list[dict]) -> list[str]:
    """Secrets present in the fixture bodies as actually loaded at runtime."""
    return fixture_secret_values(rows)
