"""Critic orchestrator — persona CRUD + the CriticJob state machine.

docs/critic_agent.md §7/§10/§12.

State machine: PENDING → EXTRACTING_FRAMES → AWAITING_TRIBE → CRITIQUING → COMPLETED,
with FAILED reachable from anywhere. Frame extraction and the TRIBE round-trip run
concurrently; personas fan out and each result is persisted the moment it lands so
`GET /results` is pollable and partial.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import shutil
import time
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.critic_agent import critic_agent
from app.config import settings
from app.core.database import AsyncSessionLocal
from app.core.errors import AppError
from app.domain.critic import (
    CriticJob,
    CriticResult,
    Frame,
    Persona,
    Segment,
)
from app.integrations.tribe import tribe_client
from app.models.orm import CriticJobORM, CriticJobResultORM, PersonaORM

logger = logging.getLogger(__name__)

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _scratch_root() -> Path:
    root = Path(settings.critic_scratch_path)
    root.mkdir(parents=True, exist_ok=True)
    return root


def cleanup_scratch(ttl_seconds: int | None = None) -> None:
    """Drop job scratch dirs past their TTL — roughly TRIBE's own 6h window (§13)."""
    ttl = ttl_seconds if ttl_seconds is not None else settings.critic_scratch_ttl_seconds
    cutoff = time.time() - ttl
    for path in _scratch_root().iterdir():
        try:
            if path.is_dir() and path.stat().st_mtime < cutoff:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:  # best-effort cleanup, never blocks a job
            continue


def plan_frame_timestamps(
    duration_s: float | None, interval_s: float, max_frames: int
) -> tuple[float, int]:
    """Return (step_seconds, frame_count) for evenly-spaced sampling.

    Fixed interval by default; for videos long enough to blow the frame cap, the
    step widens so the samples still span the whole cut instead of only its head.
    A video shorter than one interval yields a single frame (§12).
    """
    if not duration_s or duration_s <= 0:
        return interval_s, max_frames
    if duration_s <= interval_s:
        return max(duration_s / 2, 0.1), 1
    count = min(max_frames, max(1, math.floor(duration_s / interval_s)))
    return duration_s / count, count


@lru_cache(maxsize=1)
def ffmpeg_binary() -> str:
    """FFMPEG_PATH if set, else the binary imageio-ffmpeg ships, else whatever's on PATH."""
    if settings.ffmpeg_path:
        return settings.ffmpeg_path
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except (ImportError, RuntimeError) as exc:
        logger.warning("imageio-ffmpeg unavailable (%s); falling back to PATH", exc)
        return "ffmpeg"


def parse_duration(ffmpeg_stderr: str) -> float | None:
    """Pull `Duration: 00:01:30.00` out of ffmpeg's banner. None if it isn't there."""
    match = _DURATION_RE.search(ffmpeg_stderr)
    if not match:
        return None
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


async def _probe_duration(video_ref: str) -> float | None:
    """Duration via ffmpeg itself — imageio-ffmpeg bundles no ffprobe.

    `-i` with no output makes ffmpeg print the header and exit non-zero; that's the
    expected path, so the exit code is ignored. None is fine — sampling then
    degrades to a plain fixed interval.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            ffmpeg_binary(),
            "-hide_banner",
            "-i", video_ref,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
    except OSError as exc:
        logger.warning("ffmpeg unavailable (%s); falling back to fixed-interval sampling", exc)
        return None
    return parse_duration(stderr.decode(errors="ignore"))


async def extract_frames(video_ref: str, out_dir: Path) -> list[Frame]:
    """Fixed-interval keyframes via ffmpeg (§9.3 v1). ffmpeg reads local paths and URLs."""
    out_dir.mkdir(parents=True, exist_ok=True)
    duration = await _probe_duration(video_ref)
    step, count = plan_frame_timestamps(
        duration, settings.critic_frame_interval_seconds, settings.critic_max_frames
    )
    pattern = str(out_dir / "frame_%03d.jpg")
    try:
        proc = await asyncio.create_subprocess_exec(
            ffmpeg_binary(),
            "-y",
            "-i", video_ref,
            "-vf", f"fps=1/{step:.4f}",
            "-frames:v", str(count),
            "-q:v", "3",
            pattern,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
    except FileNotFoundError as exc:
        raise AppError(
            code="FFMPEG_NOT_FOUND",
            message=(
                f"ffmpeg not found at '{ffmpeg_binary()}'. Run "
                f"`pip install -r requirements.txt` (imageio-ffmpeg bundles one) or "
                f"set FFMPEG_PATH — the critic cannot sample frames without it."
            ),
            status_code=503,
        ) from exc

    files = sorted(out_dir.glob("frame_*.jpg"))
    if not files:
        raise AppError(
            code="FRAME_EXTRACTION_FAILED",
            message=f"ffmpeg produced no frames: {stderr.decode(errors='ignore')[-400:]}",
            status_code=422,
        )
    # fps=1/step emits the first frame at ~0 and one every `step` seconds after.
    return [Frame(timestamp_s=i * step, path=str(p)) for i, p in enumerate(files)]


def attach_keyframes(segments: list[Segment], frames: list[Frame]) -> list[Segment]:
    """Point each segment at the frame nearest its midpoint, for future UI use."""
    if not frames:
        return segments
    for segment in segments:
        midpoint = (segment.start_s + segment.end_s) / 2
        nearest = min(frames, key=lambda f: abs(f.timestamp_s - midpoint))
        segment.keyframe_path = nearest.path
    return segments


class CriticService:
    # ---------- personas ----------

    async def create_persona(
        self, session: AsyncSession, *, name: str, system_prompt: str, avatar_url: str | None
    ) -> Persona:
        orm = PersonaORM(
            id=uuid4(), name=name, system_prompt=system_prompt, avatar_url=avatar_url
        )
        session.add(orm)
        await session.flush()
        return self._to_persona(orm)

    async def list_personas(self, session: AsyncSession) -> list[Persona]:
        result = await session.execute(
            select(PersonaORM)
            .where(PersonaORM.deleted_at.is_(None))
            .order_by(PersonaORM.created_at)
        )
        return [self._to_persona(p) for p in result.scalars().all()]

    async def get_persona(self, session: AsyncSession, persona_id: UUID) -> Persona:
        return self._to_persona(await self._get_persona_orm(session, persona_id))

    async def update_persona(
        self, session: AsyncSession, persona_id: UUID, updates: dict
    ) -> Persona:
        orm = await self._get_persona_orm(session, persona_id)
        for key, value in updates.items():
            if value is not None:
                setattr(orm, key, value)
        await session.flush()
        return self._to_persona(orm)

    async def delete_persona(self, session: AsyncSession, persona_id: UUID) -> None:
        orm = await self._get_persona_orm(session, persona_id)
        orm.deleted_at = _now()
        await session.flush()

    async def _get_persona_orm(self, session: AsyncSession, persona_id: UUID) -> PersonaORM:
        orm = await session.get(PersonaORM, persona_id)
        if not orm or orm.deleted_at is not None:
            raise AppError(
                code="PERSONA_NOT_FOUND", message="Persona not found.", status_code=404
            )
        return orm

    def _to_persona(self, orm: PersonaORM) -> Persona:
        return Persona(
            id=orm.id,
            name=orm.name,
            system_prompt=orm.system_prompt,
            avatar_url=orm.avatar_url,
            created_at=orm.created_at,
            updated_at=orm.updated_at,
        )

    # ---------- jobs ----------

    async def create_job(
        self,
        session: AsyncSession,
        *,
        persona_ids: list[UUID],
        video_source: str,
        video_ref: str,
    ) -> CriticJob:
        if not persona_ids:
            raise AppError(
                code="PERSONAS_REQUIRED",
                message="A critic job needs at least one persona.",
                status_code=400,
            )
        found = await session.execute(
            select(PersonaORM.id).where(
                PersonaORM.id.in_(persona_ids), PersonaORM.deleted_at.is_(None)
            )
        )
        known = set(found.scalars().all())
        missing = [str(p) for p in persona_ids if p not in known]
        if missing:
            raise AppError(
                code="PERSONA_NOT_FOUND",
                message=f"Unknown persona ids: {', '.join(missing)}",
                status_code=404,
            )

        orm = CriticJobORM(
            id=uuid4(),
            video_source=video_source,
            video_ref=video_ref,
            persona_ids=[str(p) for p in persona_ids],
            status="PENDING",
            segments=[],
            warnings=[],
        )
        session.add(orm)
        await session.flush()
        return self._to_job(orm)

    async def get_job(self, session: AsyncSession, job_id: UUID) -> CriticJob:
        return self._to_job(await self._get_job_orm(session, job_id))

    async def get_results(self, session: AsyncSession, job_id: UUID) -> dict:
        orm = await self._get_job_orm(session, job_id)
        rows = await session.execute(
            select(CriticJobResultORM)
            .where(CriticJobResultORM.job_id == job_id)
            .order_by(CriticJobResultORM.created_at)
        )
        return {
            "job_id": str(job_id),
            "status": orm.status,
            "tribe_status": orm.tribe_status,
            "warnings": orm.warnings or [],
            "error_message": orm.error_message,
            "segments": orm.segments or [],
            "results": [r.payload for r in rows.scalars().all()],
        }

    async def _get_job_orm(self, session: AsyncSession, job_id: UUID) -> CriticJobORM:
        orm = await session.get(CriticJobORM, job_id)
        if not orm:
            raise AppError(
                code="CRITIC_JOB_NOT_FOUND", message="Critic job not found.", status_code=404
            )
        return orm

    def _to_job(self, orm: CriticJobORM) -> CriticJob:
        return CriticJob(
            id=orm.id,
            video_source=orm.video_source,
            video_ref=orm.video_ref,
            persona_ids=[UUID(p) for p in orm.persona_ids or []],
            tribe_job_id=orm.tribe_job_id,
            tribe_status=orm.tribe_status,
            status=orm.status,
            error_message=orm.error_message,
            warnings=orm.warnings or [],
            created_at=orm.created_at,
            updated_at=orm.updated_at,
        )

    # ---------- background run ----------

    async def _patch(self, job_id: UUID, **fields) -> None:
        """Commit a field update in its own session so pollers see progress live."""
        async with AsyncSessionLocal() as session:
            orm = await session.get(CriticJobORM, job_id)
            if not orm:
                return
            warning = fields.pop("warning", None)
            if warning:
                orm.warnings = [*(orm.warnings or []), warning]
            for key, value in fields.items():
                setattr(orm, key, value)
            await session.commit()

    async def run_job(self, job_id: UUID) -> None:
        """Entry point for the background task. Never raises — failure lands in the row."""
        cleanup_scratch()
        job_dir = _scratch_root() / str(job_id)
        try:
            async with AsyncSessionLocal() as session:
                job = self._to_job(await self._get_job_orm(session, job_id))
                personas = await self._load_personas(session, job.persona_ids)

            await self._patch(job_id, status="EXTRACTING_FRAMES")

            # Frames and TRIBE are independent — never serialize them (§10).
            frames_task = asyncio.create_task(extract_frames(job.video_ref, job_dir / "frames"))
            tribe_task = asyncio.create_task(self._run_tribe(job_id, job))

            try:
                frames = await frames_task
            except Exception:
                tribe_task.cancel()
                raise

            await self._patch(job_id, status="AWAITING_TRIBE")
            outcome = await tribe_task

            segments = outcome.segments or []
            if segments:
                segments = attach_keyframes(segments, frames)
            await self._patch(
                job_id,
                status="CRITIQUING",
                tribe_job_id=outcome.job_id,
                tribe_status=outcome.status,
                segments=[s.model_dump(mode="json") for s in segments],
                warning=outcome.warning,
            )

            # Fan out. One persona failing must not take the others down (§12).
            await asyncio.gather(
                *(
                    self._critique_persona(job_id, persona, frames, segments)
                    for persona in personas
                )
            )
            await self._patch(job_id, status="COMPLETED")
        except AppError as exc:
            logger.warning("Critic job %s failed: %s", job_id, exc.message)
            await self._patch(job_id, status="FAILED", error_message=exc.message)
        except Exception as exc:  # background task, nowhere to propagate
            logger.exception("Critic job %s failed", job_id)
            await self._patch(
                job_id, status="FAILED", error_message=f"{type(exc).__name__}: {exc}"
            )

    async def _load_personas(
        self, session: AsyncSession, persona_ids: list[UUID]
    ) -> list[Persona]:
        result = await session.execute(
            select(PersonaORM).where(PersonaORM.id.in_(persona_ids))
        )
        by_id = {p.id: p for p in result.scalars().all()}
        return [self._to_persona(by_id[pid]) for pid in persona_ids if pid in by_id]

    async def _run_tribe(self, job_id: UUID, job: CriticJob):
        async def on_state(status: str, tribe_job_id: str) -> None:
            await self._patch(job_id, tribe_status=status, tribe_job_id=tribe_job_id)

        if job.video_source == "url":
            return await tribe_client.analyze(video_url=job.video_ref, on_state=on_state)
        return await tribe_client.analyze(video_path=Path(job.video_ref), on_state=on_state)

    async def _critique_persona(
        self, job_id: UUID, persona: Persona, frames: list[Frame], segments: list[Segment]
    ) -> None:
        try:
            output = await critic_agent.critique(
                persona_name=persona.name,
                persona_system_prompt=persona.system_prompt,
                frames=frames,
                segments=segments,
            )
            result = CriticResult(
                job_id=job_id,
                persona_id=persona.id,
                persona_name=persona.name,
                status="COMPLETED",
                critique_text=output.critique_text,
                highlighted_segments=output.highlighted_segments,
                reasoning_details=output.reasoning_details,
                model=output.model,
                created_at=_now(),
            )
        except Exception as exc:  # noqa: BLE001 — isolate this persona's failure
            logger.warning("Critique failed for persona %s: %s", persona.id, exc)
            result = CriticResult(
                job_id=job_id,
                persona_id=persona.id,
                persona_name=persona.name,
                status="FAILED",
                critique_text="",
                error_message=f"{type(exc).__name__}: {exc}",
                created_at=_now(),
            )

        async with AsyncSessionLocal() as session:
            session.add(
                CriticJobResultORM(
                    id=uuid4(),
                    job_id=job_id,
                    persona_id=persona.id,
                    payload=result.model_dump(mode="json"),
                )
            )
            await session.commit()


critic_service = CriticService()
