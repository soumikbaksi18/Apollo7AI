"""TRIBE v2 (Brain API) adapter — submit, poll, download, derive engagement scores.

docs/tribe.md + docs/critic_agent.md §9.1/§9.4.

Operational notes that shape this module:
  - The endpoint has no auth. Every call must originate server-side; never proxy it.
  - Result files are cleaned up ~6h after completion, so we download and reduce to
    Segment[] the moment the job reports COMPLETED — nothing is deferred.
  - `preds` dimensionality is undocumented. We treat it as opaque and degrade to
    "no engagement curve" rather than guessing (§12).
"""

from __future__ import annotations

import asyncio
import io
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import httpx
import numpy as np

from app.config import settings
from app.domain.critic import Segment, TribeStatus

logger = logging.getLogger(__name__)

TERMINAL_STATES = {"COMPLETED", "FAILED", "DELETED"}


@dataclass
class TribeOutcome:
    """Result of one full TRIBE round-trip. Never raises — failure is data."""

    status: TribeStatus
    job_id: str | None = None
    segments: list[Segment] | None = None
    warning: str | None = None


def _reduce_preds(preds: np.ndarray) -> np.ndarray | None:
    """One scalar per segment via L2 norm over the trailing axes (§9.4 step 2)."""
    if preds.ndim == 1:
        return np.abs(preds.astype(np.float64))
    if preds.ndim >= 2:
        flat = preds.reshape(preds.shape[0], -1).astype(np.float64)
        return np.linalg.norm(flat, axis=1)
    return None


def _normalize(raw: np.ndarray) -> np.ndarray:
    """Min-max to [0,1]. A flat curve carries no information — call it 0.5."""
    lo, hi = float(np.nanmin(raw)), float(np.nanmax(raw))
    if not np.isfinite(lo) or not np.isfinite(hi) or hi - lo < 1e-12:
        return np.full(raw.shape, 0.5)
    return (raw - lo) / (hi - lo)


def _segment_bounds(segments: np.ndarray, index: int) -> tuple[float, float]:
    """`segments` shape is undocumented; accept (n,2) pairs, else fall back to index."""
    try:
        row = np.asarray(segments[index]).ravel().astype(np.float64)
        if row.size >= 2:
            return float(row[0]), float(row[1])
        if row.size == 1:
            return float(row[0]), float(row[0])
    except Exception as exc:  # noqa: BLE001 — shape is genuinely unknown, never trust it
        logger.debug("Unreadable TRIBE segment row %s: %s", index, exc)
    return float(index), float(index + 1)


def parse_npz(data: bytes) -> tuple[list[Segment] | None, str | None]:
    """Reduce a TRIBE .npz into Segment[]. Returns (segments, warning)."""
    try:
        archive = np.load(io.BytesIO(data), allow_pickle=False)
    except Exception as exc:  # noqa: BLE001
        return None, f"Could not read TRIBE .npz: {type(exc).__name__}"

    if "preds" not in archive.files or "segments" not in archive.files:
        return None, f"TRIBE .npz missing preds/segments (got {archive.files})"

    preds, segments = archive["preds"], archive["segments"]
    if preds.shape[0] != segments.shape[0]:
        return None, (
            f"TRIBE preds/segments shape mismatch "
            f"({preds.shape} vs {segments.shape}); skipping engagement curve"
        )

    raw = _reduce_preds(preds)
    if raw is None or raw.size == 0:
        return None, f"Could not reduce TRIBE preds of shape {preds.shape} to a scalar"

    logger.info("TRIBE preds %s reduced via L2 norm over trailing axes", preds.shape)
    scores = _normalize(raw)
    out: list[Segment] = []
    for i, score in enumerate(scores):
        start_s, end_s = _segment_bounds(segments, i)
        out.append(
            Segment(
                index=i,
                start_s=start_s,
                end_s=end_s,
                engagement_score=float(np.clip(score, 0.0, 1.0)),
            )
        )
    return out, None


class TribeClient:
    def __init__(self, base_url: str | None = None) -> None:
        self.base_url = (base_url or settings.tribe_base_url).rstrip("/")

    async def submit_upload(self, client: httpx.AsyncClient, video_path: Path) -> str:
        with video_path.open("rb") as fh:
            response = await client.post(
                f"{self.base_url}/api/v1/jobs/analyze",
                files={"video": (video_path.name, fh, "video/mp4")},
            )
        response.raise_for_status()
        return response.json()["job_id"]

    async def submit_url(self, client: httpx.AsyncClient, video_url: str) -> str:
        response = await client.post(
            f"{self.base_url}/api/v1/jobs/analyze-url",
            json={"video_url": video_url},
        )
        response.raise_for_status()
        return response.json()["job_id"]

    async def get_status(self, client: httpx.AsyncClient, job_id: str) -> dict:
        """Full status body — `error_message` is the only clue when a job FAILS."""
        response = await client.get(f"{self.base_url}/api/v1/jobs/{job_id}/status")
        response.raise_for_status()
        return response.json()

    async def download_result(self, client: httpx.AsyncClient, job_id: str) -> bytes:
        response = await client.get(f"{self.base_url}/api/v1/jobs/{job_id}/result")
        response.raise_for_status()
        return response.content

    async def analyze(
        self,
        *,
        video_path: Path | None = None,
        video_url: str | None = None,
        on_state: Callable[[str, str], Awaitable[None]] | None = None,
    ) -> TribeOutcome:
        """Full submit → poll → download → parse. Degrades instead of raising (§12)."""
        timeout = httpx.Timeout(60.0, read=300.0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                if video_path is not None:
                    job_id = await self.submit_upload(client, video_path)
                elif video_url:
                    job_id = await self.submit_url(client, video_url)
                else:
                    return TribeOutcome(status="SKIPPED", warning="No video source for TRIBE.")

                if on_state:
                    await on_state("PENDING", job_id)

                deadline = (
                    asyncio.get_running_loop().time() + settings.tribe_timeout_seconds
                )
                last = "PENDING"
                detail = None
                while True:
                    if asyncio.get_running_loop().time() > deadline:
                        return TribeOutcome(
                            status="TIMEOUT",
                            job_id=job_id,
                            warning=(
                                f"TRIBE job {job_id} did not finish within "
                                f"{settings.tribe_timeout_seconds}s; proceeding VLM-only."
                            ),
                        )
                    body = await self.get_status(client, job_id)
                    status = str(body.get("status") or "PENDING")
                    detail = body.get("error_message")
                    if status != last:
                        last = status
                        if on_state:
                            await on_state(status, job_id)
                    if status in TERMINAL_STATES:
                        break
                    await asyncio.sleep(settings.tribe_poll_interval_seconds)

                if last != "COMPLETED":
                    reason = f": {detail}" if detail else ""
                    logger.warning("TRIBE job %s ended %s%s", job_id, last, reason)
                    return TribeOutcome(
                        status="FAILED",
                        job_id=job_id,
                        warning=f"TRIBE job {job_id} ended {last}{reason}; proceeding VLM-only.",
                    )

                # ~6h TTL on the result file — download immediately, never defer.
                payload = await self.download_result(client, job_id)
        except Exception as exc:  # TRIBE must never fail the critic job
            logger.warning("TRIBE call failed: %s", exc, exc_info=True)
            return TribeOutcome(
                status="FAILED",
                warning=f"TRIBE unreachable ({type(exc).__name__}); proceeding VLM-only.",
            )

        segments, warning = parse_npz(payload)
        if segments is None:
            logger.warning("TRIBE result unusable: %s", warning)
            return TribeOutcome(status="COMPLETED", job_id=job_id, warning=warning)
        return TribeOutcome(status="COMPLETED", job_id=job_id, segments=segments)


tribe_client = TribeClient()
