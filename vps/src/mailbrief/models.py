"""Strict LLM output models for the two-stage summarizer (PRD v3 §3.2)."""

from __future__ import annotations

from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    field_validator,
    model_validator,
)

_VALIDATION = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class LLMResult(BaseModel):
    """Structured extraction for one email (Stage 1).

    `strict=True` rejects stringly-typed values such as `"true"` for a boolean
    or a category outside the three allowed values; `extra="forbid"` rejects
    invented fields. The LLM module retries malformed/invalid output and then
    reports a per-mail failure instead of guessing.
    """

    model_config = _VALIDATION

    category: Literal["action_required", "important", "info"]
    action_needed: StrictBool
    summary_points: list[str] = Field(min_length=1, max_length=3)
    action_item: str | None = Field(default=None, max_length=300)
    deadline: str | None = Field(default=None, max_length=120)

    @field_validator("summary_points")
    @classmethod
    def _points_are_compact(cls, value: list[str]) -> list[str]:
        for point in value:
            if not point:
                raise ValueError("summary_points entries must not be blank")
            if len(point) > 300:
                raise ValueError(
                    "summary_points entries must be at most 300 characters"
                )
        return value

    @field_validator("action_item")
    @classmethod
    def _action_item_not_blank(cls, value: str | None) -> str | None:
        if value is not None and not value:
            raise ValueError("action_item must be null or a non-empty string")
        return value

    @field_validator("deadline")
    @classmethod
    def _deadline_not_blank(cls, value: str | None) -> str | None:
        if value is not None and not value:
            raise ValueError("deadline must be null or a non-empty string")
        return value

    @model_validator(mode="after")
    def _category_action_consistency(self) -> "LLMResult":
        expected = self.category == "action_required"
        if self.action_needed is not expected:
            raise ValueError(
                "action_needed must be true iff category is action_required"
            )
        if expected:
            if self.action_item is None:
                raise ValueError(
                    "action_item is required when action_needed is true"
                )
        elif self.action_item is not None:
            raise ValueError(
                "action_item must be null when action_needed is false"
            )
        if self.category == "info":
            if len(self.summary_points) != 1:
                raise ValueError("info requires exactly one summary point")
        elif len(self.summary_points) < 2:
            raise ValueError(
                "action_required/important require 2-3 summary points"
            )
        return self


class ActionChecklistItem(BaseModel):
    """One de-duplicated action in the batch checklist (Stage 2)."""

    model_config = _VALIDATION

    task: str = Field(min_length=1, max_length=300)
    deadline: str | None = Field(default=None, max_length=120)
    ref: str = Field(default="", max_length=200)

    @field_validator("deadline")
    @classmethod
    def _deadline_not_blank(cls, value: str | None) -> str | None:
        if value is not None and not value:
            raise ValueError("deadline must be null or a non-empty string")
        return value


class BatchOverview(BaseModel):
    """Global overview plus de-duplicated actions for one run (Stage 2)."""

    model_config = _VALIDATION

    overview: str = Field(min_length=1, max_length=800)
    action_items: list[ActionChecklistItem] = Field(
        default_factory=list, max_length=30
    )


__all__ = ["ActionChecklistItem", "BatchOverview", "LLMResult"]
