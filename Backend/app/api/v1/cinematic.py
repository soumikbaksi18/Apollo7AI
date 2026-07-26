from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_user_id
from app.domain.production import ApprovalDecision, ApprovalGate
from app.integrations.media_service.cinematic_providers import (
    ProviderCapability,
    cinematic_provider_registry,
)
from app.integrations.media_service.cinematic_video_service import (
    VideoServicePackage,
)
from app.schemas.production import (
    ArtifactRevisionRequest,
    CinematicProjectCreate,
    CinematicProjectResponse,
    GateDecisionRequest,
    ProductionCommandResponse,
    ProductionRetryRequest,
    ProviderAssetRevisionRequest,
)
from app.services.cinematic_service import cinematic_production_service
from app.workers.story_tasks import (
    enqueue_cinematic_gate_approval,
    enqueue_cinematic_orchestration,
)

router = APIRouter(prefix="/v1/cinematic", tags=["cinematic production"])
OwnerId = Annotated[str, Depends(get_current_user_id)]
DbSession = Annotated[AsyncSession, Depends(get_db)]


@router.get("/providers", response_model=list[ProviderCapability])
async def list_cinematic_providers(
    owner_id: OwnerId,
) -> list[ProviderCapability]:
    del owner_id
    return cinematic_provider_registry.capabilities()


@router.post(
    "/projects",
    response_model=CinematicProjectResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_cinematic_project(
    data: CinematicProjectCreate,
    owner_id: OwnerId,
    session: DbSession,
) -> CinematicProjectResponse:
    project = await cinematic_production_service.create(session, owner_id, data)
    await session.commit()
    if project.stage not in {"completed", "final_cut_review", "needs_attention"} and (
        project.autopilot_mode == "autopilot"
        or any(
            task.status in {"queued", "running"}
            for task in project.tasks
        )
    ):
        await enqueue_cinematic_orchestration(str(project.id), str(owner_id))
    return project


@router.get("/projects", response_model=list[CinematicProjectResponse])
async def list_cinematic_projects(
    owner_id: OwnerId,
    session: DbSession,
) -> list[CinematicProjectResponse]:
    return await cinematic_production_service.list_projects(session, owner_id)


@router.get(
    "/projects/{project_id}",
    response_model=CinematicProjectResponse,
)
async def get_cinematic_project(
    project_id: UUID,
    owner_id: OwnerId,
    session: DbSession,
) -> CinematicProjectResponse:
    return await cinematic_production_service.snapshot(session, project_id, owner_id)


@router.post(
    "/projects/{project_id}/sync",
    response_model=CinematicProjectResponse,
)
async def sync_cinematic_project(
    project_id: UUID,
    owner_id: OwnerId,
    session: DbSession,
) -> CinematicProjectResponse:
    return await cinematic_production_service.sync(session, project_id, owner_id)


@router.get(
    "/projects/{project_id}/provider-package",
    response_model=VideoServicePackage,
)
async def get_cinematic_provider_package(
    project_id: UUID,
    owner_id: OwnerId,
    session: DbSession,
) -> VideoServicePackage:
    return await cinematic_production_service.provider_package(
        session,
        project_id,
        owner_id,
    )


@router.post(
    "/projects/{project_id}/gates/{gate}",
    response_model=ProductionCommandResponse,
)
async def decide_production_gate(
    project_id: UUID,
    gate: ApprovalGate,
    data: GateDecisionRequest,
    owner_id: OwnerId,
    session: DbSession,
) -> ProductionCommandResponse:
    if data.decision == ApprovalDecision.APPROVED:
        project, task_id = await cinematic_production_service.queue_gate_approval(
            session,
            project_id,
            owner_id,
            gate,
            notes=data.notes,
            artifact_ids=data.artifact_ids,
        )
        await session.commit()
        await enqueue_cinematic_gate_approval(
            str(task_id),
            str(project.id),
            str(owner_id),
            gate.value,
            data.notes,
            [str(artifact_id) for artifact_id in (data.artifact_ids or [])],
        )
        return ProductionCommandResponse(
            project=project,
            message=(
                f"{gate.value.replace('_', ' ').title()} approval is processing."
            ),
        )

    project = await cinematic_production_service.decide_gate(
        session,
        project_id,
        owner_id,
        gate,
        data.decision,
        notes=data.notes,
        artifact_ids=data.artifact_ids,
    )
    await session.commit()
    if any(
        task.status in {"queued", "running"}
        for task in project.tasks
    ):
        await enqueue_cinematic_orchestration(str(project.id), str(owner_id))
    return ProductionCommandResponse(
        project=project,
        message=(f"{gate.value.replace('_', ' ').title()} {data.decision.value}."),
    )


@router.post(
    "/projects/{project_id}/artifacts/{artifact_id}/revisions",
    response_model=ProductionCommandResponse,
)
async def revise_production_artifact(
    project_id: UUID,
    artifact_id: UUID,
    data: ArtifactRevisionRequest,
    owner_id: OwnerId,
    session: DbSession,
) -> ProductionCommandResponse:
    project = await cinematic_production_service.revise_artifact(
        session,
        project_id,
        owner_id,
        artifact_id,
        instruction=data.instruction,
        preserve=data.preserve,
        payload_patch=data.payload_patch,
    )
    await session.commit()
    if any(
        task.status in {"queued", "running"}
        for task in project.tasks
    ):
        await enqueue_cinematic_orchestration(str(project.id), str(owner_id))
    return ProductionCommandResponse(
        project=project,
        message="A new candidate revision is ready for review.",
    )


@router.post(
    (
        "/projects/{project_id}/provider-scenes/{scene_id}/assets/"
        "{asset_id}/revisions"
    ),
    response_model=ProductionCommandResponse,
)
async def revise_provider_scene_asset(
    project_id: UUID,
    scene_id: str,
    asset_id: str,
    data: ProviderAssetRevisionRequest,
    owner_id: OwnerId,
    session: DbSession,
) -> ProductionCommandResponse:
    project = await cinematic_production_service.revise_provider_asset(
        session,
        project_id,
        owner_id,
        scene_id=scene_id,
        asset_id=asset_id,
        instruction=data.instruction,
        expected_scene_version=data.expected_scene_version,
        expected_asset_version=data.expected_asset_version,
    )
    await session.commit()
    await enqueue_cinematic_orchestration(str(project.id), str(owner_id))
    return ProductionCommandResponse(
        project=project,
        message="A new generated keyframe version is being prepared.",
    )


@router.post(
    "/projects/{project_id}/retry",
    response_model=ProductionCommandResponse,
)
async def retry_cinematic_production(
    project_id: UUID,
    data: ProductionRetryRequest,
    owner_id: OwnerId,
    session: DbSession,
) -> ProductionCommandResponse:
    project = await cinematic_production_service.retry(
        session,
        project_id,
        owner_id,
        instruction=data.instruction,
    )
    await session.commit()
    await enqueue_cinematic_orchestration(str(project.id), str(owner_id))
    return ProductionCommandResponse(
        project=project,
        message="The failed production step has been restarted.",
    )


@router.get(
    "/projects/{project_id}/assets/{asset_type}/{entity_id}",
    response_class=FileResponse,
)
async def download_cinematic_asset(
    project_id: UUID,
    asset_type: str,
    entity_id: str,
    owner_id: OwnerId,
    session: DbSession,
) -> FileResponse:
    path, mime_type = await cinematic_production_service.asset_path(
        session,
        project_id,
        owner_id,
        asset_type,
        entity_id,
    )
    return FileResponse(path, media_type=mime_type)


@router.get(
    "/projects/{project_id}/provider-assets/{job_id}/{asset_id}",
    response_class=Response,
)
async def download_provider_asset(
    project_id: UUID,
    job_id: str,
    asset_id: str,
    owner_id: OwnerId,
    session: DbSession,
    version: int | None = Query(default=None, ge=1),
) -> Response:
    content, mime_type = await cinematic_production_service.provider_asset(
        session,
        project_id,
        owner_id,
        job_id,
        asset_id,
        version,
    )
    return Response(
        content=content,
        media_type=mime_type,
        headers={"Cache-Control": "private, max-age=60"},
    )


@router.get("/projects/{project_id}/master", response_class=FileResponse)
async def download_cinematic_master(
    project_id: UUID,
    owner_id: OwnerId,
    session: DbSession,
) -> FileResponse:
    path = await cinematic_production_service.master_path(session, project_id, owner_id)
    return FileResponse(
        path,
        media_type="video/mp4",
        filename=f"orpheus-{project_id}-master.mp4",
    )
