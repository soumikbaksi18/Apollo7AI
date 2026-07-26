"""Critic agent API — personas CRUD + critic jobs (docs/critic_agent.md §10).

Paths are deliberately the PRD's (`/api/personas`, `/api/critic-jobs`) and unauthenticated,
so `sample_ui.html` and a future `Critic` canvas node hit the same contract.
"""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import urlparse
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.database import get_db
from app.core.errors import AppError
from app.domain.critic import CriticJob, Persona
from app.schemas.requests import PersonaCreateRequest, PersonaUpdateRequest
from app.services.critic_service import _scratch_root, critic_service

router = APIRouter(prefix="/api", tags=["critic"])

UPLOAD_CHUNK = 1024 * 1024
# Keep a strong ref to in-flight jobs so the event loop doesn't GC them mid-run.
_running: set[asyncio.Task] = set()
# ponytail: per-process, per-IP window. Swap for Redis if this ever runs multi-replica.
_hits: dict[str, deque[float]] = defaultdict(deque)


def _rate_limit(request: Request) -> None:
    """We front an unauthenticated GPU endpoint — throttle our own door too (§13)."""
    client = request.client.host if request.client else "unknown"
    now = time.monotonic()
    window = _hits[client]
    while window and now - window[0] > 60:
        window.popleft()
    if len(window) >= settings.critic_jobs_per_minute:
        raise AppError(
            code="RATE_LIMITED",
            message=f"Max {settings.critic_jobs_per_minute} critic jobs per minute.",
            status_code=429,
        )
    window.append(now)


# ---------- personas ----------


@router.post("/personas", response_model=Persona, status_code=201)
async def create_persona(
    data: PersonaCreateRequest, session: AsyncSession = Depends(get_db)
) -> Persona:
    return await critic_service.create_persona(
        session,
        name=data.name,
        system_prompt=data.system_prompt,
        avatar_url=data.avatar_url,
    )


@router.get("/personas", response_model=list[Persona])
async def list_personas(session: AsyncSession = Depends(get_db)) -> list[Persona]:
    return await critic_service.list_personas(session)


@router.get("/personas/{persona_id}", response_model=Persona)
async def get_persona(
    persona_id: UUID, session: AsyncSession = Depends(get_db)
) -> Persona:
    return await critic_service.get_persona(session, persona_id)


@router.put("/personas/{persona_id}", response_model=Persona)
async def update_persona(
    persona_id: UUID,
    data: PersonaUpdateRequest,
    session: AsyncSession = Depends(get_db),
) -> Persona:
    return await critic_service.update_persona(
        session, persona_id, data.model_dump(exclude_unset=True)
    )


# response_model=None: the `-> None` annotation would otherwise be inferred as a
# response model, which FastAPI rejects on a bodiless 204.
@router.delete("/personas/{persona_id}", status_code=204, response_model=None)
async def delete_persona(
    persona_id: UUID, session: AsyncSession = Depends(get_db)
) -> None:
    await critic_service.delete_persona(session, persona_id)


# ---------- critic jobs ----------


def _parse_persona_ids(raw: object) -> list[UUID]:
    if isinstance(raw, str):
        raw = [part.strip() for part in raw.split(",") if part.strip()]
    if not isinstance(raw, list) or not raw:
        raise AppError(
            code="PERSONAS_REQUIRED",
            message="persona_ids must be a non-empty list.",
            status_code=400,
        )
    try:
        return [UUID(str(value)) for value in raw]
    except ValueError as exc:
        raise AppError(
            code="INVALID_PERSONA_ID",
            message="persona_ids must be UUIDs.",
            status_code=400,
        ) from exc


def _validate_url(video_url: str) -> str:
    parsed = urlparse(video_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise AppError(
            code="INVALID_VIDEO_URL",
            message="video_url must be a public http(s) URL.",
            status_code=400,
        )
    return video_url


async def _save_upload(upload) -> str:
    suffix = Path(upload.filename or "video.mp4").suffix or ".mp4"
    dest = _scratch_root() / "uploads" / f"{uuid4()}{suffix}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("wb") as fh:
        while chunk := await upload.read(UPLOAD_CHUNK):
            fh.write(chunk)
    return str(dest)


@router.post("/critic-jobs", status_code=202)
async def create_critic_job(
    request: Request, session: AsyncSession = Depends(get_db)
) -> dict:
    """Submit a video + persona set. Returns immediately; poll /status and /results."""
    _rate_limit(request)
    content_type = request.headers.get("content-type", "")

    if content_type.startswith("multipart/form-data"):
        form = await request.form()
        upload = form.get("video")
        persona_ids = _parse_persona_ids(form.getlist("persona_ids") or form.get("persona_ids"))
        if upload is not None and hasattr(upload, "read"):
            video_source, video_ref = "upload", await _save_upload(upload)
        else:
            video_source = "url"
            video_ref = _validate_url(str(form.get("video_url") or ""))
    else:
        body = await request.json()
        persona_ids = _parse_persona_ids(body.get("persona_ids"))
        video_source = "url"
        video_ref = _validate_url(str(body.get("video_url") or ""))

    job = await critic_service.create_job(
        session,
        persona_ids=persona_ids,
        video_source=video_source,
        video_ref=video_ref,
    )
    # Commit before handing the id to the worker — it opens its own session.
    await session.commit()

    task = asyncio.create_task(critic_service.run_job(job.id))
    _running.add(task)
    task.add_done_callback(_running.discard)

    return {"job_id": str(job.id), "status": job.status}


@router.get("/critic-jobs/{job_id}/status")
async def get_critic_job_status(
    job_id: UUID, session: AsyncSession = Depends(get_db)
) -> dict:
    job: CriticJob = await critic_service.get_job(session, job_id)
    return {
        "job_id": str(job.id),
        "status": job.status,
        "tribe_status": job.tribe_status,
        "error_message": job.error_message,
        "warnings": job.warnings,
        "updated_at": job.updated_at,
    }


@router.get("/critic-jobs/{job_id}/results")
async def get_critic_job_results(
    job_id: UUID, session: AsyncSession = Depends(get_db)
) -> dict:
    """Pollable and partial — personas appear as they land, not only at COMPLETED."""
    return await critic_service.get_results(session, job_id)
