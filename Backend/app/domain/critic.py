"""Critic agent domain models — personas, critic jobs, engagement segments, results.

See docs/critic_agent.md §8.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

CriticJobStatus = Literal[
    "PENDING",
    "EXTRACTING_FRAMES",
    "AWAITING_TRIBE",
    "CRITIQUING",
    "COMPLETED",
    "FAILED",
]

TribeStatus = Literal["PENDING", "STARTED", "COMPLETED", "FAILED", "TIMEOUT", "SKIPPED"]

CriticResultStatus = Literal["COMPLETED", "FAILED"]


class Persona(BaseModel):
    id: UUID
    name: str
    system_prompt: str
    avatar_url: str | None = None
    created_at: datetime
    updated_at: datetime


class Segment(BaseModel):
    index: int
    start_s: float
    end_s: float
    engagement_score: float = Field(ge=0.0, le=1.0)
    keyframe_path: str | None = None


class Frame(BaseModel):
    """An extracted keyframe. `path` stays server-side; never returned to clients."""

    timestamp_s: float
    path: str


class CriticResult(BaseModel):
    job_id: UUID
    persona_id: UUID
    persona_name: str
    status: CriticResultStatus = "COMPLETED"
    critique_text: str
    highlighted_segments: list[int] = Field(default_factory=list)
    error_message: str | None = None
    # Raw OpenRouter reasoning_details — debugging + follow-up turns, not for end users.
    reasoning_details: list[dict] | None = None
    model: str | None = None
    created_at: datetime


class CriticJob(BaseModel):
    id: UUID
    video_source: Literal["upload", "url"]
    video_ref: str
    persona_ids: list[UUID]
    tribe_job_id: str | None = None
    tribe_status: TribeStatus | None = None
    status: CriticJobStatus
    error_message: str | None = None
    warnings: list[str] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime
