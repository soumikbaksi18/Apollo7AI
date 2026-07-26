from __future__ import annotations

import math
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator


class ProductionStage(StrEnum):
    IDEA = "idea"
    BRIEF_REVIEW = "brief_review"
    SCRIPT_REVIEW = "script_review"
    WORLD_REVIEW = "world_review"
    VOICE_REVIEW = "voice_review"
    STORYBOARD_REVIEW = "storyboard_review"
    PREVIEW_GENERATION = "preview_generation"
    FINAL_GENERATION = "final_generation"
    EDIT_ASSEMBLY = "edit_assembly"
    FINAL_CUT_REVIEW = "final_cut_review"
    COMPLETED = "completed"
    NEEDS_ATTENTION = "needs_attention"


class ApprovalGate(StrEnum):
    BRIEF = "brief"
    SCRIPT = "script"
    WORLD = "world"
    VOICE = "voice"
    STORYBOARD = "storyboard"
    FINAL_CUT = "final_cut"


class ArtifactKind(StrEnum):
    CREATIVE_BRIEF = "creative_brief"
    SCRIPT = "script"
    CHARACTER = "character"
    LOCATION = "location"
    PROP = "prop"
    VISUAL_BIBLE = "visual_bible"
    VOICE = "voice"
    AUDIO = "audio"
    CAPTIONS = "captions"
    SHOT = "shot"
    STORYBOARD = "storyboard"
    PREVIEW_CLIP = "preview_clip"
    FINAL_CLIP = "final_clip"
    EDIT_TIMELINE = "edit_timeline"
    DELIVERY = "delivery"


class ArtifactState(StrEnum):
    DRAFT = "draft"
    CANDIDATE = "candidate"
    APPROVED = "approved"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"
    LOCKED = "locked"


class ApprovalDecision(StrEnum):
    APPROVED = "approved"
    REJECTED = "rejected"


class AutopilotMode(StrEnum):
    ASSISTED = "assisted"
    SUPERVISED = "supervised"
    AUTOPILOT = "autopilot"


class GenerationPurpose(StrEnum):
    THUMBNAIL = "thumbnail"
    KEYFRAME = "keyframe"
    PREVIEW = "preview"
    COVERAGE = "coverage"
    FINAL = "final"


class CinematicProjectCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=255)
    story: str = Field(..., min_length=40, max_length=50_000)
    genre: str = Field(default="cinematic drama", max_length=128)
    tone: list[str] = Field(default_factory=lambda: ["dramatic", "grounded"])
    target_audience: str = Field(default="general", max_length=255)
    target_duration_seconds: int = Field(default=45, ge=30, le=60)
    aspect_ratio: Literal["16:9"] = "16:9"
    output_resolution: Literal["1080p"] = "1080p"
    autopilot_mode: AutopilotMode = AutopilotMode.SUPERVISED
    budget_limit_usd: float | None = Field(default=None, gt=0, le=10_000)
    narration_mode: Literal["voice_over", "light_dialogue", "silent"] = "voice_over"

    @model_validator(mode="after")
    def validate_tone(self) -> CinematicProjectCreate:
        cleaned = [item.strip() for item in self.tone if item.strip()]
        if not cleaned:
            raise ValueError("At least one tone is required.")
        self.tone = cleaned[:5]
        return self


class CreativeBrief(BaseModel):
    title: str
    logline: str
    story_spine: list[str] = Field(min_length=3, max_length=3)
    protagonist: str
    objective: str
    obstacle: str
    emotional_change: str
    genre: str
    tone: list[str]
    audience: str
    duration_seconds: int
    aspect_ratio: Literal["16:9"] = "16:9"
    narration_mode: Literal["voice_over", "light_dialogue", "silent"]
    assumptions: list[str] = Field(default_factory=list)


class DialogueTurn(BaseModel):
    speaker: str
    text: str

    def get(self, key: str, default: str | None = None) -> str | None:
        """Keep existing production prompt builders dict-compatible."""
        value = getattr(self, key, None)
        return value if value is not None else default

    def values(self) -> tuple[str, str]:
        return (self.speaker, self.text)


class ScriptBeat(BaseModel):
    sequence: int = Field(ge=1)
    title: str
    story_function: str
    action: str
    emotional_state: str
    duration_seconds: float = Field(gt=0)
    narration: str | None = None
    dialogue: list[DialogueTurn] = Field(default_factory=list)
    character_names: list[str] = Field(default_factory=list)
    location_name: str | None = None
    prop_names: list[str] = Field(default_factory=list)


class CinematicScript(BaseModel):
    title: str
    logline: str
    total_duration_seconds: float
    beats: list[ScriptBeat] = Field(min_length=4, max_length=8)
    continuity_facts: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_timeline(self) -> CinematicScript:
        sequences = [beat.sequence for beat in self.beats]
        if sequences != list(range(1, len(self.beats) + 1)):
            raise ValueError("Script beat sequence must be contiguous and one-based.")
        duration = sum(beat.duration_seconds for beat in self.beats)
        if not math.isclose(
            duration,
            self.total_duration_seconds,
            abs_tol=0.01,
        ):
            raise ValueError("Script beat durations must equal total_duration_seconds.")
        return self


class CharacterSpec(BaseModel):
    entity_id: str
    name: str
    narrative_role: str
    identity_description: str
    immutable_traits: list[str]
    wardrobe_states: list[str]
    performance_notes: list[str]
    prohibited_drift: list[str]
    reference_status: Literal["planned", "generated", "approved"] = "planned"
    provider_job_id: str | None = None
    preview_url: str | None = None
    character_sheet_url: str | None = None
    angle_grid_url: str | None = None


class LocationSpec(BaseModel):
    entity_id: str
    name: str
    geography: str
    landmarks: list[str]
    palette: list[str]
    lighting_states: list[str]
    prohibited_drift: list[str]
    preview_url: str | None = None
    map_url: str | None = None


class PropSpec(BaseModel):
    entity_id: str
    name: str
    story_function: str
    materials: list[str]
    continuity_states: list[str]
    preview_url: str | None = None
    sheet_url: str | None = None


class VisualBible(BaseModel):
    medium: str = "cinematic live action"
    palette: list[str]
    contrast: str
    lighting_grammar: list[str]
    camera_grammar: list[str]
    texture: list[str]
    negative_style_rules: list[str]


class VoiceProfile(BaseModel):
    entity_id: str
    character_entity_id: str
    character_name: str
    description: str
    delivery_rules: list[str]
    provider: str = "local_preview"
    provider_voice_id: str | None = None
    rights_status: Literal[
        "generated_fictional", "consent_required", "consent_verified"
    ] = "generated_fictional"
    audition_url: str | None = None


class ShotBeat(BaseModel):
    at_seconds: float = Field(ge=0)
    action: str


class ShotSpec(BaseModel):
    entity_id: str
    sequence: int = Field(ge=1)
    scene_beat_sequence: int = Field(ge=1)
    title: str
    story_function: str
    duration_seconds: float = Field(gt=0, le=12)
    character_ids: list[str]
    location_id: str
    prop_ids: list[str] = Field(default_factory=list)
    action_beats: list[ShotBeat]
    shot_size: str
    camera_angle: str
    lens_mm: int = Field(ge=14, le=200)
    camera_movement: str
    lighting: str
    continuity_in: list[str]
    continuity_out: list[str]
    must: list[str]
    may_vary: list[str]
    must_not: list[str]
    prompt: str

    @model_validator(mode="after")
    def validate_action_timing(self) -> ShotSpec:
        if any(beat.at_seconds >= self.duration_seconds for beat in self.action_beats):
            raise ValueError("Shot action beats must occur before the shot ends.")
        return self


class GenerationCandidate(BaseModel):
    candidate_id: str
    shot_id: str | None = None
    purpose: GenerationPurpose
    provider: str
    model: str
    status: Literal["queued", "running", "completed", "failed"]
    media_url: str | None = None
    prompt: str
    scores: dict[str, float] = Field(default_factory=dict)
    passed: bool = False
    estimated_cost_usd: float = 0.0
    failure_reasons: list[str] = Field(default_factory=list)


class EditTimeline(BaseModel):
    duration_seconds: float
    fps: int = 24
    width: int = 1920
    height: int = 1080
    clips: list[dict[str, Any]]
    audio_tracks: list[dict[str, Any]]
    finishing: dict[str, Any]


class DeliveryManifest(BaseModel):
    master_url: str
    master_mime_type: str = "video/mp4"
    duration_seconds: float
    resolution: str = "1920x1080"
    captions_url: str | None = None
    timeline_artifact_id: UUID | None = None
    provenance: dict[str, Any] = Field(default_factory=dict)
