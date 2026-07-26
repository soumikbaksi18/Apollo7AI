from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import json
import re
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.cinematic_director import WorldDraft, cinematic_director
from app.config import Settings, settings
from app.core.errors import AppError
from app.domain.enums import OutputFormat, ProjectStatus, SourceType
from app.domain.production import (
    ApprovalDecision,
    ApprovalGate,
    ArtifactKind,
    ArtifactState,
    AutopilotMode,
    CharacterSpec,
    CinematicProjectCreate,
    CinematicScript,
    CreativeBrief,
    DeliveryManifest,
    EditTimeline,
    GenerationCandidate,
    GenerationPurpose,
    LocationSpec,
    ProductionStage,
    PropSpec,
    ScriptBeat,
    ShotBeat,
    ShotSpec,
    VisualBible,
    VoiceProfile,
)
from app.integrations.media_service.cinematic_asset_service import (
    CinematicAssetServiceClient,
    cinematic_asset_service_client,
)
from app.integrations.media_service.cinematic_audio_service import (
    CinematicAudioServiceClient,
    cinematic_audio_service_client,
)
from app.integrations.media_service.cinematic_render import local_cinematic_renderer
from app.integrations.media_service.cinematic_video_service import (
    CinematicVideoServiceClient,
    CinematicVideoServiceCompiler,
    VideoServicePackage,
    cinematic_video_service_client,
)
from app.models.orm import (
    MediaAssetORM,
    ProductionApprovalORM,
    ProductionArtifactORM,
    ProductionTaskORM,
    ProjectORM,
    SourceAssetORM,
    WorkflowEventORM,
)
from app.schemas.production import (
    ArtifactResponse,
    CinematicProjectResponse,
    ProductionTaskResponse,
)

GATE_STAGE: dict[ApprovalGate, ProductionStage] = {
    ApprovalGate.BRIEF: ProductionStage.BRIEF_REVIEW,
    ApprovalGate.SCRIPT: ProductionStage.SCRIPT_REVIEW,
    ApprovalGate.WORLD: ProductionStage.WORLD_REVIEW,
    ApprovalGate.VOICE: ProductionStage.VOICE_REVIEW,
    ApprovalGate.STORYBOARD: ProductionStage.STORYBOARD_REVIEW,
    ApprovalGate.FINAL_CUT: ProductionStage.FINAL_CUT_REVIEW,
}

STAGE_GATE = {stage: gate for gate, stage in GATE_STAGE.items()}

GATE_KINDS: dict[ApprovalGate, set[ArtifactKind]] = {
    ApprovalGate.BRIEF: {ArtifactKind.CREATIVE_BRIEF},
    ApprovalGate.SCRIPT: {ArtifactKind.SCRIPT},
    ApprovalGate.WORLD: {
        ArtifactKind.CHARACTER,
        ArtifactKind.LOCATION,
        ArtifactKind.PROP,
        ArtifactKind.VISUAL_BIBLE,
    },
    ApprovalGate.VOICE: {ArtifactKind.VOICE},
    ApprovalGate.STORYBOARD: {ArtifactKind.SHOT, ArtifactKind.STORYBOARD},
    ApprovalGate.FINAL_CUT: {
        ArtifactKind.AUDIO,
        ArtifactKind.CAPTIONS,
        ArtifactKind.FINAL_CLIP,
        ArtifactKind.EDIT_TIMELINE,
        ArtifactKind.DELIVERY,
    },
}

STAGE_PROGRESS: dict[ProductionStage, float] = {
    ProductionStage.IDEA: 0.03,
    ProductionStage.BRIEF_REVIEW: 0.10,
    ProductionStage.SCRIPT_REVIEW: 0.22,
    ProductionStage.WORLD_REVIEW: 0.40,
    ProductionStage.VOICE_REVIEW: 0.52,
    ProductionStage.STORYBOARD_REVIEW: 0.66,
    ProductionStage.PREVIEW_GENERATION: 0.74,
    ProductionStage.FINAL_GENERATION: 0.84,
    ProductionStage.EDIT_ASSEMBLY: 0.92,
    ProductionStage.FINAL_CUT_REVIEW: 0.97,
    ProductionStage.COMPLETED: 1.0,
    ProductionStage.NEEDS_ATTENTION: 0.0,
}

NEXT_ACTION: dict[ProductionStage, str] = {
    ProductionStage.IDEA: "Complete the director brief.",
    ProductionStage.BRIEF_REVIEW: "Review and approve the creative brief.",
    ProductionStage.SCRIPT_REVIEW: "Review and approve the timed script.",
    ProductionStage.WORLD_REVIEW: "Approve the cast, locations, prop, and visual language.",
    ProductionStage.VOICE_REVIEW: "Approve the voice cast and performance direction.",
    ProductionStage.STORYBOARD_REVIEW: "Approve the shot plan before motion generation.",
    ProductionStage.PREVIEW_GENERATION: "Orpheus is testing motion at preview quality.",
    ProductionStage.FINAL_GENERATION: "Orpheus is generating final footage.",
    ProductionStage.EDIT_ASSEMBLY: "Orpheus is assembling the cinematic master.",
    ProductionStage.FINAL_CUT_REVIEW: "Review and approve the final cut.",
    ProductionStage.COMPLETED: "Download the approved master and production manifest.",
    ProductionStage.NEEDS_ATTENTION: "Resolve the flagged production issue.",
}

GATE_ADVANCE_ACTION: dict[ApprovalGate, str] = {
    ApprovalGate.BRIEF: "Orpheus is preparing the timed screenplay.",
    ApprovalGate.SCRIPT: "Orpheus is preparing the cast and visual world.",
    ApprovalGate.WORLD: "Orpheus is preparing the voice performances.",
    ApprovalGate.VOICE: "Orpheus is preparing the storyboard.",
    ApprovalGate.STORYBOARD: "Orpheus is starting cinematic motion generation.",
    ApprovalGate.FINAL_CUT: "Orpheus is locking the delivery master.",
}


def _payload_hash(payload: dict[str, Any]) -> str:
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _sentences(value: str) -> list[str]:
    return [
        item.strip()
        for item in re.split(r"(?<=[.!?])\s+|\n+", value.strip())
        if item.strip()
    ]


def _slug(value: str) -> str:
    compact = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")
    return compact[:64] or "entity"


def _merge_patch(target: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    value = copy.deepcopy(target)
    for key, replacement in patch.items():
        if isinstance(replacement, dict) and isinstance(value.get(key), dict):
            value[key] = _merge_patch(value[key], replacement)
        else:
            value[key] = copy.deepcopy(replacement)
    return value


def _to_artifact_response(row: ProductionArtifactORM) -> ArtifactResponse:
    return ArtifactResponse(
        id=row.id,
        project_id=row.project_id,
        kind=ArtifactKind(row.kind),
        entity_id=row.entity_id,
        revision=row.revision,
        state=ArtifactState(row.state),
        payload=row.payload or {},
        content_hash=row.content_hash,
        parent_revision_id=row.parent_revision_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_task_response(row: ProductionTaskORM) -> ProductionTaskResponse:
    return ProductionTaskResponse(
        id=row.id,
        project_id=row.project_id,
        stage=ProductionStage(row.stage),
        operation=row.operation,
        status=row.status,
        provider=row.provider,
        purpose=row.purpose,
        input_payload=row.input_payload or {},
        output_payload=row.output_payload or {},
        estimated_cost_usd=row.estimated_cost_usd or 0.0,
        actual_cost_usd=row.actual_cost_usd or 0.0,
        error=row.error,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


class CinematicProductionService:
    def __init__(
        self,
        *,
        runtime: Settings = settings,
        asset_client: CinematicAssetServiceClient = cinematic_asset_service_client,
        audio_client: CinematicAudioServiceClient = cinematic_audio_service_client,
        video_client: CinematicVideoServiceClient = cinematic_video_service_client,
    ):
        self.settings = runtime
        self.asset_client = asset_client
        self.audio_client = audio_client
        self.video_client = video_client
        self.video_compiler = CinematicVideoServiceCompiler(runtime)

    async def create(
        self,
        session: AsyncSession,
        owner_id: str,
        data: CinematicProjectCreate,
    ) -> CinematicProjectResponse:
        project = ProjectORM(
            owner_id=owner_id,
            title=data.title,
            status=ProjectStatus.AWAITING_HUMAN_REVIEW,
            source_language="en",
            target_languages=["en"],
            genre=data.genre,
            target_audience=data.target_audience,
            target_duration_seconds=data.target_duration_seconds,
            output_formats=[OutputFormat.VIDEO.value],
            creative_preferences={
                "tone": data.tone,
                "narration_mode": data.narration_mode,
                "aspect_ratio": data.aspect_ratio,
                "output_resolution": data.output_resolution,
                "autopilot_mode": data.autopilot_mode,
            },
            production_stage=ProductionStage.BRIEF_REVIEW,
            production_profile=data.model_dump(mode="json", exclude={"story"}),
            budget_limit_usd=data.budget_limit_usd,
        )
        session.add(project)
        await session.flush()
        session.add(
            SourceAssetORM(
                project_id=project.id,
                source_type=SourceType.TEXT,
                mime_type="text/plain",
                normalized_text=data.story,
                metadata_={"role": "story_idea"},
            )
        )

        brief_draft = await cinematic_director.draft_brief(
            data,
            fallback=lambda: self._draft_brief(data),
        )
        brief_payload = brief_draft.value.model_dump(mode="json")
        brief_payload["generation_metadata"] = brief_draft.metadata()
        await self._create_artifact(
            session,
            project.id,
            ArtifactKind.CREATIVE_BRIEF,
            "project",
            brief_payload,
            created_by="director_agent",
        )
        self._record_event(
            session,
            project,
            event_type="cinematic_project_created",
            from_stage=ProductionStage.IDEA,
            to_stage=ProductionStage.BRIEF_REVIEW,
            payload={"design_center": "cinematic_short"},
        )
        await self._advance_autopilot_until_blocked(session, project)
        await session.flush()
        return await self.snapshot(session, project.id, owner_id)

    async def snapshot(
        self,
        session: AsyncSession,
        project_id: UUID,
        owner_id: str,
    ) -> CinematicProjectResponse:
        project = await self._get_owned(session, project_id, owner_id)
        artifacts = await self._latest_artifacts(session, project.id)
        tasks_result = await session.execute(
            select(ProductionTaskORM)
            .where(ProductionTaskORM.project_id == project.id)
            .order_by(ProductionTaskORM.created_at.desc())
        )
        tasks = list(tasks_result.scalars().all())
        stage = ProductionStage(project.production_stage)
        profile = project.production_profile or {}
        next_action = NEXT_ACTION[stage]
        pending_gate = STAGE_GATE.get(stage)
        active_gate_task = next(
            (
                task
                for task in tasks
                if pending_gate is not None
                and task.operation == f"advance_{pending_gate.value}_gate"
                and task.status in {"queued", "running"}
            ),
            None,
        )
        if active_gate_task is not None and pending_gate is not None:
            next_action = GATE_ADVANCE_ACTION[pending_gate]
            pending_gate = None
        if stage == ProductionStage.STORYBOARD_REVIEW and profile.get(
            "remote_anchor_review"
        ):
            next_action = (
                "Review and approve the generated start and end keyframes "
                "before final motion generation."
            )
        return CinematicProjectResponse(
            id=project.id,
            title=project.title,
            status=str(project.status),
            stage=stage,
            pending_gate=pending_gate,
            next_action=next_action,
            progress=STAGE_PROGRESS[stage],
            target_duration_seconds=project.target_duration_seconds or 45,
            aspect_ratio=profile.get("aspect_ratio", "16:9"),
            output_resolution=profile.get("output_resolution", "1080p"),
            autopilot_mode=profile.get("autopilot_mode", "supervised"),
            budget_limit_usd=project.budget_limit_usd,
            estimated_cost_usd=project.estimated_cost_usd or 0.0,
            actual_cost_usd=project.actual_cost_usd or 0.0,
            artifacts=[_to_artifact_response(row) for row in artifacts],
            tasks=[_to_task_response(row) for row in tasks],
            created_at=project.created_at,
            updated_at=project.updated_at,
        )

    async def list_projects(
        self,
        session: AsyncSession,
        owner_id: str,
    ) -> list[CinematicProjectResponse]:
        result = await session.execute(
            select(ProjectORM.id)
            .where(
                ProjectORM.owner_id == owner_id,
                ProjectORM.deleted_at.is_(None),
                ProjectORM.production_profile["aspect_ratio"].astext == "16:9",
            )
            .order_by(ProjectORM.updated_at.desc())
        )
        return [
            await self.snapshot(session, project_id, owner_id)
            for project_id in result.scalars().all()
        ]

    async def decide_gate(
        self,
        session: AsyncSession,
        project_id: UUID,
        owner_id: str,
        gate: ApprovalGate,
        decision: ApprovalDecision,
        *,
        notes: str | None = None,
        artifact_ids: list[UUID] | None = None,
    ) -> CinematicProjectResponse:
        project = await self._get_owned(
            session,
            project_id,
            owner_id,
            for_update=True,
        )
        stage = ProductionStage(project.production_stage)
        expected_stage = GATE_STAGE[gate]
        if stage != expected_stage:
            raise AppError(
                code="INVALID_PRODUCTION_GATE",
                message=f"{gate.value} cannot be decided during {stage.value}.",
                status_code=409,
                details={
                    "current_stage": stage.value,
                    "expected_stage": expected_stage.value,
                },
            )

        await self._ensure_gate_ready(session, project, gate)
        artifacts = [
            item
            for item in await self._latest_artifacts(session, project.id)
            if ArtifactKind(item.kind) in GATE_KINDS[gate]
        ]
        if artifact_ids is not None:
            selected = set(artifact_ids)
            artifacts = [item for item in artifacts if item.id in selected]
            missing = selected - {item.id for item in artifacts}
            if missing:
                raise AppError(
                    code="ARTIFACT_NOT_AT_GATE",
                    message="One or more selected artifacts are not part of this gate.",
                    status_code=409,
                    details={"artifact_ids": [str(value) for value in missing]},
                )
        if not artifacts:
            raise AppError(
                code="GATE_HAS_NO_ARTIFACTS",
                message="This approval gate has no reviewable artifacts.",
                status_code=409,
            )

        for artifact in artifacts:
            artifact.state = (
                ArtifactState.APPROVED
                if decision == ApprovalDecision.APPROVED
                else ArtifactState.REJECTED
            )
            session.add(
                ProductionApprovalORM(
                    project_id=project.id,
                    gate=gate,
                    artifact_id=artifact.id,
                    artifact_hash=artifact.content_hash,
                    decision=decision,
                    notes=notes,
                    decided_by=owner_id,
                )
            )

        if decision == ApprovalDecision.REJECTED:
            self._record_event(
                session,
                project,
                event_type="production_gate_rejected",
                from_stage=stage,
                to_stage=stage,
                payload={"gate": gate.value, "notes": notes},
            )
            await session.flush()
            return await self.snapshot(session, project.id, owner_id)

        await self._advance_after_gate(session, project, gate)
        await self._advance_autopilot_until_blocked(session, project)
        await session.flush()
        return await self.snapshot(session, project.id, owner_id)

    async def queue_gate_approval(
        self,
        session: AsyncSession,
        project_id: UUID,
        owner_id: str,
        gate: ApprovalGate,
        *,
        notes: str | None = None,
        artifact_ids: list[UUID] | None = None,
    ) -> tuple[CinematicProjectResponse, UUID]:
        project = await self._get_owned(
            session,
            project_id,
            owner_id,
            for_update=True,
        )
        stage = ProductionStage(project.production_stage)
        expected_stage = GATE_STAGE[gate]
        if stage != expected_stage:
            raise AppError(
                code="INVALID_PRODUCTION_GATE",
                message=f"{gate.value} cannot be decided during {stage.value}.",
                status_code=409,
                details={
                    "current_stage": stage.value,
                    "expected_stage": expected_stage.value,
                },
            )

        operation = f"advance_{gate.value}_gate"
        existing_result = await session.execute(
            select(ProductionTaskORM)
            .where(
                ProductionTaskORM.project_id == project.id,
                ProductionTaskORM.operation == operation,
                ProductionTaskORM.status.in_({"queued", "running"}),
            )
            .order_by(ProductionTaskORM.created_at.desc())
            .limit(1)
        )
        existing = existing_result.scalar_one_or_none()
        if existing is not None:
            return await self.snapshot(session, project.id, owner_id), existing.id

        task = ProductionTaskORM(
            project_id=project.id,
            stage=stage,
            operation=operation,
            status="queued",
            provider="openai",
            purpose="orchestration",
            idempotency_key=f"{project.id}:{operation}:{uuid4()}",
            input_payload={
                "gate": gate.value,
                "notes": notes,
                "artifact_ids": [
                    str(artifact_id) for artifact_id in (artifact_ids or [])
                ],
            },
            output_payload={},
        )
        session.add(task)
        await session.flush()
        return await self.snapshot(session, project.id, owner_id), task.id

    async def revise_artifact(
        self,
        session: AsyncSession,
        project_id: UUID,
        owner_id: str,
        artifact_id: UUID,
        *,
        instruction: str,
        preserve: list[str],
        payload_patch: dict[str, Any],
    ) -> CinematicProjectResponse:
        project = await self._get_owned(session, project_id, owner_id)
        artifact = await session.get(ProductionArtifactORM, artifact_id)
        if not artifact or artifact.project_id != project.id:
            raise AppError(
                code="ARTIFACT_NOT_FOUND",
                message="Production artifact not found.",
                status_code=404,
            )
        kind = ArtifactKind(artifact.kind)
        model_by_kind: dict[ArtifactKind, type[Any]] = {
            ArtifactKind.CREATIVE_BRIEF: CreativeBrief,
            ArtifactKind.SCRIPT: CinematicScript,
            ArtifactKind.CHARACTER: CharacterSpec,
            ArtifactKind.LOCATION: LocationSpec,
            ArtifactKind.PROP: PropSpec,
            ArtifactKind.VISUAL_BIBLE: VisualBible,
            ArtifactKind.VOICE: VoiceProfile,
            ArtifactKind.SHOT: ShotSpec,
        }
        output_model = model_by_kind.get(kind)
        if output_model is None:
            raise AppError(
                code="ARTIFACT_REVISION_NOT_SUPPORTED",
                message=(
                    "Revise an individual shot or generated keyframe rather than "
                    f"the {kind.value.replace('_', ' ')} container."
                ),
                status_code=409,
            )
        current_payload = {
            key: value
            for key, value in (artifact.payload or {}).items()
            if key != "generation_metadata"
        }
        patched_payload = _merge_patch(current_payload, payload_patch)
        try:
            current_model = output_model.model_validate(patched_payload)
        except ValueError as error:
            raise AppError(
                code="INVALID_ARTIFACT_PATCH",
                message="The requested payload patch violates the production schema.",
                status_code=422,
                details={"reason": str(error)},
            ) from error
        draft = await cinematic_director.revise(
            current=current_model,
            instruction=instruction,
            preserve=preserve,
            output_model=output_model,
            fallback=lambda: self._deterministic_revision(
                kind,
                current_model,
                instruction,
            ),
        )
        revised_model = draft.value
        if hasattr(revised_model, "entity_id"):
            revised_model.entity_id = artifact.entity_id
        next_revision = artifact.revision + 1
        if kind in {
            ArtifactKind.CHARACTER,
            ArtifactKind.LOCATION,
            ArtifactKind.PROP,
        }:
            await self._regenerate_world_reference(
                session,
                project,
                kind=kind,
                model=revised_model,
                revision=next_revision,
            )
        payload = revised_model.model_dump(mode="json")
        payload["generation_metadata"] = {
            **draft.metadata(),
            "revision_instruction": instruction,
            "preserve": preserve,
        }
        artifact.state = ArtifactState.SUPERSEDED
        revised_artifact = await self._create_artifact(
            session,
            project.id,
            kind,
            artifact.entity_id,
            payload,
            parent_revision_id=artifact.id,
            created_by="director_revision",
        )
        if kind == ArtifactKind.SHOT:
            await self._refresh_storyboard_artifact(session, project)
        await self._invalidate_remote_video(session, project)
        stage = self._review_stage_for_kind(kind)
        before = ProductionStage(project.production_stage)
        project.production_stage = stage
        project.status = ProjectStatus.AWAITING_HUMAN_REVIEW
        self._record_event(
            session,
            project,
            event_type="production_artifact_revised",
            from_stage=before,
            to_stage=stage,
            payload={
                "artifact_id": str(artifact.id),
                "instruction": instruction,
                "preserve": preserve,
                "revised_artifact_id": str(revised_artifact.id),
            },
        )
        await session.flush()
        return await self.snapshot(session, project.id, owner_id)

    async def revise_provider_asset(
        self,
        session: AsyncSession,
        project_id: UUID,
        owner_id: str,
        *,
        scene_id: str,
        asset_id: str,
        instruction: str,
        expected_scene_version: int,
        expected_asset_version: int,
    ) -> CinematicProjectResponse:
        project = await self._get_owned(session, project_id, owner_id)
        if ProductionStage(
            project.production_stage
        ) != ProductionStage.STORYBOARD_REVIEW or not (
            project.production_profile or {}
        ).get("remote_anchor_review"):
            raise AppError(
                code="REMOTE_ASSET_NOT_REVIEWABLE",
                message="Generated keyframes can only be revised during their review.",
                status_code=409,
            )
        task = await self._remote_video_task(session, project.id)
        output = task.output_payload or {} if task else {}
        state = output.get("remote_state") or {}
        scene = next(
            (
                item
                for item in state.get("scenes") or []
                if str(item.get("scene_id")) == scene_id
            ),
            None,
        )
        asset = (state.get("assets") or {}).get(asset_id)
        if (
            not task
            or not scene
            or not asset
            or asset_id not in (scene.get("asset_ids") or [])
        ):
            raise AppError(
                code="REMOTE_ASSET_NOT_FOUND",
                message="The selected generated keyframe is unavailable.",
                status_code=404,
            )
        current_scene_version = int(scene.get("scene_version") or 1)
        current_asset_version = int(asset.get("current_version") or 1)
        if (
            current_scene_version != expected_scene_version
            or current_asset_version != expected_asset_version
        ):
            raise AppError(
                code="REMOTE_ASSET_VERSION_CONFLICT",
                message="The keyframe changed after it was loaded. Refresh and retry.",
                status_code=409,
                details={
                    "current_scene_version": current_scene_version,
                    "current_asset_version": current_asset_version,
                },
            )
        job_id = str(output.get("job_id") or "")
        try:
            await self.video_client.revise_scene_asset(
                job_id=job_id,
                scene_id=scene_id,
                asset_id=asset_id,
                instruction=instruction,
                expected_scene_version=expected_scene_version,
                expected_asset_version=expected_asset_version,
                idempotency_key=(
                    f"{project.id}:revise:{scene_id}:{asset_id}:"
                    f"v{expected_asset_version}:{_payload_hash({'i': instruction})[:12]}"
                ),
            )
        except (httpx.HTTPError, RuntimeError, ValueError) as error:
            raise self._provider_app_error(
                "The generated keyframe revision could not be started.",
                error,
            ) from error
        anchors = await self._latest_artifact(
            session,
            project.id,
            ArtifactKind.STORYBOARD,
            "provider_anchors",
        )
        if anchors:
            anchors.state = ArtifactState.SUPERSEDED
        task.status = "running"
        task.output_payload = {
            **output,
            "status": "revising_keyframe",
            "last_revision": {
                "scene_id": scene_id,
                "asset_id": asset_id,
                "from_version": expected_asset_version,
                "instruction": instruction,
            },
        }
        before = ProductionStage(project.production_stage)
        project.production_stage = ProductionStage.PREVIEW_GENERATION
        project.status = ProjectStatus.GENERATING_MEDIA
        profile = dict(project.production_profile or {})
        profile["remote_anchor_review"] = False
        project.production_profile = profile
        self._record_event(
            session,
            project,
            event_type="remote_keyframe_revision_requested",
            from_stage=before,
            to_stage=ProductionStage.PREVIEW_GENERATION,
            payload={
                "scene_id": scene_id,
                "asset_id": asset_id,
                "instruction": instruction,
            },
        )
        await session.flush()
        return await self.snapshot(session, project.id, owner_id)

    async def retry(
        self,
        session: AsyncSession,
        project_id: UUID,
        owner_id: str,
        *,
        instruction: str | None = None,
    ) -> CinematicProjectResponse:
        project = await self._get_owned(session, project_id, owner_id)
        task = await self._remote_video_task(session, project.id)
        if task and task.status == "needs_attention":
            output = task.output_payload or {}
            state = output.get("remote_state") or {}
            scenes = [
                item
                for item in state.get("scenes") or []
                if item.get("status") == "needs_attention"
            ]
            if not scenes:
                raise AppError(
                    code="NO_RETRYABLE_SCENES",
                    message="The provider did not report a retryable scene.",
                    status_code=409,
                )
            for scene in scenes:
                scene_id = str(scene["scene_id"])
                try:
                    await self.video_client.retry_scene_video(
                        job_id=str(output["job_id"]),
                        scene_id=scene_id,
                        instruction=instruction,
                        idempotency_key=(
                            f"{project.id}:manual-retry:{scene_id}:"
                            f"{len(scene.get('video_attempts') or []) + 1}"
                        ),
                    )
                except (httpx.HTTPError, RuntimeError, ValueError) as error:
                    raise self._provider_app_error(
                        f"The retry for {scene.get('title') or scene_id} failed.",
                        error,
                    ) from error
            task.status = "running"
            task.error = None
            project.production_stage = ProductionStage.FINAL_GENERATION
            project.status = ProjectStatus.GENERATING_MEDIA
        elif task and task.status == "failed":
            task.status = "superseded"
            await self._submit_remote_video(
                session,
                project,
                retry_token=str(task.id),
            )
            project.production_stage = ProductionStage.PREVIEW_GENERATION
            project.status = ProjectStatus.GENERATING_MEDIA
        else:
            failed_characters = [
                item
                for item in await self._tasks_by_operation(
                    session,
                    project.id,
                    "prepare_character_reference",
                )
                if item.status == "failed"
            ]
            if not failed_characters:
                raise AppError(
                    code="NO_RETRYABLE_PRODUCTION_STEP",
                    message="There is no failed provider step to retry.",
                    status_code=409,
                )
            self._require_service_resources("CHARACTER_SERVICE_TOKEN")
            for failed in failed_characters:
                character_id = str(
                    (failed.input_payload or {}).get("character_id") or ""
                )
                character = await self._latest_artifact(
                    session,
                    project.id,
                    ArtifactKind.CHARACTER,
                    character_id,
                )
                media = await self._latest_media_asset(
                    session,
                    project.id,
                    "character_sheet",
                    character_id,
                )
                if character is None or media is None:
                    continue
                path = local_cinematic_renderer.resolve_asset(media.storage_key)
                accepted = await self.asset_client.create_character_job(
                    image=path.read_bytes(),
                    mime_type=media.mime_type,
                    idempotency_key=(
                        f"{project.id}:character:{character_id}:retry:{failed.id}"
                    ),
                )
                retry_task = self._new_task(
                    project,
                    stage=ProductionStage.WORLD_REVIEW,
                    operation="prepare_character_reference",
                    provider="character_service",
                    purpose=GenerationPurpose.KEYFRAME,
                    input_payload={
                        "character_id": character_id,
                        "retry_of": str(failed.id),
                    },
                )
                retry_task.status = "running"
                retry_task.output_payload = {
                    "job_id": accepted.job_id,
                    "status": accepted.status,
                }
                session.add(retry_task)
                failed.status = "superseded"
            project.production_stage = ProductionStage.WORLD_REVIEW
            project.status = ProjectStatus.AWAITING_HUMAN_REVIEW
        self._record_event(
            session,
            project,
            event_type="production_retry_requested",
            from_stage=ProductionStage.NEEDS_ATTENTION,
            to_stage=ProductionStage(project.production_stage),
            payload={"instruction": instruction},
        )
        await self._advance_autopilot_until_blocked(session, project)
        await session.flush()
        return await self.snapshot(session, project.id, owner_id)

    @staticmethod
    def _deterministic_revision(
        kind: ArtifactKind,
        current: Any,
        instruction: str,
    ) -> Any:
        value = current.model_copy(deep=True)
        direction = instruction.strip()
        if kind == ArtifactKind.CREATIVE_BRIEF:
            value.logline = f"{value.logline} Creative adjustment: {direction}"
        elif kind == ArtifactKind.SCRIPT:
            value.beats[0].action = f"{value.beats[0].action} Direction: {direction}"
        elif kind == ArtifactKind.CHARACTER:
            value.identity_description = (
                f"{value.identity_description} Revised design direction: {direction}"
            )
        elif kind == ArtifactKind.LOCATION:
            value.geography = f"{value.geography} Revised set direction: {direction}"
        elif kind == ArtifactKind.PROP:
            value.story_function = (
                f"{value.story_function} Revised object direction: {direction}"
            )
        elif kind == ArtifactKind.VISUAL_BIBLE:
            value.camera_grammar.append(direction)
        elif kind == ArtifactKind.VOICE:
            value.description = f"{value.description} {direction}"
        elif kind == ArtifactKind.SHOT:
            value.prompt = f"{value.prompt}\n\nREQUESTED REVISION: {direction}"
            value.must.append(direction)
        return value

    async def _regenerate_world_reference(
        self,
        session: AsyncSession,
        project: ProjectORM,
        *,
        kind: ArtifactKind,
        model: Any,
        revision: int,
    ) -> None:
        bible = VisualBible.model_validate(
            await self._artifact_payload(
                session,
                project.id,
                ArtifactKind.VISUAL_BIBLE,
            )
        )
        if self.settings.cinematic_media_mode == "openai":
            self._require_service_resources("OPENAI_API_KEY")
        else:
            self._require_service_resources(
                "MEDIA_SERVICE_TOKEN",
                "CINEMATIC_WORKER_PROXY_TOKEN",
            )
        if kind == ArtifactKind.CHARACTER:
            portrait = await self.asset_client.generate_image(
                prompt=self._character_image_prompt(model, bible)
            )
            sheet = await self.asset_client.generate_image(
                prompt=self._character_sheet_prompt(model),
                references=[(portrait.content, portrait.mime_type)],
            )
            generated = [
                ("character_portrait", portrait),
                ("character_sheet", sheet),
            ]
        elif kind == ArtifactKind.LOCATION:
            generated = [
                (
                    "location_plate",
                    await self.asset_client.generate_image(
                        prompt=self._location_image_prompt(model, bible)
                    ),
                )
            ]
        else:
            generated = [
                (
                    "prop_reference",
                    await self.asset_client.generate_image(
                        prompt=self._prop_image_prompt(model, bible)
                    ),
                )
            ]
        for asset_type, image in generated:
            path, metadata = await asyncio.to_thread(
                local_cinematic_renderer.write_asset,
                project_id=project.id,
                category="world",
                name=f"{model.entity_id}-{asset_type}-v{revision}",
                suffix=".png",
                content=image.content,
            )
            await self._record_media_asset(
                session,
                project,
                asset_type=asset_type,
                entity_id=model.entity_id,
                path=path,
                mime_type=image.mime_type,
                metadata={
                    **metadata,
                    "provider": "gpt_image_2",
                    "model": image.model,
                    "request_id": image.request_id,
                    "usage": image.usage,
                    "revision": revision,
                },
            )
        if kind == ArtifactKind.CHARACTER:
            sheet_image = generated[-1][1]
            if self.settings.cinematic_media_mode == "openai":
                angle_grid = await self.asset_client.generate_image(
                    prompt=(
                        f"Create a cinematic six-angle turnaround grid for {model.name}. "
                        "Preserve the exact fictional identity and approved wardrobe from "
                        "the supplied sheet. Neutral background, no text, no extra people."
                    ),
                    references=[(sheet_image.content, sheet_image.mime_type)],
                )
                path, metadata = await asyncio.to_thread(
                    local_cinematic_renderer.write_asset,
                    project_id=project.id,
                    category="world",
                    name=f"{model.entity_id}-character-angle-grid-v{revision}",
                    suffix=".png",
                    content=angle_grid.content,
                )
                await self._record_media_asset(
                    session,
                    project,
                    asset_type="character_angle_grid",
                    entity_id=model.entity_id,
                    path=path,
                    mime_type=angle_grid.mime_type,
                    metadata={
                        **metadata,
                        "provider": "gpt_image_2",
                        "model": angle_grid.model,
                        "request_id": angle_grid.request_id,
                        "revision": revision,
                    },
                )
                task = self._new_task(
                    project,
                    stage=ProductionStage.WORLD_REVIEW,
                    operation="prepare_character_reference",
                    provider="gpt_image_2",
                    purpose=GenerationPurpose.KEYFRAME,
                    input_payload={
                        "character_id": model.entity_id,
                        "sheet_sha256": hashlib.sha256(sheet_image.content).hexdigest(),
                        "revision": revision,
                    },
                )
                task.status = "completed"
                task.output_payload = {
                    "request_id": angle_grid.request_id,
                    "angle_grid_sha256": metadata["sha256"],
                }
                session.add(task)
                model.provider_job_id = (
                    angle_grid.request_id or f"openai:{metadata['sha256'][:24]}"
                )
                model.reference_status = "approved"
                model.angle_grid_url = self._world_asset_url(
                    project.id,
                    "character_angle_grid",
                    model.entity_id,
                )
                self._assign_world_urls(project.id, kind, model)
                return
            self._require_service_resources("CHARACTER_SERVICE_TOKEN")
            character_job = await self.asset_client.create_character_job(
                image=sheet_image.content,
                mime_type=sheet_image.mime_type,
                idempotency_key=(
                    f"{project.id}:character:{model.entity_id}:v{revision}"
                ),
            )
            task = self._new_task(
                project,
                stage=ProductionStage.WORLD_REVIEW,
                operation="prepare_character_reference",
                provider="character_service",
                purpose=GenerationPurpose.KEYFRAME,
                input_payload={
                    "character_id": model.entity_id,
                    "sheet_sha256": hashlib.sha256(sheet_image.content).hexdigest(),
                    "revision": revision,
                },
            )
            task.status = "running"
            task.output_payload = {
                "job_id": character_job.job_id,
                "status": character_job.status,
            }
            session.add(task)
            model.provider_job_id = character_job.job_id
            model.reference_status = "generated"
            model.angle_grid_url = None
        self._assign_world_urls(project.id, kind, model)

    def _assign_world_urls(
        self,
        project_id: UUID,
        kind: ArtifactKind,
        model: Any,
    ) -> None:
        if kind == ArtifactKind.CHARACTER:
            model.preview_url = self._world_asset_url(
                project_id, "character_portrait", model.entity_id
            )
            model.character_sheet_url = self._world_asset_url(
                project_id, "character_sheet", model.entity_id
            )
        elif kind == ArtifactKind.LOCATION:
            model.preview_url = self._world_asset_url(
                project_id, "location_plate", model.entity_id
            )
        else:
            model.preview_url = self._world_asset_url(
                project_id, "prop_reference", model.entity_id
            )
            model.sheet_url = model.preview_url

    async def _refresh_storyboard_artifact(
        self,
        session: AsyncSession,
        project: ProjectORM,
    ) -> None:
        shots = [
            item
            for item in await self._latest_artifacts(session, project.id)
            if ArtifactKind(item.kind) == ArtifactKind.SHOT
        ]
        shots.sort(key=lambda item: int((item.payload or {}).get("sequence") or 0))
        current = await self._latest_artifact(
            session,
            project.id,
            ArtifactKind.STORYBOARD,
            "project",
        )
        if current:
            current.state = ArtifactState.SUPERSEDED
        payload = {
            **((current.payload or {}) if current else {}),
            "shot_ids": [item.entity_id for item in shots],
            "shot_versions": [
                {
                    "shot_id": item.entity_id,
                    "revision": item.revision,
                    "sha256": item.content_hash,
                }
                for item in shots
            ],
        }
        await self._create_artifact(
            session,
            project.id,
            ArtifactKind.STORYBOARD,
            "project",
            payload,
            parent_revision_id=current.id if current else None,
            created_by="shot_compiler_revision",
        )

    async def _invalidate_remote_video(
        self,
        session: AsyncSession,
        project: ProjectORM,
    ) -> None:
        task = await self._remote_video_task(session, project.id)
        if task and task.status != "superseded":
            task.status = "superseded"
        profile = dict(project.production_profile or {})
        profile["remote_anchor_review"] = False
        project.production_profile = profile

    async def master_path(
        self,
        session: AsyncSession,
        project_id: UUID,
        owner_id: str,
    ) -> Path:
        await self._get_owned(session, project_id, owner_id)
        artifact = await self._latest_artifact(
            session, project_id, ArtifactKind.DELIVERY, "project"
        )
        if not artifact:
            raise AppError(
                code="MASTER_NOT_READY",
                message="The cinematic master has not been assembled yet.",
                status_code=409,
            )
        local_path = (artifact.payload or {}).get("local_path")
        if not local_path:
            raise AppError(
                code="MASTER_NOT_AVAILABLE",
                message="The cinematic master is stored by an external provider.",
                status_code=409,
            )
        path = Path(local_path).resolve()
        allowed_root = local_cinematic_renderer.root
        if allowed_root not in path.parents or not path.is_file():
            raise AppError(
                code="MASTER_NOT_FOUND",
                message="The cinematic master file is unavailable.",
                status_code=404,
            )
        return path

    async def provider_package(
        self,
        session: AsyncSession,
        project_id: UUID,
        owner_id: str,
    ) -> VideoServicePackage:
        project = await self._get_owned(session, project_id, owner_id)
        return await self._compile_provider_package(session, project)

    async def _compile_provider_package(
        self,
        session: AsyncSession,
        project: ProjectORM,
    ) -> VideoServicePackage:
        latest = await self._latest_artifacts(session, project.id)
        by_kind: dict[ArtifactKind, list[ProductionArtifactORM]] = {}
        for artifact in latest:
            by_kind.setdefault(ArtifactKind(artifact.kind), []).append(artifact)
        required = {
            ArtifactKind.SCRIPT,
            ArtifactKind.CHARACTER,
            ArtifactKind.LOCATION,
            ArtifactKind.VISUAL_BIBLE,
            ArtifactKind.SHOT,
        }
        missing = sorted(item.value for item in required if not by_kind.get(item))
        if missing:
            raise AppError(
                code="PROVIDER_PACKAGE_NOT_READY",
                message="The production plan is not ready for media generation.",
                status_code=409,
                details={"missing_artifact_kinds": missing},
            )
        locations = [
            LocationSpec.model_validate(item.payload)
            for item in by_kind[ArtifactKind.LOCATION]
        ]
        props = [
            PropSpec.model_validate(item.payload)
            for item in by_kind.get(ArtifactKind.PROP, [])
        ]
        reference_assets = await self._provider_reference_assets(
            session,
            project.id,
            locations=locations,
            props=props,
        )
        return self.video_compiler.compile(
            project_id=project.id,
            title=project.title,
            script=CinematicScript.model_validate(
                by_kind[ArtifactKind.SCRIPT][0].payload
            ),
            characters=[
                CharacterSpec.model_validate(item.payload)
                for item in by_kind[ArtifactKind.CHARACTER]
            ],
            locations=locations,
            props=props,
            reference_assets=reference_assets,
            visual_bible=VisualBible.model_validate(
                by_kind[ArtifactKind.VISUAL_BIBLE][0].payload
            ),
            shots=[
                ShotSpec.model_validate(item.payload)
                for item in by_kind[ArtifactKind.SHOT]
            ],
        )

    async def _provider_reference_assets(
        self,
        session: AsyncSession,
        project_id: UUID,
        *,
        locations: list[LocationSpec],
        props: list[PropSpec],
    ) -> list[dict[str, Any]]:
        references: list[dict[str, Any]] = []
        specs = [
            *[
                ("location", "location_plate", item.entity_id, item.name)
                for item in locations
            ],
            *[("prop", "prop_reference", item.entity_id, item.name) for item in props],
        ]
        for kind, asset_type, entity_id, name in specs:
            media = await self._latest_media_asset(
                session,
                project_id,
                asset_type,
                entity_id,
            )
            if media is None:
                continue
            try:
                path = local_cinematic_renderer.resolve_asset(media.storage_key)
                content = path.read_bytes()
            except (FileNotFoundError, OSError):
                continue
            references.append(
                {
                    "entity_id": entity_id,
                    "name": name,
                    "kind": kind,
                    "mime_type": media.mime_type,
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "data_base64": base64.b64encode(content).decode("ascii"),
                }
            )
        return references

    async def sync(
        self,
        session: AsyncSession,
        project_id: UUID,
        owner_id: str,
    ) -> CinematicProjectResponse:
        project = await self._get_owned(session, project_id, owner_id)
        if self.settings.cinematic_media_mode == "services":
            await self._sync_character_reference(session, project)
            await self._sync_remote_video(session, project)
        elif self.settings.cinematic_media_mode == "openai":
            await self._sync_remote_video(session, project)
        await self._advance_autopilot_until_blocked(session, project)
        await session.flush()
        return await self.snapshot(session, project.id, owner_id)

    async def _advance_autopilot_until_blocked(
        self,
        session: AsyncSession,
        project: ProjectORM,
    ) -> None:
        profile = project.production_profile or {}
        if profile.get("autopilot_mode") != AutopilotMode.AUTOPILOT:
            return
        for _ in range(12):
            stage = ProductionStage(project.production_stage)
            gate = STAGE_GATE.get(stage)
            if gate is None:
                return
            try:
                await self._ensure_gate_ready(session, project, gate)
            except AppError as error:
                if error.status_code in {409, 425}:
                    return
                raise
            artifacts = [
                item
                for item in await self._latest_artifacts(session, project.id)
                if ArtifactKind(item.kind) in GATE_KINDS[gate]
            ]
            if not artifacts:
                return
            for artifact in artifacts:
                artifact.state = ArtifactState.APPROVED
                session.add(
                    ProductionApprovalORM(
                        project_id=project.id,
                        gate=gate,
                        artifact_id=artifact.id,
                        artifact_hash=artifact.content_hash,
                        decision=ApprovalDecision.APPROVED,
                        notes=(
                            "Autopilot approval after deterministic readiness and "
                            "version checks."
                        ),
                        decided_by=project.owner_id,
                    )
                )
            await self._advance_after_gate(session, project, gate)
        raise AppError(
            code="AUTOPILOT_LOOP_GUARD",
            message="Autopilot exceeded the maximum number of stage transitions.",
            status_code=500,
        )

    async def asset_path(
        self,
        session: AsyncSession,
        project_id: UUID,
        owner_id: str,
        asset_type: str,
        entity_id: str,
    ) -> tuple[Path, str]:
        await self._get_owned(session, project_id, owner_id)
        result = await session.execute(
            select(MediaAssetORM)
            .where(
                MediaAssetORM.project_id == project_id,
                MediaAssetORM.asset_type == asset_type,
                MediaAssetORM.metadata_["entity_id"].astext == _slug(entity_id),
            )
            .order_by(MediaAssetORM.created_at.desc())
            .limit(1)
        )
        asset = result.scalar_one_or_none()
        if not asset:
            raise AppError(
                code="PRODUCTION_ASSET_NOT_FOUND",
                message="Production asset not found.",
                status_code=404,
            )
        try:
            path = local_cinematic_renderer.resolve_asset(asset.storage_key)
        except FileNotFoundError as error:
            raise AppError(
                code="PRODUCTION_ASSET_MISSING",
                message="Production asset is unavailable.",
                status_code=404,
            ) from error
        return path, asset.mime_type

    async def provider_asset(
        self,
        session: AsyncSession,
        project_id: UUID,
        owner_id: str,
        job_id: str,
        asset_id: str,
        version: int | None,
    ) -> tuple[bytes, str]:
        project = await self._get_owned(session, project_id, owner_id)
        task = await self._remote_video_task(session, project.id)
        if not task or (task.output_payload or {}).get("job_id") != job_id:
            raise AppError(
                code="REMOTE_ASSET_NOT_FOUND",
                message="Remote production asset not found.",
                status_code=404,
            )
        remote_state = (task.output_payload or {}).get("remote_state") or {}
        known_assets = remote_state.get("assets") or {}
        if asset_id not in known_assets:
            raise AppError(
                code="REMOTE_ASSET_NOT_FOUND",
                message="Remote production asset not found.",
                status_code=404,
            )
        try:
            return await self.video_client.asset(
                job_id=job_id,
                asset_id=asset_id,
                version=version,
            )
        except (httpx.HTTPError, RuntimeError, ValueError) as error:
            raise self._provider_app_error(
                "The remote production asset could not be downloaded.",
                error,
            ) from error

    async def _advance_after_gate(
        self,
        session: AsyncSession,
        project: ProjectORM,
        gate: ApprovalGate,
    ) -> None:
        current = ProductionStage(project.production_stage)
        if gate == ApprovalGate.BRIEF:
            brief = CreativeBrief.model_validate(
                await self._artifact_payload(
                    session, project.id, ArtifactKind.CREATIVE_BRIEF
                )
            )
            source = await self._story_source(session, project.id)
            script_draft = await cinematic_director.draft_script(
                brief=brief,
                story=source,
                fallback=lambda: self._draft_script(
                    brief.model_dump(mode="json"),
                    source,
                ),
            )
            script_payload = script_draft.value.model_dump(mode="json")
            script_payload["generation_metadata"] = script_draft.metadata()
            await self._create_artifact(
                session,
                project.id,
                ArtifactKind.SCRIPT,
                "project",
                script_payload,
                created_by="script_agent",
            )
            target = ProductionStage.SCRIPT_REVIEW
        elif gate == ApprovalGate.SCRIPT:
            script = await self._artifact_payload(
                session, project.id, ArtifactKind.SCRIPT
            )
            await self._create_world(session, project, script)
            await self._approve_generated_world(session, project)
            await self._create_voices(session, project)
            target = ProductionStage.VOICE_REVIEW
        elif gate == ApprovalGate.WORLD:
            await self._create_voices(session, project)
            target = ProductionStage.VOICE_REVIEW
        elif gate == ApprovalGate.VOICE:
            if self.settings.cinematic_media_mode in {"services", "openai"}:
                await self._prepare_audio(session, project)
            await self._create_storyboard(session, project)
            target = ProductionStage.STORYBOARD_REVIEW
        elif gate == ApprovalGate.STORYBOARD:
            if self.settings.cinematic_media_mode in {"services", "openai"}:
                remote_task = await self._remote_video_task(session, project.id)
                if remote_task and remote_task.status == "awaiting_approval":
                    await self._approve_remote_anchors(
                        session,
                        project,
                        remote_task,
                    )
                    target = ProductionStage.FINAL_GENERATION
                    project.status = ProjectStatus.GENERATING_MEDIA
                elif remote_task is None or remote_task.status in {
                    "failed",
                    "superseded",
                }:
                    await self._submit_remote_video(session, project)
                    target = ProductionStage.PREVIEW_GENERATION
                    project.status = ProjectStatus.GENERATING_MEDIA
                else:
                    raise AppError(
                        code="REMOTE_VIDEO_NOT_REVIEWABLE",
                        message="The remote video job is not ready for this approval.",
                        status_code=409,
                        details={"task_status": remote_task.status},
                    )
            else:
                raise AppError(
                    code="CINEMATIC_MEDIA_MODE_INVALID",
                    message="Cinematic media must use the OpenAI provider.",
                    status_code=503,
                )
        elif gate == ApprovalGate.FINAL_CUT:
            target = ProductionStage.COMPLETED
            project.status = ProjectStatus.COMPLETED
            for artifact in await self._latest_artifacts(session, project.id):
                if ArtifactKind(artifact.kind) in GATE_KINDS[gate]:
                    artifact.state = ArtifactState.LOCKED
        else:
            raise AssertionError(f"Unsupported approval gate {gate}")

        project.production_stage = target
        self._record_event(
            session,
            project,
            event_type="production_gate_approved",
            from_stage=current,
            to_stage=target,
            payload={"gate": gate.value},
        )

    async def _approve_generated_world(
        self,
        session: AsyncSession,
        project: ProjectORM,
    ) -> None:
        """Lock generated world assets without stopping at a separate review gate."""
        await self._ensure_gate_ready(session, project, ApprovalGate.WORLD)
        artifacts = [
            item
            for item in await self._latest_artifacts(session, project.id)
            if ArtifactKind(item.kind) in GATE_KINDS[ApprovalGate.WORLD]
        ]
        if not artifacts:
            raise AppError(
                code="GATE_HAS_NO_ARTIFACTS",
                message="Character and world generation produced no reviewable assets.",
                status_code=409,
            )

        for artifact in artifacts:
            artifact.state = ArtifactState.APPROVED
            session.add(
                ProductionApprovalORM(
                    project_id=project.id,
                    gate=ApprovalGate.WORLD,
                    artifact_id=artifact.id,
                    artifact_hash=artifact.content_hash,
                    decision=ApprovalDecision.APPROVED,
                    notes=(
                        "World review skipped by workflow; generated cast and visual "
                        "assets were locked automatically."
                    ),
                    decided_by=project.owner_id,
                )
            )

    async def _create_world(
        self,
        session: AsyncSession,
        project: ProjectORM,
        script_payload: dict[str, Any],
    ) -> None:
        brief = CreativeBrief.model_validate(
            await self._artifact_payload(
                session,
                project.id,
                ArtifactKind.CREATIVE_BRIEF,
            )
        )
        script = CinematicScript.model_validate(script_payload)
        story = await self._story_source(session, project.id)
        world_draft = await cinematic_director.draft_world(
            brief=brief,
            script=script,
            story=story,
            fallback=self._draft_world,
        )
        world = world_draft.value
        metadata = world_draft.metadata()
        await self._prepare_world_media(session, project, world)
        artifacts: list[tuple[ArtifactKind, str, Any]] = [
            *[
                (ArtifactKind.CHARACTER, item.entity_id, item)
                for item in world.characters
            ],
            *[
                (ArtifactKind.LOCATION, item.entity_id, item)
                for item in world.locations
            ],
            *[(ArtifactKind.PROP, item.entity_id, item) for item in world.props],
            (ArtifactKind.VISUAL_BIBLE, "project", world.visual_bible),
        ]
        for kind, entity_id, model in artifacts:
            payload = model.model_dump(mode="json")
            payload["generation_metadata"] = metadata
            await self._create_artifact(
                session,
                project.id,
                kind,
                entity_id,
                payload,
                created_by="world_development_agent",
            )

    async def _prepare_world_media(
        self,
        session: AsyncSession,
        project: ProjectORM,
        world: WorldDraft,
    ) -> None:
        if self.settings.cinematic_media_mode == "openai":
            self._require_service_resources("OPENAI_API_KEY")
        else:
            self._require_service_resources(
                "MEDIA_SERVICE_TOKEN",
                "CINEMATIC_WORKER_PROXY_TOKEN",
                "CHARACTER_SERVICE_TOKEN",
            )
        first_pass: list[tuple[str, Any, str]] = [
            *[
                (
                    "character_portrait",
                    character,
                    self._character_image_prompt(character, world.visual_bible),
                )
                for character in world.characters
            ],
            *[
                (
                    "location_plate",
                    location,
                    self._location_image_prompt(location, world.visual_bible),
                )
                for location in world.locations
            ],
            *[
                (
                    "prop_reference",
                    prop,
                    self._prop_image_prompt(prop, world.visual_bible),
                )
                for prop in world.props
            ],
        ]
        image_slots = asyncio.Semaphore(4)

        async def generate_image(
            *,
            prompt: str,
            references: list[tuple[bytes, str]] | None = None,
        ) -> Any:
            async with image_slots:
                return await self.asset_client.generate_image(
                    prompt=prompt,
                    references=references,
                )

        try:
            first_images = await asyncio.gather(
                *[generate_image(prompt=prompt) for _, _, prompt in first_pass]
            )
        except (httpx.HTTPError, RuntimeError, ValueError) as error:
            raise self._provider_app_error(
                "The cinematic world references could not be generated.",
                error,
            ) from error

        portraits = {
            model.entity_id: image
            for (asset_type, model, _), image in zip(
                first_pass,
                first_images,
                strict=True,
            )
            if asset_type == "character_portrait"
        }
        try:
            character_sheets = await asyncio.gather(
                *[
                    generate_image(
                        prompt=self._character_sheet_prompt(character),
                        references=[
                            (
                                portraits[character.entity_id].content,
                                portraits[character.entity_id].mime_type,
                            )
                        ],
                    )
                    for character in world.characters
                ]
            )
        except (httpx.HTTPError, RuntimeError, ValueError) as error:
            raise self._provider_app_error(
                "The face-locked character sheets could not be generated.",
                error,
            ) from error

        generated: list[tuple[str, str, Any]] = [
            *[
                (asset_type, model.entity_id, image)
                for (asset_type, model, _), image in zip(
                    first_pass,
                    first_images,
                    strict=True,
                )
            ],
            *[
                ("character_sheet", character.entity_id, image)
                for character, image in zip(
                    world.characters,
                    character_sheets,
                    strict=True,
                )
            ],
        ]
        for asset_type, entity_id, image in generated:
            path, metadata = await asyncio.to_thread(
                local_cinematic_renderer.write_asset,
                project_id=project.id,
                category="world",
                name=f"{entity_id}-{asset_type}-v1",
                suffix=".png",
                content=image.content,
            )
            await self._record_media_asset(
                session,
                project,
                asset_type=asset_type,
                entity_id=entity_id,
                path=path,
                mime_type=image.mime_type,
                metadata={
                    **metadata,
                    "provider": "gpt_image_2",
                    "model": image.model,
                    "request_id": image.request_id,
                    "usage": image.usage,
                },
            )

        for character, sheet in zip(
            world.characters,
            character_sheets,
            strict=True,
        ):
            if self.settings.cinematic_media_mode == "openai":
                try:
                    angle_grid = await generate_image(
                        prompt=(
                            f"Create one clean cinematic character turnaround grid for "
                            f"{character.name}: front, three-quarter left, left profile, "
                            "three-quarter right, right profile, and back. Preserve the "
                            "exact fictional identity, face, hair, age, body proportions, "
                            "and wardrobe from the supplied approved character sheet. "
                            "Neutral studio background, consistent lighting, no labels, "
                            "no extra people."
                        ),
                        references=[(sheet.content, sheet.mime_type)],
                    )
                except (httpx.HTTPError, RuntimeError, ValueError) as error:
                    raise self._provider_app_error(
                        f"The multi-angle reference for {character.name} could not be generated.",
                        error,
                    ) from error
                path, metadata = await asyncio.to_thread(
                    local_cinematic_renderer.write_asset,
                    project_id=project.id,
                    category="world",
                    name=f"{character.entity_id}-character-angle-grid-v1",
                    suffix=".png",
                    content=angle_grid.content,
                )
                await self._record_media_asset(
                    session,
                    project,
                    asset_type="character_angle_grid",
                    entity_id=character.entity_id,
                    path=path,
                    mime_type=angle_grid.mime_type,
                    metadata={
                        **metadata,
                        "provider": "gpt_image_2",
                        "model": angle_grid.model,
                        "request_id": angle_grid.request_id,
                        "usage": angle_grid.usage,
                    },
                )
                task = self._new_task(
                    project,
                    stage=ProductionStage.WORLD_REVIEW,
                    operation="prepare_character_reference",
                    provider="gpt_image_2",
                    purpose=GenerationPurpose.KEYFRAME,
                    input_payload={
                        "character_id": character.entity_id,
                        "sheet_sha256": hashlib.sha256(sheet.content).hexdigest(),
                        "revision": 1,
                    },
                )
                task.status = "completed"
                task.output_payload = {
                    "request_id": angle_grid.request_id,
                    "angle_grid_sha256": metadata["sha256"],
                }
                session.add(task)
                character.provider_job_id = (
                    angle_grid.request_id or f"openai:{metadata['sha256'][:24]}"
                )
                character.reference_status = "approved"
                character.preview_url = self._world_asset_url(
                    project.id,
                    "character_portrait",
                    character.entity_id,
                )
                character.character_sheet_url = self._world_asset_url(
                    project.id,
                    "character_sheet",
                    character.entity_id,
                )
                character.angle_grid_url = self._world_asset_url(
                    project.id,
                    "character_angle_grid",
                    character.entity_id,
                )
                continue
            try:
                character_job = await self.asset_client.create_character_job(
                    image=sheet.content,
                    mime_type=sheet.mime_type,
                    idempotency_key=(
                        f"{project.id}:character:{character.entity_id}:v1"
                    ),
                )
            except (httpx.HTTPError, RuntimeError, ValueError) as error:
                raise self._provider_app_error(
                    f"The multi-angle reference for {character.name} could not start.",
                    error,
                ) from error
            task = self._new_task(
                project,
                stage=ProductionStage.WORLD_REVIEW,
                operation="prepare_character_reference",
                provider="character_service",
                purpose=GenerationPurpose.KEYFRAME,
                input_payload={
                    "character_id": character.entity_id,
                    "portrait_sha256": hashlib.sha256(
                        portraits[character.entity_id].content
                    ).hexdigest(),
                    "sheet_sha256": hashlib.sha256(sheet.content).hexdigest(),
                    "revision": 1,
                },
            )
            task.status = "running"
            task.output_payload = {
                "job_id": character_job.job_id,
                "status": character_job.status,
            }
            session.add(task)
            character.provider_job_id = character_job.job_id
            character.reference_status = "generated"
            character.preview_url = self._world_asset_url(
                project.id,
                "character_portrait",
                character.entity_id,
            )
            character.character_sheet_url = self._world_asset_url(
                project.id,
                "character_sheet",
                character.entity_id,
            )
        for location in world.locations:
            location.preview_url = self._world_asset_url(
                project.id,
                "location_plate",
                location.entity_id,
            )
        for prop in world.props:
            prop.preview_url = self._world_asset_url(
                project.id,
                "prop_reference",
                prop.entity_id,
            )
            prop.sheet_url = prop.preview_url

    @staticmethod
    def _draft_world() -> WorldDraft:
        character = CharacterSpec(
            entity_id="char_protagonist",
            name="The Protagonist",
            narrative_role="protagonist",
            identity_description=(
                "A distinctive fictional performer with an expressive, readable face "
                "and a grounded screen presence."
            ),
            immutable_traits=[
                "same facial structure in every shot",
                "same hair silhouette",
                "same apparent age",
            ],
            wardrobe_states=["hero wardrobe — clean", "hero wardrobe — story-worn"],
            performance_notes=[
                "restrained physicality",
                "emotion communicated through gaze before gesture",
            ],
            prohibited_drift=[
                "no face substitution",
                "no wardrobe redesign",
                "no unexplained age change",
            ],
        )
        location = LocationSpec(
            entity_id="loc_primary",
            name="Primary Story World",
            geography=(
                "A legible cinematic environment with a foreground threshold, "
                "central action zone, and a persistent background landmark."
            ),
            landmarks=["entry threshold", "central action zone", "distant landmark"],
            palette=["charcoal", "weathered umber", "restrained crimson accent"],
            lighting_states=["soft directional dawn", "motivated practical night"],
            prohibited_drift=[
                "landmarks do not swap sides",
                "entry remains screen-left",
                "palette remains restrained",
            ],
        )
        prop = PropSpec(
            entity_id="prop_story_token",
            name="Story Token",
            story_function="Carries the protagonist's choice across the film.",
            materials=["aged metal", "worn leather"],
            continuity_states=["unclaimed", "held in right hand", "released"],
        )
        visual = VisualBible(
            palette=["near-black", "weathered warm neutral", "single crimson accent"],
            contrast="deep blacks with protected facial detail",
            lighting_grammar=[
                "one motivated key source",
                "negative fill for shape",
                "practical light must belong to the location",
            ],
            camera_grammar=[
                "composed locked frames before movement",
                "slow movement only when story state changes",
                "respect screen direction and the 30-degree rule",
            ],
            texture=[
                "subtle film grain",
                "natural material detail",
                "no digital gloss",
            ],
            negative_style_rules=[
                "no generic neon sci-fi treatment",
                "no excessive shallow depth of field",
                "no text or logos in generated footage",
            ],
        )
        return WorldDraft(
            characters=[character],
            locations=[location],
            props=[prop],
            visual_bible=visual,
        )

    async def _create_voices(
        self,
        session: AsyncSession,
        project: ProjectORM,
    ) -> None:
        characters = [
            artifact
            for artifact in await self._latest_artifacts(session, project.id)
            if ArtifactKind(artifact.kind) == ArtifactKind.CHARACTER
        ]
        for artifact in characters:
            character = CharacterSpec.model_validate(artifact.payload)
            voice = VoiceProfile(
                entity_id=f"voice_{_slug(character.name)}",
                character_entity_id=character.entity_id,
                character_name=character.name,
                description=(
                    "Grounded adult voice; intimate microphone presence; controlled "
                    "breath; emotional detail without theatrical exaggeration."
                ),
                delivery_rules=[
                    "allow short reflective pauses",
                    "do not rush the final word of a beat",
                    "keep intensity below shouting unless explicitly scripted",
                ],
            )
            await self._create_artifact(
                session,
                project.id,
                ArtifactKind.VOICE,
                voice.entity_id,
                voice.model_dump(mode="json"),
                created_by="voice_casting_agent",
            )

    async def _ensure_gate_ready(
        self,
        session: AsyncSession,
        project: ProjectORM,
        gate: ApprovalGate,
    ) -> None:
        if gate == ApprovalGate.FINAL_CUT:
            delivery = await self._latest_artifact(
                session,
                project.id,
                ArtifactKind.DELIVERY,
                "project",
            )
            if delivery is None:
                raise AppError(
                    code="FINAL_CUT_NOT_READY",
                    message="The conformed delivery master is not ready.",
                    status_code=409,
                )
            return
        if self.settings.cinematic_media_mode not in {"services", "openai"}:
            return
        if gate == ApprovalGate.WORLD:
            if self.settings.cinematic_media_mode == "services":
                await self._sync_character_reference(session, project)
            tasks = await self._tasks_by_operation(
                session,
                project.id,
                "prepare_character_reference",
            )
            character_count = len(
                [
                    item
                    for item in await self._latest_artifacts(session, project.id)
                    if ArtifactKind(item.kind) == ArtifactKind.CHARACTER
                ]
            )
            completed = [task for task in tasks if task.status == "completed"]
            if character_count == 0 or len(completed) < character_count:
                raise AppError(
                    code="CHARACTER_REFERENCE_NOT_READY",
                    message=(
                        "One or more multi-angle character references are still "
                        "being prepared. Orpheus will refresh them automatically."
                    ),
                    status_code=409,
                    details={
                        "characters_total": character_count,
                        "characters_ready": len(completed),
                        "task_statuses": [task.status for task in tasks],
                    },
                )
            return
        if gate == ApprovalGate.STORYBOARD and (project.production_profile or {}).get(
            "remote_anchor_review"
        ):
            task = await self._remote_video_task(session, project.id)
            state = (task.output_payload or {}).get("remote_state") if task else {}
            scenes = (state or {}).get("scenes") or []
            assets = (state or {}).get("assets") or {}
            invalid = [
                str(scene.get("scene_id"))
                for scene in scenes
                if scene.get("status") == "awaiting_approval"
                and (
                    not scene.get("asset_ids")
                    or any(
                        not (assets.get(asset_id) or {}).get("versions")
                        for asset_id in scene.get("asset_ids") or []
                    )
                )
            ]
            if not task or task.status != "awaiting_approval" or not scenes or invalid:
                raise AppError(
                    code="REMOTE_ANCHORS_NOT_READY",
                    message="Generated keyframes are not ready for exact-version approval.",
                    status_code=409,
                    details={"invalid_scenes": invalid},
                )

    async def _sync_character_reference(
        self,
        session: AsyncSession,
        project: ProjectORM,
    ) -> None:
        tasks = await self._tasks_by_operation(
            session,
            project.id,
            "prepare_character_reference",
        )
        for task in tasks:
            await self._sync_character_reference_task(session, project, task)

    async def _sync_character_reference_task(
        self,
        session: AsyncSession,
        project: ProjectORM,
        task: ProductionTaskORM,
    ) -> None:
        if not task or task.status in {"completed", "failed", "superseded"}:
            return
        job_id = str((task.output_payload or {}).get("job_id") or "")
        if not job_id:
            task.status = "failed"
            task.error = "Character task has no provider job ID."
            return
        try:
            state = await self.asset_client.character_status(job_id)
        except (httpx.HTTPError, RuntimeError, ValueError) as error:
            task.output_payload = {
                **(task.output_payload or {}),
                "last_poll_error": type(error).__name__,
            }
            return
        task.output_payload = {
            **(task.output_payload or {}),
            "status": state.status,
            "stage": state.stage,
            "costs": state.costs,
        }
        task.actual_cost_usd = float(state.costs.get("total_observed_usd") or 0)
        if state.status in {"failed", "cancelled", "deleted"}:
            task.status = "failed"
            task.error = str(
                (state.error or {}).get("message")
                or "Character reference generation failed."
            )
            project.production_stage = ProductionStage.NEEDS_ATTENTION
            project.status = ProjectStatus.FAILED
            return
        if state.status not in {"completed", "completed_with_warnings"}:
            task.status = "running"
            return

        character_artifact = await self._latest_artifact(
            session,
            project.id,
            ArtifactKind.CHARACTER,
            str((task.input_payload or {}).get("character_id") or ""),
        )
        if not character_artifact:
            task.status = "failed"
            task.error = "Character artifact is missing."
            return
        character = CharacterSpec.model_validate(character_artifact.payload)
        try:
            angle_grid, mime_type = await self.asset_client.character_asset(
                job_id=job_id,
                asset_name="angle_grid",
            )
        except (httpx.HTTPError, RuntimeError, ValueError) as error:
            task.output_payload = {
                **(task.output_payload or {}),
                "last_asset_error": type(error).__name__,
            }
            return
        path, metadata = await asyncio.to_thread(
            local_cinematic_renderer.write_asset,
            project_id=project.id,
            category="world",
            name=f"{character.entity_id}-angle-grid",
            suffix=".png",
            content=angle_grid,
        )
        await self._record_media_asset(
            session,
            project,
            asset_type="character_angle_grid",
            entity_id=character.entity_id,
            path=path,
            mime_type=mime_type,
            metadata={
                **metadata,
                "provider": "character_service",
                "provider_job_id": job_id,
                "missing_angles": state.missing_angles,
            },
        )
        character.reference_status = "approved"
        character.angle_grid_url = self._world_asset_url(
            project.id,
            "character_angle_grid",
            character.entity_id,
        )
        payload = character.model_dump(mode="json")
        payload["generation_metadata"] = (character_artifact.payload or {}).get(
            "generation_metadata", {}
        )
        character_artifact.state = ArtifactState.SUPERSEDED
        await self._create_artifact(
            session,
            project.id,
            ArtifactKind.CHARACTER,
            character.entity_id,
            payload,
            parent_revision_id=character_artifact.id,
            created_by="character_service_adapter",
        )
        task.status = "completed"
        task.output_payload = {
            **(task.output_payload or {}),
            "angle_grid_sha256": metadata["sha256"],
        }
        project.actual_cost_usd = (project.actual_cost_usd or 0) + task.actual_cost_usd

    async def _prepare_audio(
        self,
        session: AsyncSession,
        project: ProjectORM,
    ) -> None:
        profile = project.production_profile or {}
        if profile.get("narration_mode") == "silent":
            return
        if self.settings.cinematic_media_mode == "openai":
            self._require_service_resources("OPENAI_API_KEY")
        else:
            self._require_service_resources("AUDIO_SERVICE_TOKEN")
        script = CinematicScript.model_validate(
            await self._artifact_payload(
                session,
                project.id,
                ArtifactKind.SCRIPT,
            )
        )
        voices = [
            VoiceProfile.model_validate(item.payload)
            for item in await self._latest_artifacts(session, project.id)
            if ArtifactKind(item.kind) == ArtifactKind.VOICE
        ]
        audio_script = self._compile_audio_script(script, voices)
        request_sha256 = hashlib.sha256(audio_script.encode("utf-8")).hexdigest()
        existing = await self._latest_task(
            session,
            project.id,
            "render_cinematic_audio",
        )
        if (
            existing
            and existing.status == "completed"
            and (existing.input_payload or {}).get("request_sha256") == request_sha256
        ):
            return
        task = self._new_task(
            project,
            stage=ProductionStage.VOICE_REVIEW,
            operation="render_cinematic_audio",
            provider=(
                "openai_tts"
                if self.settings.cinematic_media_mode == "openai"
                else "elevenlabs"
            ),
            purpose=GenerationPurpose.FINAL,
            input_payload={
                "request_sha256": request_sha256,
                "music": True,
            },
        )
        task.status = "running"
        session.add(task)
        try:
            render = await self.audio_client.render(
                script=audio_script,
                music=self.settings.cinematic_media_mode != "openai",
            )
            if render.content is not None:
                audio_content, audio_mime = render.content, render.mime_type
            else:
                audio_content, audio_mime = await self.audio_client.asset(
                    render.audio_url
                )
        except (httpx.HTTPError, RuntimeError, ValueError) as error:
            task.status = "failed"
            task.error = type(error).__name__
            raise self._provider_app_error(
                "Cinematic audio generation failed.",
                error,
            ) from error

        audio_suffix = ".wav" if "wav" in audio_mime else ".mp3"
        audio_path, audio_metadata = await asyncio.to_thread(
            local_cinematic_renderer.write_asset,
            project_id=project.id,
            category="audio",
            name="final-mix",
            suffix=audio_suffix,
            content=audio_content,
        )
        await self._record_media_asset(
            session,
            project,
            asset_type="audio_master",
            entity_id="project",
            path=audio_path,
            mime_type=audio_mime,
            metadata={
                **audio_metadata,
                "provider": (
                    "openai_tts"
                    if self.settings.cinematic_media_mode == "openai"
                    else "elevenlabs"
                ),
                "provider_job_id": render.job_id,
                "duration_seconds": render.duration_seconds,
                "has_music": render.has_music,
            },
        )
        audio_artifact = await self._create_artifact(
            session,
            project.id,
            ArtifactKind.AUDIO,
            "project",
            {
                "provider": (
                    "openai_tts"
                    if self.settings.cinematic_media_mode == "openai"
                    else "elevenlabs"
                ),
                "provider_job_id": render.job_id,
                "duration_seconds": render.duration_seconds,
                "has_music": render.has_music,
                "voices": render.voices,
                "audio_url": self._world_asset_url(
                    project.id,
                    "audio_master",
                    "project",
                ),
                "sha256": audio_metadata["sha256"],
            },
            created_by="audio_service_adapter",
        )
        captions_artifact_id: str | None = None
        if render.captions_url:
            captions_content, captions_mime = await self.audio_client.asset(
                render.captions_url
            )
            captions_path, captions_metadata = await asyncio.to_thread(
                local_cinematic_renderer.write_asset,
                project_id=project.id,
                category="audio",
                name="captions",
                suffix=".srt",
                content=captions_content,
            )
            await self._record_media_asset(
                session,
                project,
                asset_type="captions",
                entity_id="project",
                path=captions_path,
                mime_type=captions_mime,
                metadata={
                    **captions_metadata,
                    "provider": "elevenlabs",
                },
            )
            captions_artifact = await self._create_artifact(
                session,
                project.id,
                ArtifactKind.CAPTIONS,
                "project",
                {
                    "format": "srt",
                    "captions": render.captions,
                    "cue_sheet": render.cue_sheet,
                    "captions_url": self._world_asset_url(
                        project.id,
                        "captions",
                        "project",
                    ),
                    "sha256": captions_metadata["sha256"],
                },
                created_by="audio_service_adapter",
            )
            captions_artifact_id = str(captions_artifact.id)
        task.status = "completed"
        task.output_payload = {
            "artifact_id": str(audio_artifact.id),
            "captions_artifact_id": captions_artifact_id,
            "provider_job_id": render.job_id,
            "duration_seconds": render.duration_seconds,
        }

    async def _submit_remote_video(
        self,
        session: AsyncSession,
        project: ProjectORM,
        *,
        retry_token: str | None = None,
    ) -> None:
        if self.settings.cinematic_media_mode == "openai":
            self._require_service_resources("OPENAI_API_KEY")
        else:
            self._require_service_resources("MEDIA_SERVICE_TOKEN")
        package = await self._compile_provider_package(session, project)
        if not package.ready:
            raise AppError(
                code="PROVIDER_PACKAGE_BLOCKED",
                message="The approved production package has unresolved blockers.",
                status_code=409,
                details={"blockers": package.blockers},
            )
        storyboard = await self._latest_artifact(
            session,
            project.id,
            ArtifactKind.STORYBOARD,
            "project",
        )
        if not storyboard:
            raise AppError(
                code="STORYBOARD_MISSING",
                message="The approved storyboard is missing.",
                status_code=409,
            )
        idempotency_key = (
            f"{project.id}:remote-video:"
            f"{_payload_hash(package.request)[:24]}:"
            f"{storyboard.content_hash[:12]}"
            f"{f':retry:{retry_token}' if retry_token else ''}"
        )
        task = self._new_task(
            project,
            stage=ProductionStage.PREVIEW_GENERATION,
            operation="orchestrate_remote_video",
            provider=(
                "sora_2_pro"
                if self.settings.cinematic_media_mode == "openai"
                else "orpheus_video_service"
            ),
            purpose=GenerationPurpose.FINAL,
            input_payload={
                "package_sha256": _payload_hash(package.request),
                "reference_assets": [
                    {key: value for key, value in item.items() if key != "data_base64"}
                    for item in (
                        package.request.get("project", {}).get(
                            "reference_assets",
                            [],
                        )
                    )
                ],
                "trim_plan": [
                    item.model_dump(mode="json") for item in package.trim_plan
                ],
            },
        )
        task.idempotency_key = idempotency_key
        task.status = "running"
        session.add(task)
        try:
            accepted = await self.video_client.create_job(
                package,
                idempotency_key=idempotency_key,
            )
        except (httpx.HTTPError, RuntimeError, ValueError) as error:
            task.status = "failed"
            task.error = type(error).__name__
            raise self._provider_app_error(
                "The cinematic video job could not be submitted.",
                error,
            ) from error
        task.output_payload = {
            "job_id": str(accepted["job_id"]),
            "status": str(accepted.get("status") or "accepted"),
            "status_url": accepted.get("status_url"),
            "provider_id": package.provider_id,
            "openai_videos": accepted.get("openai_videos") or [],
            "trim_plan": [item.model_dump(mode="json") for item in package.trim_plan],
            "target_duration_seconds": package.target_duration_seconds,
            "generation_duration_seconds": package.generation_duration_seconds,
        }

    async def _approve_remote_anchors(
        self,
        session: AsyncSession,
        project: ProjectORM,
        task: ProductionTaskORM,
    ) -> None:
        output = task.output_payload or {}
        job_id = str(output.get("job_id") or "")
        state = output.get("remote_state") or {}
        assets = state.get("assets") or {}
        scenes = state.get("scenes") or []
        if not job_id or not scenes:
            raise AppError(
                code="REMOTE_ANCHORS_MISSING",
                message="Remote keyframes are not available for approval.",
                status_code=409,
            )
        for scene in scenes:
            if scene.get("status") != "awaiting_approval":
                continue
            approval_assets: list[dict[str, Any]] = []
            for asset_id in scene.get("asset_ids") or []:
                asset = assets.get(asset_id)
                if not asset:
                    continue
                current_version = int(asset.get("current_version") or 1)
                version = next(
                    (
                        item
                        for item in asset.get("versions") or []
                        if int(item.get("version") or 0) == current_version
                    ),
                    None,
                )
                if not version:
                    continue
                approval_assets.append(
                    {
                        "asset_id": asset_id,
                        "version": current_version,
                        "sha256": version["sha256"],
                    }
                )
            if not approval_assets:
                raise AppError(
                    code="REMOTE_ANCHORS_MISSING",
                    message=f"{scene.get('title', 'Scene')} has no keyframes.",
                    status_code=409,
                )
            await self.video_client.approve_scene(
                job_id=job_id,
                scene_id=str(scene["scene_id"]),
                scene_version=int(scene.get("scene_version") or 1),
                assets=approval_assets,
                actor_id=str(project.owner_id),
                idempotency_key=(
                    f"{project.id}:approve:{scene['scene_id']}:"
                    f"{scene.get('scene_version', 1)}"
                ),
                audio_version=(
                    int(
                        (assets.get(scene.get("audio_asset_id")) or {}).get(
                            "current_version"
                        )
                        or 1
                    )
                    if scene.get("audio_asset_id")
                    else None
                ),
            )
        task.status = "running"
        task.output_payload = {
            **output,
            "status": "generating_videos",
            "anchors_approved": True,
        }
        profile = dict(project.production_profile or {})
        profile["remote_anchor_review"] = False
        project.production_profile = profile

    async def _create_storyboard(
        self,
        session: AsyncSession,
        project: ProjectORM,
    ) -> None:
        script = CinematicScript.model_validate(
            await self._artifact_payload(session, project.id, ArtifactKind.SCRIPT)
        )
        latest = await self._latest_artifacts(session, project.id)
        characters = sorted(
            [
                CharacterSpec.model_validate(item.payload)
                for item in latest
                if ArtifactKind(item.kind) == ArtifactKind.CHARACTER
            ],
            key=lambda item: item.entity_id,
        )
        locations = sorted(
            [
                LocationSpec.model_validate(item.payload)
                for item in latest
                if ArtifactKind(item.kind) == ArtifactKind.LOCATION
            ],
            key=lambda item: item.entity_id,
        )
        props = sorted(
            [
                PropSpec.model_validate(item.payload)
                for item in latest
                if ArtifactKind(item.kind) == ArtifactKind.PROP
            ],
            key=lambda item: item.entity_id,
        )
        voices = {
            item.character_entity_id: item
            for item in (
                VoiceProfile.model_validate(artifact.payload)
                for artifact in latest
                if ArtifactKind(artifact.kind) == ArtifactKind.VOICE
            )
        }
        bible = VisualBible.model_validate(
            next(
                item.payload
                for item in latest
                if ArtifactKind(item.kind) == ArtifactKind.VISUAL_BIBLE
            )
        )
        if not characters or not locations:
            raise AppError(
                code="WORLD_LIBRARY_INCOMPLETE",
                message="The storyboard needs at least one character and location.",
                status_code=409,
            )
        camera_patterns = [
            ("wide", "eye level", 35, "locked frame"),
            ("medium", "three-quarter", 50, "slow lateral track"),
            ("close-up", "eye level", 75, "subtle push in"),
            ("medium wide", "low angle", 32, "measured handheld drift"),
            ("close-up", "eye level", 85, "locked frame"),
        ]
        shots: list[ShotSpec] = []
        previous = ["opening continuity state"]
        prior_location = locations[0]
        for index, beat in enumerate(script.beats, start=1):
            size, angle, lens, movement = camera_patterns[
                (index - 1) % len(camera_patterns)
            ]
            beat_text = " ".join(
                [
                    beat.title,
                    beat.action,
                    beat.narration or "",
                    *[
                        " ".join(str(value) for value in turn.values())
                        for turn in beat.dialogue
                    ],
                ]
            ).lower()
            requested_characters = {value.lower() for value in beat.character_names}
            shot_characters = [
                item
                for item in characters
                if item.name.lower() in requested_characters
                or item.name.lower() in beat_text
            ]
            if not shot_characters:
                shot_characters = [
                    next(
                        (
                            item
                            for item in characters
                            if "protagonist" in item.narrative_role.lower()
                        ),
                        characters[0],
                    )
                ]
            requested_location = (beat.location_name or "").lower()
            shot_location = next(
                (
                    item
                    for item in locations
                    if item.name.lower() == requested_location
                    or item.name.lower() in beat_text
                ),
                prior_location,
            )
            prior_location = shot_location
            requested_props = {value.lower() for value in beat.prop_names}
            shot_props = [
                item
                for item in props
                if item.name.lower() in requested_props
                or item.name.lower() in beat_text
            ]
            if not shot_props and len(props) == 1:
                shot_props = props
            continuity_out = [
                f"emotional state resolves to {beat.emotional_state}",
                f"location remains {shot_location.name}",
                *[
                    f"{item.name} state remains {item.continuity_states[-1]}"
                    for item in shot_props
                ],
            ]
            shot = ShotSpec(
                entity_id=f"shot_{index:03d}",
                sequence=index,
                scene_beat_sequence=beat.sequence,
                title=beat.title,
                story_function=beat.story_function,
                duration_seconds=beat.duration_seconds,
                character_ids=[item.entity_id for item in shot_characters],
                location_id=shot_location.entity_id,
                prop_ids=[item.entity_id for item in shot_props],
                action_beats=[
                    ShotBeat(at_seconds=0.0, action=beat.action),
                    ShotBeat(
                        at_seconds=max(0.5, beat.duration_seconds * 0.65),
                        action=f"Settle into {beat.emotional_state} without a cut.",
                    ),
                ],
                shot_size=size,
                camera_angle=angle,
                lens_mm=lens,
                camera_movement=movement,
                lighting="motivated directional key with restrained crimson practical",
                continuity_in=previous,
                continuity_out=continuity_out,
                must=[
                    "preserve every approved character identity",
                    "preserve location landmarks and screen direction",
                    "show exactly one primary action",
                ],
                may_vary=["micro-expression", "background atmospheric motion"],
                must_not=[
                    "no unlisted people",
                    "no wardrobe change",
                    "no prop hand swap",
                    "no internal cut",
                    "no text",
                ],
                prompt=self._compile_shot_prompt(
                    beat,
                    size,
                    angle,
                    lens,
                    movement,
                    characters=shot_characters,
                    location=shot_location,
                    props=shot_props,
                    voices=voices,
                    bible=bible,
                ),
            )
            previous = continuity_out
            shots.append(shot)
            await self._create_artifact(
                session,
                project.id,
                ArtifactKind.SHOT,
                shot.entity_id,
                shot.model_dump(mode="json"),
                created_by="shot_compiler",
            )

        storyboard = {
            "title": script.title,
            "duration_seconds": script.total_duration_seconds,
            "shot_ids": [shot.entity_id for shot in shots],
            "approval_summary": (
                "Identity, geography, coverage, timing, and edit points are ready "
                "for motion testing."
            ),
            "estimated_generation_cost_usd": round(len(shots) * 1.75, 2),
        }
        project.estimated_cost_usd = storyboard["estimated_generation_cost_usd"]
        self._enforce_budget(project)
        await self._create_artifact(
            session,
            project.id,
            ArtifactKind.STORYBOARD,
            "project",
            storyboard,
            created_by="shot_compiler",
        )

    async def _sync_remote_video(
        self,
        session: AsyncSession,
        project: ProjectORM,
    ) -> None:
        task = await self._remote_video_task(session, project.id)
        if not task or task.status in {"completed", "failed", "superseded"}:
            return
        output = task.output_payload or {}
        job_id = str(output.get("job_id") or "")
        if not job_id:
            task.status = "failed"
            task.error = "Remote video task has no provider job ID."
            return
        try:
            if self.settings.cinematic_media_mode == "openai":
                state = await self.video_client.status(
                    job_id,
                    openai_videos=output.get("openai_videos") or [],
                )
            else:
                state = await self.video_client.status(job_id)
        except (httpx.HTTPError, RuntimeError, ValueError) as error:
            task.output_payload = {
                **output,
                "last_poll_error": type(error).__name__,
            }
            return

        remote_status = str(state.get("status") or "unknown")
        task.output_payload = {
            **output,
            "status": remote_status,
            "remote_state": state,
            "openai_videos": state.get("openai_videos")
            or output.get("openai_videos")
            or [],
        }
        costs = state.get("costs") or {}
        task.actual_cost_usd = float(costs.get("total_observed_usd") or 0)
        if remote_status in {"failed", "cancelled"}:
            task.status = "failed"
            task.error = str(
                (state.get("error") or {}).get("message")
                or f"Remote video job {remote_status}."
            )
            project.production_stage = ProductionStage.NEEDS_ATTENTION
            project.status = ProjectStatus.FAILED
            return
        if remote_status == "needs_attention":
            task.status = "needs_attention"
            project.production_stage = ProductionStage.NEEDS_ATTENTION
            project.status = ProjectStatus.REVISION_REQUIRED
            return
        if remote_status == "blocked_characters":
            try:
                await self.video_client.resume(
                    job_id=job_id,
                    idempotency_key=(
                        f"{project.id}:resume-video:{state.get('state_version') or 1}"
                    ),
                )
            except (httpx.HTTPError, RuntimeError, ValueError) as error:
                task.output_payload = {
                    **(task.output_payload or {}),
                    "last_resume_error": type(error).__name__,
                }
                return
            task.status = "running"
            project.production_stage = ProductionStage.PREVIEW_GENERATION
            project.status = ProjectStatus.GENERATING_MEDIA
            return
        if remote_status == "awaiting_scene_approval":
            if await self._attach_remote_scene_audio(
                session,
                project,
                task,
                state,
            ):
                task.status = "running"
                project.production_stage = ProductionStage.PREVIEW_GENERATION
                project.status = ProjectStatus.GENERATING_MEDIA
                return
            state_version = int(state.get("state_version") or 1)
            if output.get("anchor_state_version") != state_version:
                current = await self._latest_artifact(
                    session,
                    project.id,
                    ArtifactKind.STORYBOARD,
                    "provider_anchors",
                )
                if current:
                    current.state = ArtifactState.SUPERSEDED
                anchor_payload = self._remote_anchor_payload(
                    project.id,
                    job_id,
                    state,
                )
                await self._create_artifact(
                    session,
                    project.id,
                    ArtifactKind.STORYBOARD,
                    "provider_anchors",
                    anchor_payload,
                    parent_revision_id=current.id if current else None,
                    created_by="video_service_adapter",
                )
                task.output_payload = {
                    **(task.output_payload or {}),
                    "anchor_state_version": state_version,
                }
            task.status = "awaiting_approval"
            project.production_stage = ProductionStage.STORYBOARD_REVIEW
            project.status = ProjectStatus.AWAITING_HUMAN_REVIEW
            profile = dict(project.production_profile or {})
            profile["remote_anchor_review"] = True
            project.production_profile = profile
            return
        if remote_status == "assembling":
            task.status = "running"
            project.production_stage = ProductionStage.EDIT_ASSEMBLY
            project.status = ProjectStatus.GENERATING_MEDIA
            return
        if remote_status == "completed":
            await self._assemble_remote_delivery(
                session,
                project,
                task,
                state,
            )
            return
        task.status = "running"
        project.status = ProjectStatus.GENERATING_MEDIA
        if remote_status in {
            "generating_videos",
            "critic_evaluating",
        }:
            project.production_stage = ProductionStage.FINAL_GENERATION
        else:
            project.production_stage = ProductionStage.PREVIEW_GENERATION

    async def _attach_remote_scene_audio(
        self,
        session: AsyncSession,
        project: ProjectORM,
        task: ProductionTaskORM,
        state: dict[str, Any],
    ) -> bool:
        output = task.output_payload or {}
        if output.get("remote_audio_attached") is True:
            return False
        audio_asset = await self._latest_media_asset(
            session,
            project.id,
            "audio_master",
            "project",
        )
        if audio_asset is None:
            task.output_payload = {
                **output,
                "remote_audio_attached": True,
                "remote_audio_status": "not_requested",
            }
            return False
        try:
            source_audio = local_cinematic_renderer.resolve_asset(
                audio_asset.storage_key
            )
        except FileNotFoundError:
            task.output_payload = {
                **output,
                "last_audio_attach_error": "Audio master is missing.",
            }
            return True
        job_id = str(state.get("job_id") or output.get("job_id") or "")
        trim_by_scene = {
            str(item.get("shot_id")): item
            for item in (task.input_payload or {}).get("trim_plan") or []
        }
        attached = set(output.get("remote_audio_scenes") or [])
        editorial_start = 0.0
        for scene in sorted(
            state.get("scenes") or [],
            key=lambda item: int(item.get("sequence_number") or 0),
        ):
            scene_id = str(scene.get("scene_id") or "")
            trim = trim_by_scene.get(scene_id) or {}
            source_duration = float(
                trim.get("target_duration_seconds")
                or trim.get("generated_duration_seconds")
                or 0
            )
            target_duration = float(
                trim.get("generated_duration_seconds") or source_duration
            )
            if not scene_id or source_duration <= 0 or target_duration <= 0:
                editorial_start += max(0.0, source_duration)
                continue
            if scene_id not in attached:
                try:
                    segment_path, metadata = await asyncio.to_thread(
                        local_cinematic_renderer.render_audio_segment,
                        project_id=project.id,
                        source_audio=source_audio,
                        scene_id=scene_id,
                        start_seconds=editorial_start,
                        source_duration_seconds=source_duration,
                        target_duration_seconds=target_duration,
                    )
                    segment = segment_path.read_bytes()
                    await self.video_client.attach_scene_audio(
                        job_id=job_id,
                        scene_id=scene_id,
                        audio=segment,
                        mime_type="audio/wav",
                        idempotency_key=(
                            f"{project.id}:scene-audio:{scene_id}:"
                            f"{metadata['sha256'][:16]}"
                        ),
                    )
                    await self._record_media_asset(
                        session,
                        project,
                        asset_type="scene_audio",
                        entity_id=scene_id,
                        path=segment_path,
                        mime_type="audio/wav",
                        metadata={
                            **metadata,
                            "provider_job_id": job_id,
                            "provider_scene_id": scene_id,
                        },
                    )
                    attached.add(scene_id)
                except (
                    httpx.HTTPError,
                    OSError,
                    RuntimeError,
                    ValueError,
                ) as error:
                    task.output_payload = {
                        **(task.output_payload or {}),
                        "remote_audio_scenes": sorted(attached),
                        "last_audio_attach_error": type(error).__name__,
                    }
                    return True
            editorial_start += source_duration
        task.output_payload = {
            **(task.output_payload or {}),
            "remote_audio_scenes": sorted(attached),
            "remote_audio_attached": True,
            "remote_audio_status": "attached",
            "last_audio_attach_error": None,
        }
        return True

    async def _assemble_remote_delivery(
        self,
        session: AsyncSession,
        project: ProjectORM,
        task: ProductionTaskORM,
        state: dict[str, Any],
    ) -> None:
        job_id = str(state["job_id"])
        asset_id = state.get("final_video_asset_id")
        if not asset_id:
            task.status = "failed"
            task.error = "Completed remote job has no final video asset."
            project.production_stage = ProductionStage.NEEDS_ATTENTION
            return
        asset = (state.get("assets") or {}).get(asset_id) or {}
        version = int(asset.get("current_version") or 1)
        try:
            if self.settings.cinematic_media_mode == "openai":
                video_content, video_mime = await self.video_client.asset(
                    job_id=job_id,
                    asset_id=str(asset_id),
                    version=version,
                    openai_videos=state.get("openai_videos") or [],
                )
            else:
                video_content, video_mime = await self.video_client.asset(
                    job_id=job_id,
                    asset_id=str(asset_id),
                    version=version,
                )
        except (httpx.HTTPError, RuntimeError, ValueError) as error:
            task.output_payload = {
                **(task.output_payload or {}),
                "last_asset_error": type(error).__name__,
            }
            return
        try:
            source_path, source_metadata = await asyncio.to_thread(
                local_cinematic_renderer.write_asset,
                project_id=project.id,
                category="provider",
                name="remote-master-source",
                suffix=".mp4",
                content=video_content,
            )
        except (OSError, RuntimeError, ValueError) as error:
            task.status = "failed"
            task.error = f"Provider master storage failed: {type(error).__name__}"
            project.production_stage = ProductionStage.NEEDS_ATTENTION
            project.status = ProjectStatus.FAILED
            return
        await self._record_media_asset(
            session,
            project,
            asset_type="provider_video_master",
            entity_id="project",
            path=source_path,
            mime_type=video_mime,
            metadata={
                **source_metadata,
                "provider": str(
                    (task.output_payload or {}).get("provider_id")
                    or settings.cinematic_video_provider
                ),
                "provider_job_id": job_id,
                "provider_asset_id": asset_id,
                "provider_asset_version": version,
            },
        )
        audio_asset = await self._latest_media_asset(
            session,
            project.id,
            "audio_master",
            "project",
        )
        try:
            narration_path = (
                local_cinematic_renderer.resolve_asset(audio_asset.storage_key)
                if audio_asset
                else None
            )
            project.production_stage = ProductionStage.EDIT_ASSEMBLY
            master_path, render_metadata = await asyncio.to_thread(
                local_cinematic_renderer.conform_provider_master,
                project_id=project.id,
                source_video=source_path,
                target_duration_seconds=float(project.target_duration_seconds or 45),
                narration_audio=narration_path,
            )
        except (OSError, RuntimeError, ValueError) as error:
            task.status = "failed"
            task.error = f"Final conformance failed: {type(error).__name__}"
            project.production_stage = ProductionStage.NEEDS_ATTENTION
            project.status = ProjectStatus.FAILED
            return
        shots = [
            ShotSpec.model_validate(item.payload)
            for item in await self._latest_artifacts(session, project.id)
            if ArtifactKind(item.kind) == ArtifactKind.SHOT
        ]
        shots.sort(key=lambda item: item.sequence)
        scene_by_id = {
            str(item.get("scene_id")): item for item in state.get("scenes") or []
        }
        final_artifacts: list[ProductionArtifactORM] = []
        video_provider_id = str(
            (task.output_payload or {}).get("provider_id")
            or settings.cinematic_video_provider
        )
        for shot in shots:
            remote_scene = scene_by_id.get(shot.entity_id, {})
            candidate = GenerationCandidate(
                candidate_id=f"{job_id}:{shot.entity_id}",
                shot_id=shot.entity_id,
                purpose=GenerationPurpose.FINAL,
                provider=video_provider_id,
                model=str(
                    (state.get("model_versions") or {}).get("video")
                    or video_provider_id
                ),
                status="completed",
                media_url=(
                    self._provider_asset_url(
                        project.id,
                        job_id,
                        str(remote_scene["completed_video_asset_id"]),
                    )
                    if remote_scene.get("completed_video_asset_id")
                    else None
                ),
                prompt=shot.prompt,
                scores=self._scene_scores(remote_scene),
                passed=True,
                estimated_cost_usd=0,
            )
            final_artifacts.append(
                await self._create_artifact(
                    session,
                    project.id,
                    ArtifactKind.FINAL_CLIP,
                    shot.entity_id,
                    candidate.model_dump(mode="json"),
                    created_by="video_service_adapter",
                )
            )

        timeline = EditTimeline(
            duration_seconds=float(project.target_duration_seconds or 45),
            clips=[
                {
                    "shot_id": shot.entity_id,
                    "source_artifact_id": str(artifact.id),
                    "duration_seconds": shot.duration_seconds,
                    "transition": "cut",
                }
                for shot, artifact in zip(shots, final_artifacts, strict=True)
            ],
            audio_tracks=[
                {
                    "kind": "provider_native",
                    "status": (
                        "mixed_at_minus_13db"
                        if render_metadata["native_audio_preserved"]
                        else "unavailable"
                    ),
                },
                {
                    "kind": "narration_music_mix",
                    "status": "mixed" if narration_path else "not_requested",
                },
            ],
            finishing={
                "color": "approved visual bible",
                "frame_rate": 24,
                "loudness_target_lufs": -14,
                "provider_trim_plan": (task.output_payload or {}).get(
                    "trim_plan",
                    [],
                ),
            },
        )
        timeline_artifact = await self._create_artifact(
            session,
            project.id,
            ArtifactKind.EDIT_TIMELINE,
            "project",
            timeline.model_dump(mode="json"),
            created_by="editorial_assembler",
        )
        captions = await self._latest_artifact(
            session,
            project.id,
            ArtifactKind.CAPTIONS,
            "project",
        )
        master_url = f"/v1/cinematic/projects/{project.id}/master"
        delivery_payload = DeliveryManifest(
            master_url=master_url,
            duration_seconds=timeline.duration_seconds,
            captions_url=(
                str((captions.payload or {}).get("captions_url")) if captions else None
            ),
            timeline_artifact_id=timeline_artifact.id,
            provenance={
                **render_metadata,
                "mode": "provider_cinematic_render",
                "not_for_publication": False,
                "video_provider": video_provider_id,
                "video_job_id": job_id,
                "costs": state.get("costs") or {},
                "provider_events": state.get("provider_events") or [],
            },
        ).model_dump(mode="json")
        delivery_payload["local_path"] = master_path.as_posix()
        delivery_artifact = await self._create_artifact(
            session,
            project.id,
            ArtifactKind.DELIVERY,
            "project",
            delivery_payload,
            created_by="delivery_service",
        )
        task.status = "completed"
        task.output_payload = {
            **(task.output_payload or {}),
            "artifact_id": str(delivery_artifact.id),
            "master_url": master_url,
            "source_sha256": source_metadata["sha256"],
            "master_sha256": render_metadata["sha256"],
        }
        project.actual_cost_usd = float(
            (project.actual_cost_usd or 0) + task.actual_cost_usd
        )
        project.production_stage = ProductionStage.FINAL_CUT_REVIEW
        project.status = ProjectStatus.FINAL_REVIEW
        self._record_event(
            session,
            project,
            event_type="remote_cinematic_master_ready",
            from_stage=ProductionStage.EDIT_ASSEMBLY,
            to_stage=ProductionStage.FINAL_CUT_REVIEW,
            payload={"video_job_id": job_id},
        )

    async def _record_media_asset(
        self,
        session: AsyncSession,
        project: ProjectORM,
        *,
        asset_type: str,
        entity_id: str,
        path: Path,
        mime_type: str,
        metadata: dict[str, Any],
    ) -> MediaAssetORM:
        asset = MediaAssetORM(
            project_id=project.id,
            asset_type=asset_type,
            storage_key=local_cinematic_renderer.storage_key(path),
            mime_type=mime_type,
            checksum=str(metadata.get("sha256") or "") or None,
            metadata_={
                **metadata,
                "entity_id": _slug(entity_id),
                "source_entity_id": entity_id,
            },
        )
        session.add(asset)
        await session.flush()
        return asset

    async def _latest_media_asset(
        self,
        session: AsyncSession,
        project_id: UUID,
        asset_type: str,
        entity_id: str,
    ) -> MediaAssetORM | None:
        result = await session.execute(
            select(MediaAssetORM)
            .where(
                MediaAssetORM.project_id == project_id,
                MediaAssetORM.asset_type == asset_type,
                MediaAssetORM.metadata_["entity_id"].astext == _slug(entity_id),
            )
            .order_by(MediaAssetORM.created_at.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def _latest_task(
        self,
        session: AsyncSession,
        project_id: UUID,
        operation: str,
    ) -> ProductionTaskORM | None:
        result = await session.execute(
            select(ProductionTaskORM)
            .where(
                ProductionTaskORM.project_id == project_id,
                ProductionTaskORM.operation == operation,
            )
            .order_by(ProductionTaskORM.created_at.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def _tasks_by_operation(
        self,
        session: AsyncSession,
        project_id: UUID,
        operation: str,
    ) -> list[ProductionTaskORM]:
        result = await session.execute(
            select(ProductionTaskORM)
            .where(
                ProductionTaskORM.project_id == project_id,
                ProductionTaskORM.operation == operation,
            )
            .order_by(ProductionTaskORM.created_at.desc())
        )
        latest_by_entity: dict[str, ProductionTaskORM] = {}
        for task in result.scalars().all():
            entity_id = str((task.input_payload or {}).get("character_id") or task.id)
            latest_by_entity.setdefault(entity_id, task)
        return list(latest_by_entity.values())

    async def _remote_video_task(
        self,
        session: AsyncSession,
        project_id: UUID,
    ) -> ProductionTaskORM | None:
        return await self._latest_task(
            session,
            project_id,
            "orchestrate_remote_video",
        )

    @staticmethod
    def _world_asset_url(
        project_id: UUID,
        asset_type: str,
        entity_id: str,
    ) -> str:
        return (
            f"/v1/cinematic/projects/{project_id}/assets/"
            f"{_slug(asset_type)}/{_slug(entity_id)}"
        )

    @staticmethod
    def _provider_asset_url(
        project_id: UUID,
        job_id: str,
        asset_id: str,
        *,
        version: int | None = None,
    ) -> str:
        base = (
            f"/v1/cinematic/projects/{project_id}/provider-assets/{job_id}/{asset_id}"
        )
        return f"{base}?version={version}" if version else base

    def _require_service_resources(self, *names: str) -> None:
        missing = [
            name for name in names if not getattr(self.settings, name.lower(), None)
        ]
        if missing:
            raise AppError(
                code="CINEMATIC_SERVICE_CONFIGURATION_MISSING",
                message=("The service-backed cinematic pipeline is not configured."),
                status_code=503,
                details={"missing_resources": missing},
            )

    @staticmethod
    def _provider_app_error(message: str, error: Exception) -> AppError:
        response = getattr(error, "response", None)
        status_code = getattr(response, "status_code", None)
        return AppError(
            code="CINEMATIC_PROVIDER_ERROR",
            message=message,
            status_code=502,
            details={
                "provider_error": type(error).__name__,
                **(
                    {"provider_status_code": int(status_code)}
                    if isinstance(status_code, int)
                    else {}
                ),
            },
        )

    @staticmethod
    def _character_image_prompt(
        character: CharacterSpec,
        bible: VisualBible,
    ) -> str:
        return (
            "Facial close-up identity lock for a fictional cinematic character, "
            "16:9. Dead-on head and neck portrait; entire head and all hair inside "
            "frame; hands and body below the neck not visible. Calm neutral "
            "expression, mouth closed, looking straight into the lens. "
            f"Identity: {character.identity_description}. "
            f"Immutable traits: {'; '.join(character.immutable_traits)}. "
            "Real skin texture and pores. Flat neutral grey studio background, soft "
            "even shadow-free clinical light, 85mm portrait lens, photorealistic RAW "
            "detail, zero retouching. This is a neutral identity asset, not a frame "
            f"from the film. Medium: {bible.medium}. "
            "No dramatic light, color grade, pose, text, watermark, duplicate person, "
            "celebrity likeness, crop, or collage."
        )

    @staticmethod
    def _character_sheet_prompt(character: CharacterSpec) -> str:
        return (
            "Use input image 1 only as the exact face and head identity reference. "
            "Create a clean 16:9 studio character sheet. Left panel: a large copy of "
            "the authoritative facial close-up. Right panel: full-body front and "
            "back views side by side of the same person, head-to-toe, standing "
            "straight in a relaxed neutral pose with arms at their sides. The face "
            "and head match input image 1 exactly. "
            f"Character: {character.identity_description}. "
            f"Wardrobe and states: {'; '.join(character.wardrobe_states)}. "
            f"Immutable traits: {'; '.join(character.immutable_traits)}. "
            "Both bodies match in framing, scale, anatomy, wardrobe materials, and "
            "even full-length clinical lighting. Plain solid neutral grey background, "
            "35mm lens, vertical divider lines. No action pose, dramatic film light, "
            "extra people, duplicate views beyond the requested panels, text, logos, "
            "watermarks, or face drift."
        )

    @staticmethod
    def _location_image_prompt(
        location: LocationSpec,
        bible: VisualBible,
    ) -> str:
        return (
            "Create a clean cinematic location reference plate with no people, "
            "16:9, photographed from a three-quarter establishing angle showing two "
            "planes and clear depth into the space. Stable production geography. "
            f"Location: {location.name}. Geography: {location.geography}. "
            f"Landmarks: {'; '.join(location.landmarks)}. "
            f"Palette: {', '.join(location.palette or bible.palette)}. "
            f"Lighting: {'; '.join(location.lighting_states)}. "
            "Foreground, midground, and background must all be present. Deep focus, "
            "everything sharp, photorealistic RAW photograph quality. "
            "No text, watermark, signage, collage, or impossible architecture."
        )

    @staticmethod
    def _prop_image_prompt(prop: PropSpec, bible: VisualBible) -> str:
        return (
            "Create a clean 16:9 object reference sheet with three matched views side "
            "by side: front, side, and directly behind. Display only the object on "
            "invisible supports, with no person, mannequin, body, or hands. "
            f"Object: {prop.name}. Story function: {prop.story_function}. "
            f"Materials: {', '.join(prop.materials)}. "
            f"Continuity states: {'; '.join(prop.continuity_states)}. "
            f"Texture language: {', '.join(bible.texture)}. "
            "All three views matched in scale, framing, state, and even studio "
            "lighting. Plain neutral grey background, 35mm lens, vertical divider "
            "lines. No hands, people, mannequin, body, text, labels, or watermark."
        )

    @staticmethod
    def _compile_audio_script(
        script: CinematicScript,
        voices: list[VoiceProfile] | None = None,
    ) -> str:
        lines: list[str] = []
        for voice in voices or []:
            lines.append(
                f"[VOICE — {voice.character_name}: {voice.description}; "
                f"{'; '.join(voice.delivery_rules)}]"
            )
        if voices:
            lines.append("")
        for beat in script.beats:
            lines.append(f"[SCENE {beat.sequence} — {beat.title}]")
            if beat.narration:
                lines.append(beat.narration)
            for turn in beat.dialogue:
                text = str(turn.get("text") or "").strip()
                if not text:
                    continue
                speaker = str(
                    turn.get("speaker")
                    or turn.get("character")
                    or turn.get("name")
                    or "Protagonist"
                ).strip()
                lines.append(f"{speaker}: {text}")
            if not beat.narration and not beat.dialogue:
                lines.append(beat.action)
            lines.append("")
        return "\n".join(lines).strip()

    def _remote_anchor_payload(
        self,
        project_id: UUID,
        job_id: str,
        state: dict[str, Any],
    ) -> dict[str, Any]:
        assets = state.get("assets") or {}
        review_scenes: list[dict[str, Any]] = []
        for scene in state.get("scenes") or []:
            scene_assets: list[dict[str, Any]] = []
            for asset_id in scene.get("asset_ids") or []:
                asset = assets.get(asset_id) or {}
                current_version = int(asset.get("current_version") or 1)
                version = next(
                    (
                        item
                        for item in asset.get("versions") or []
                        if int(item.get("version") or 0) == current_version
                    ),
                    {},
                )
                scene_assets.append(
                    {
                        "asset_id": asset_id,
                        "kind": asset.get("kind"),
                        "version": current_version,
                        "sha256": version.get("sha256"),
                        "mime_type": version.get("mime_type", "image/png"),
                        "preview_url": self._provider_asset_url(
                            project_id,
                            job_id,
                            str(asset_id),
                            version=current_version,
                        ),
                        "prompt": version.get("prompt"),
                        "shared_by": asset.get("shared_by") or [],
                    }
                )
            review_scenes.append(
                {
                    "scene_id": scene.get("scene_id"),
                    "sequence": scene.get("sequence_number"),
                    "title": scene.get("title"),
                    "scene_version": scene.get("scene_version", 1),
                    "status": scene.get("status"),
                    "assets": scene_assets,
                }
            )
        return {
            "provider_job_id": job_id,
            "provider_state_version": state.get("state_version"),
            "review_type": "generated_keyframes",
            "scenes": review_scenes,
            "approval_summary": (
                "Generated start and end frames are ready for identity, "
                "geography, action, and continuity approval."
            ),
        }

    @staticmethod
    def _scene_scores(scene: dict[str, Any]) -> dict[str, float]:
        reports = [
            item.get("critic")
            for item in scene.get("video_attempts") or []
            if item.get("critic")
        ]
        report = reports[-1] if reports else {}
        mappings = {
            "identity": "identity_score",
            "anchor": "anchor_score",
            "continuity": "continuity_score",
            "action": "action_score",
            "camera": "camera_score",
            "dialogue": "dialogue_score",
            "overall": "overall_score",
        }
        return {
            output: float(report[source])
            for output, source in mappings.items()
            if report.get(source) is not None
        }

    async def _create_artifact(
        self,
        session: AsyncSession,
        project_id: UUID,
        kind: ArtifactKind,
        entity_id: str,
        payload: dict[str, Any],
        *,
        parent_revision_id: UUID | None = None,
        created_by: str,
    ) -> ProductionArtifactORM:
        revision_result = await session.execute(
            select(func.max(ProductionArtifactORM.revision)).where(
                ProductionArtifactORM.project_id == project_id,
                ProductionArtifactORM.kind == kind,
                ProductionArtifactORM.entity_id == entity_id,
            )
        )
        revision = int(revision_result.scalar_one_or_none() or 0) + 1
        artifact = ProductionArtifactORM(
            project_id=project_id,
            kind=kind,
            entity_id=entity_id,
            revision=revision,
            state=ArtifactState.CANDIDATE,
            payload=payload,
            content_hash=_payload_hash(payload),
            parent_revision_id=parent_revision_id,
            created_by=created_by,
        )
        session.add(artifact)
        await session.flush()
        return artifact

    async def _latest_artifacts(
        self,
        session: AsyncSession,
        project_id: UUID,
    ) -> list[ProductionArtifactORM]:
        result = await session.execute(
            select(ProductionArtifactORM)
            .where(ProductionArtifactORM.project_id == project_id)
            .order_by(
                ProductionArtifactORM.kind,
                ProductionArtifactORM.entity_id,
                ProductionArtifactORM.revision.desc(),
            )
        )
        latest: dict[tuple[str, str], ProductionArtifactORM] = {}
        for row in result.scalars().all():
            latest.setdefault((row.kind, row.entity_id), row)
        return sorted(
            latest.values(),
            key=lambda item: (item.kind, item.entity_id),
        )

    async def _latest_artifact(
        self,
        session: AsyncSession,
        project_id: UUID,
        kind: ArtifactKind,
        entity_id: str = "project",
    ) -> ProductionArtifactORM | None:
        result = await session.execute(
            select(ProductionArtifactORM)
            .where(
                ProductionArtifactORM.project_id == project_id,
                ProductionArtifactORM.kind == kind,
                ProductionArtifactORM.entity_id == entity_id,
            )
            .order_by(ProductionArtifactORM.revision.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def _artifact_payload(
        self,
        session: AsyncSession,
        project_id: UUID,
        kind: ArtifactKind,
        entity_id: str = "project",
    ) -> dict[str, Any]:
        artifact = await self._latest_artifact(session, project_id, kind, entity_id)
        if not artifact:
            raise AppError(
                code="PRODUCTION_ARTIFACT_MISSING",
                message=f"Required {kind.value} artifact is missing.",
                status_code=409,
            )
        return artifact.payload or {}

    async def _story_source(
        self,
        session: AsyncSession,
        project_id: UUID,
    ) -> str:
        result = await session.execute(
            select(SourceAssetORM)
            .where(
                SourceAssetORM.project_id == project_id,
                SourceAssetORM.source_type == SourceType.TEXT,
            )
            .order_by(SourceAssetORM.created_at)
            .limit(1)
        )
        source = result.scalar_one_or_none()
        if not source or not source.normalized_text:
            raise AppError(
                code="STORY_SOURCE_MISSING",
                message="The project story source is missing.",
                status_code=409,
            )
        return source.normalized_text

    async def _get_owned(
        self,
        session: AsyncSession,
        project_id: UUID,
        owner_id: str,
        *,
        for_update: bool = False,
    ) -> ProjectORM:
        statement = select(ProjectORM).where(
            ProjectORM.id == project_id,
            ProjectORM.owner_id == owner_id,
            ProjectORM.deleted_at.is_(None),
        )
        if for_update:
            statement = statement.with_for_update()
        result = await session.execute(statement)
        project = result.scalar_one_or_none()
        if not project:
            raise AppError(
                code="PROJECT_NOT_FOUND",
                message="Cinematic project not found.",
                status_code=404,
            )
        return project

    @staticmethod
    def _draft_brief(data: CinematicProjectCreate) -> CreativeBrief:
        sentences = _sentences(data.story)
        while len(sentences) < 3:
            sentences.append(sentences[-1] if sentences else data.story)
        return CreativeBrief(
            title=data.title,
            logline=sentences[0][:280],
            story_spine=[
                sentences[0][:360],
                sentences[len(sentences) // 2][:360],
                sentences[-1][:360],
            ],
            protagonist="The Protagonist",
            objective="Complete the central action described by the story.",
            obstacle="The story's conflict makes that action personally costly.",
            emotional_change="Moves from uncertainty to a deliberate final choice.",
            genre=data.genre,
            tone=data.tone,
            audience=data.target_audience,
            duration_seconds=data.target_duration_seconds,
            narration_mode=data.narration_mode,
            assumptions=[
                "The cast is fictional unless the user supplies documented rights.",
                "The first master is 16:9, 1080p, and 24 fps.",
                (
                    "Every named on-screen character, distinct location, and recurring "
                    "object will receive its own reusable continuity reference."
                ),
            ],
        )

    @staticmethod
    def _draft_script(
        brief_payload: dict[str, Any],
        story: str,
    ) -> CinematicScript:
        brief = CreativeBrief.model_validate(brief_payload)
        sentences = _sentences(story)
        if not sentences:
            sentences = brief.story_spine
        groups: list[str] = []
        for index in range(5):
            start = round(index * len(sentences) / 5)
            end = round((index + 1) * len(sentences) / 5)
            selection = sentences[start:end] or [
                sentences[min(index, len(sentences) - 1)]
            ]
            groups.append(" ".join(selection))
        duration = brief.duration_seconds / 5
        functions = [
            ("Threshold", "Establish the protagonist, desire, and world.", "uncertain"),
            ("Pressure", "Make the obstacle visible and unavoidable.", "tense"),
            ("Choice", "Force an irreversible decision.", "resolved"),
            ("Consequence", "Reveal the cost of the decision.", "exposed"),
            (
                "Afterimage",
                "Land the emotional change in one final image.",
                "transformed",
            ),
        ]
        beats = [
            ScriptBeat(
                sequence=index,
                title=title,
                story_function=story_function,
                action=groups[index - 1][:600],
                emotional_state=emotion,
                duration_seconds=duration,
                narration=groups[index - 1][:280],
                character_names=[brief.protagonist],
                location_name="Primary Story World",
                prop_names=["Story Token"],
            )
            for index, (title, story_function, emotion) in enumerate(functions, start=1)
        ]
        return CinematicScript(
            title=brief.title,
            logline=brief.logline,
            total_duration_seconds=brief.duration_seconds,
            beats=beats,
            continuity_facts=[
                "The protagonist's identity and base wardrobe remain fixed.",
                "The story token changes state only at scripted beats.",
                "Screen direction remains left-to-right until the final choice.",
                "The visual palette may intensify but must not change genre.",
            ],
        )

    @staticmethod
    def _compile_shot_prompt(
        beat: ScriptBeat,
        size: str,
        angle: str,
        lens: int,
        movement: str,
        *,
        characters: list[CharacterSpec] | None = None,
        location: LocationSpec | None = None,
        props: list[PropSpec] | None = None,
        voices: dict[str, VoiceProfile] | None = None,
        bible: VisualBible | None = None,
    ) -> str:
        characters = characters or []
        props = props or []
        voices = voices or {}
        settle = max(0.5, beat.duration_seconds * 0.65)
        references: list[str] = []
        for character in characters:
            references.append(
                f"@{_slug(character.name)} — Look ref. {character.name}, "
                f"{character.identity_description} Immutable identity: "
                f"{'; '.join(character.immutable_traits)}. Wardrobe: "
                f"{character.wardrobe_states[0]}. Face and body per approved "
                "reference. Appearance only."
            )
            voice = voices.get(character.entity_id)
            if voice and any(
                str(turn.get("speaker") or turn.get("character") or "").lower()
                == character.name.lower()
                for turn in beat.dialogue
            ):
                references.append(
                    f"@voice_{_slug(character.name)} — Voice direction for "
                    f"{character.name}: {voice.description} "
                    f"{'; '.join(voice.delivery_rules)}. Voice only."
                )
        if location:
            references.append(
                f"@{_slug(location.name)} — Environment ref. {location.name}: "
                f"{location.geography} Landmarks: {'; '.join(location.landmarks)}. "
                "Environment only."
            )
        for prop in props:
            references.append(
                f"@{_slug(prop.name)} — Object ref. {prop.name}: "
                f"{prop.story_function} Materials: {', '.join(prop.materials)}. "
                "Object appearance only."
            )
        if not references:
            references.extend(
                [
                    (
                        "@protagonist — Approved character identity and wardrobe "
                        "ref. Appearance only."
                    ),
                    (
                        "@location — Approved environment plate and geography ref. "
                        "Environment only."
                    ),
                    "@story_token — Approved recurring object ref. Object only.",
                ]
            )
        spoken = [
            f"{turn.get('speaker') or turn.get('character') or 'Character'}: "
            f'"{str(turn.get("text") or "").strip()}"'
            for turn in beat.dialogue
            if str(turn.get("text") or "").strip()
        ]
        if beat.narration:
            spoken.append(f'Narration: "{beat.narration.strip()}"')
        dialogue_direction = (
            " Exact spoken words: " + " ".join(spoken) if spoken else ""
        )
        palette = ", ".join(
            (location.palette if location and location.palette else [])
            or (bible.palette if bible else ["warm natural skin", "earth tones"])
        )
        lighting = (
            "; ".join(location.lighting_states)
            if location
            else "physically motivated practical light"
        )
        texture = ", ".join(bible.texture) if bible else "fine film grain"
        character_names = ", ".join(item.name for item in characters) or "No people"
        prop_names = ", ".join(item.name for item in props) or "no recurring prop"
        continuity = [
            *[item for character in characters for item in character.prohibited_drift],
            *(location.prohibited_drift if location else []),
        ]
        return (
            "\n".join(references)
            + "\n\n"
            + f"Scene context: {beat.story_function}. {beat.action} "
            + f"The emotional state moves toward {beat.emotional_state}. "
            + f"Visible characters: {character_names}. Visible objects: {prop_names}."
            + dialogue_direction
            + "\n\n"
            + f"Technical look: 16:9 cinematic live action, no lens flare. {texture}. "
            + f"Color: {palette}. Lighting: {lighting}. "
            + "One motivated camera idea; living eyes, breath, and restrained "
            + "micro-reactions.\n\n"
            + f"SHOT {beat.sequence:02d} / CUT 1 — "
            + f"{beat.duration_seconds:.1f}s continuous {size}, {angle}; "
            + f"camera geometry stated plainly, {lens}mm lens, {movement} from "
            + f"frame one — [0.0s] {beat.action} "
            + f"[{settle:.1f}s] Hold the reaction in {beat.emotional_state} on a "
            + "stable, cuttable final frame."
            + (f" Dialogue remains exactly: {' '.join(spoken)}" if spoken else "")
            + "\n\n"
            + "RULES: references control appearance only; do not recreate their "
            + "layout. Preserve identity, wardrobe, object state, location landmarks, "
            + "180-degree line, eye-lines, and screen direction. "
            + (f"{'; '.join(continuity)}. " if continuity else "")
            + "No text, logos, unlisted people, internal cuts, object hand swaps, "
            + "identity blending, wardrobe drift, geometry drift, or unmotivated "
            + "camera motion. Sound follows the exact dialogue and scene action; "
            + "no invented speech."
        )

    @staticmethod
    def _new_task(
        project: ProjectORM,
        *,
        stage: ProductionStage,
        operation: str,
        provider: str,
        purpose: GenerationPurpose,
        input_payload: dict[str, Any],
    ) -> ProductionTaskORM:
        return ProductionTaskORM(
            project_id=project.id,
            stage=stage,
            operation=operation,
            status="queued",
            provider=provider,
            purpose=purpose,
            idempotency_key=f"{project.id}:{operation}:{purpose}:{uuid4()}",
            input_payload=input_payload,
            output_payload={},
        )

    @staticmethod
    def _record_event(
        session: AsyncSession,
        project: ProjectORM,
        *,
        event_type: str,
        from_stage: ProductionStage,
        to_stage: ProductionStage,
        payload: dict[str, Any],
    ) -> None:
        session.add(
            WorkflowEventORM(
                workflow_run_id=project.current_workflow_run_id,
                project_id=project.id,
                event_type=event_type,
                from_state=from_stage,
                to_state=to_stage,
                payload=payload,
            )
        )

    @staticmethod
    def _review_stage_for_kind(kind: ArtifactKind) -> ProductionStage:
        for gate, kinds in GATE_KINDS.items():
            if kind in kinds:
                return GATE_STAGE[gate]
        return ProductionStage.NEEDS_ATTENTION

    @staticmethod
    def _enforce_budget(project: ProjectORM) -> None:
        if (
            project.budget_limit_usd is not None
            and project.estimated_cost_usd > project.budget_limit_usd
        ):
            raise AppError(
                code="PRODUCTION_BUDGET_EXCEEDED",
                message="The estimated generation cost exceeds the project budget.",
                status_code=409,
                details={
                    "estimated_cost_usd": project.estimated_cost_usd,
                    "budget_limit_usd": project.budget_limit_usd,
                },
            )


cinematic_production_service = CinematicProductionService()
