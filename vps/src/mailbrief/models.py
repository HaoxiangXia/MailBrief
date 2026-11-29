"""Typed models for the Worker API contract and the LLM result.

Queue rows can contain a body. These models are the only place a body is
materialized, and they live in process memory: no model has a serialization
hook that writes itself to disk, and the pipeline never logs model contents.
"""

from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

EmailStatus = Literal[
    "pending",
    "pending_privacy",
    "summarized",
    "skipped_privacy",
    "skipped_noise",
    "failed",
]
AckStatus = Literal["summarized", "skipped_privacy", "skipped_noise", "pending_privacy"]
Category = Literal["action_required", "important", "info", "privacy", "noise"]


class EmailRow(BaseModel):
    """One `/api/emails/pending` row (PRD §4.1, §5.1)."""

    model_config = ConfigDict(extra="ignore")

    id: str
    message_id: str | None = None
    source_account: str
    from_addr: str
    from_name: str | None = None
    to_addr: str
    subject: str | None = None
    body_text: str | None = None
    body_format: Literal["text", "html"] = "text"
    is_truncated: int = 0
    has_attachments: int = 0
    attachment_names: str | None = None
    received_at: int
    status: EmailStatus
    retry_count: int = 0

    @field_validator("is_truncated", "has_attachments")
    @classmethod
    def _zero_or_one(cls, value: int) -> int:
        return 1 if value else 0

    @property
    def attachments(self) -> list[str]:
        """Attachment names only; malformed JSON must not abort the batch."""
        raw = self.attachment_names
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return []
        if not isinstance(parsed, list):
            return []
        return [str(item) for item in parsed if item is not None and str(item)]


class PendingResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    count: int = Field(ge=0)
    emails: list[EmailRow]


class Briefing(BaseModel):
    """`briefing` object of the `/api/emails/ack` body (PRD §5.2)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=128)
    trigger_type: Literal["cron", "manual"]
    total_count: int = Field(ge=0)
    summarized_count: int = Field(ge=0)
    privacy_skipped_count: int = Field(ge=0)
    noise_skipped_count: int = Field(ge=0)
    failed_count: int = Field(ge=0)
    content_text: str
    push_channel: str = Field(min_length=1)
    push_status: Literal["sent", "failed"]

    @field_validator("push_status")
    @classmethod
    def _ack_requires_sent(cls, value: str) -> str:
        # The pipeline only acks after a successful delivery. A "failed" push
        # is a programming error here, not a retry signal for the Worker.
        if value != "sent":
            raise ValueError("ack requires push_status='sent'")
        return value


class AckSucceeded(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    status: AckStatus
    category: Category | None = None
    ai_summary: str | None = None


class AckFailed(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    reason: str = Field(min_length=1, max_length=200)


class AckPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    briefing: Briefing
    succeeded: list[AckSucceeded] = Field(default_factory=list)
    failed: list[AckFailed] = Field(default_factory=list)


class AckResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    ok: bool
    briefing_id: str | None = None
    error: str | None = None


class BriefingRecord(BaseModel):
    """One row of GET /api/briefings/latest (PRD §5.3)."""

    model_config = ConfigDict(extra="ignore")

    id: str
    trigger_type: str = "cron"
    total_count: int = 0
    summarized_count: int = 0
    privacy_skipped_count: int = 0
    noise_skipped_count: int = 0
    failed_count: int = 0
    content_text: str = ""
    push_channel: str = "telegram"
    push_status: str = "sent"
    created_at: int = 0


class LatestBriefingResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    briefing: BriefingRecord | None = None


class LLMResult(BaseModel):
    """Strict shape returned by the summarizer (PRD §3.2 F2.3).

    `strict=True` rejects stringly-typed values such as `"true"` for a boolean
    or a category outside the three allowed values; `extra="forbid"` rejects
    invented fields. The LLM module retries malformed/invalid output and then
    reports a per-mail failure instead of guessing.
    """

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    category: Literal["action_required", "important", "info"]
    one_line_summary: str = Field(min_length=1, max_length=600)
    action_needed: StrictBool

    @field_validator("one_line_summary")
    @classmethod
    def _summary_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("one_line_summary must not be blank")
        return value
