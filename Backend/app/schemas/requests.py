from uuid import UUID

from pydantic import BaseModel, Field

from app.domain.director import CorrectionInstruction, TechnicalMetrics
from app.domain.enums import GenerationType
from app.domain.screenplay import ScreenplayParameters


class ScreenplayTweakRequest(BaseModel):
    instruction: str = Field(..., min_length=1, description="Natural language tweak instruction")
    scene_number: int | None = None
    dialogue_line_id: str | None = None
    parameters: ScreenplayParameters | None = Field(
        default=None,
        description="Override generation parameters for this tweak",
    )
    preserve: list[str] = Field(
        default_factory=list,
        description="Elements that must not change e.g. 'ending', 'character names'",
    )


class ScreenplayParametersUpdateRequest(BaseModel):
    parameters: ScreenplayParameters


class ScreenplayPatchRequest(BaseModel):
    payload: dict


class CharacterCastRequest(BaseModel):
    voice_profile_id: str | None = None
    visual_reference_asset_id: UUID | None = None


class SceneGenerateRequest(BaseModel):
    job_types: list[GenerationType] = Field(default_factory=lambda: [GenerationType.NARRATION])


class SceneRegenerateRequest(BaseModel):
    job_types: list[GenerationType] = Field(default_factory=list)
    preserve: list[str] = Field(default_factory=list)
    correction_instruction: str | None = None
    review_id: UUID | None = None


class SceneReviewRequest(BaseModel):
    generation_version: int = 1
    asset_urls: list[str] = Field(default_factory=list)
    transcript: list[dict] = Field(default_factory=list)
    technical_metrics: TechnicalMetrics | None = None
    notes: str | None = None
    create_revision_jobs: bool = True


class SceneRecalibrateRequest(BaseModel):
    previous_review_id: UUID
    generation_version: int = 1
    asset_urls: list[str] = Field(default_factory=list)
    transcript: list[dict] = Field(default_factory=list)
    technical_metrics: TechnicalMetrics | None = None
    create_revision_jobs: bool = True


class CreativeVisionUpsertRequest(BaseModel):
    """Creator override / partial update of director creative vision."""

    logline_vision: str | None = None
    emotional_journey: list[str] | None = None
    visual_language: list[str] | None = None
    audio_language: list[str] | None = None
    pacing_strategy: str | None = None
    genre_tone_notes: str | None = None
    continuity_priorities: list[str] | None = None
    evaluation_strictness: str | None = None
    locked_rules: list[str] | None = None


class ProjectContinuityReviewRequest(BaseModel):
    assets_index: dict = Field(
        default_factory=dict,
        description="Optional map of scene_id -> asset urls/descriptions",
    )
    create_revision_jobs: bool = True


class HumanDirectorOverrideRequest(BaseModel):
    action: str = Field(
        ...,
        description=(
            "approve_scene | reject_scene | lock_scene | approve_continuity | "
            "reject_continuity | apply_corrections | update_locked_rules"
        ),
    )
    scene_id: UUID | None = None
    review_id: UUID | None = None
    continuity_report_id: UUID | None = None
    notes: str | None = None
    locked_rules: list[str] = Field(default_factory=list)
    corrections: list[CorrectionInstruction] = Field(default_factory=list)
    force_approve: bool = False


class ExportCreateRequest(BaseModel):
    format: str = "audio"
    language: str = "en"


class PersonaCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=255, description="e.g. 'Gen-Z scroller'")
    system_prompt: str = Field(
        ..., min_length=1, description="Free-text viewer archetype instructions"
    )
    avatar_url: str | None = None


class PersonaUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    system_prompt: str | None = Field(default=None, min_length=1)
    avatar_url: str | None = None
