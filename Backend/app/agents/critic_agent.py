"""Critic agent — one persona-voiced critique per call, via OpenRouter VLM.

docs/critic_agent.md §9.2/§11. Sends sampled keyframes as image content blocks
alongside the persona's own instructions and (optionally) the TRIBE engagement curve.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import random
import re
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

from app.agents.prompts.critic_prompts import (
    CRITIC_USER_CLOSER,
    build_system_prompt,
    format_timestamp,
)
from app.config import settings
from app.domain.critic import Frame, Segment

logger = logging.getLogger(__name__)

PROMPT_VERSION = "critic_agent_v1"
RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}
_TIMESTAMP_RE = re.compile(r"\b(\d{1,2}):([0-5]\d)\b")
_SEGMENT_REF_RE = re.compile(r"#(\d{1,3})\b")
# Split after .!? on whitespace OR directly before a capital — the model frequently
# drops the space ("...segment.Those rainbow blurs..."), which glues sentences together.
# ponytail: naive splitter. It will also cut "U.S. Army"; abbreviations don't show up
# in critique prose, so swap for a real segmenter only if that stops being true.
_SENTENCE_RE = re.compile(r"(?<=[.!?])(?:\s+|(?=[A-Z]))")
_BULLET_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s*")
CRITIQUE_LINES = 4


@dataclass
class CritiqueOutput:
    critique_text: str
    highlighted_segments: list[int]
    reasoning_details: list[dict] | None
    model: str


class CircuitOpen(Exception):
    """Upstream is failing hard enough that further personas should not pile on."""


class NoFramesError(Exception):
    """Nothing visual to critique — refuse rather than invent one."""


class _CircuitBreaker:
    """Trip after N consecutive upstream failures, reset after a cooldown.

    ponytail: in-process and per-worker. Move to Redis if the backend ever runs
    more than one replica against the same free-tier quota.
    """

    def __init__(self, threshold: int = 5, cooldown_seconds: float = 60.0) -> None:
        self.threshold = threshold
        self.cooldown_seconds = cooldown_seconds
        self._failures = 0
        self._opened_at: float | None = None

    def check(self) -> None:
        if self._opened_at is None:
            return
        if time.monotonic() - self._opened_at < self.cooldown_seconds:
            raise CircuitOpen(
                f"OpenRouter circuit open after {self._failures} consecutive failures; "
                f"retry in ~{self.cooldown_seconds:.0f}s."
            )
        self._opened_at = None
        self._failures = 0

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = None

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self.threshold and self._opened_at is None:
            self._opened_at = time.monotonic()


def is_openrouter_configured() -> bool:
    return bool(settings.openrouter_api_key)


def _encode_frame(path: str) -> str | None:
    try:
        data = Path(path).read_bytes()
    except OSError as exc:
        logger.warning("Could not read keyframe %s: %s", path, exc)
        return None
    return f"data:image/jpeg;base64,{base64.b64encode(data).decode()}"


def build_messages(
    *,
    persona_name: str,
    persona_system_prompt: str,
    frames: list[Frame],
    segments: list[Segment],
) -> list[dict]:
    """System + a single user turn of [image, 't=0:03'] pairs, chronological."""
    content: list[dict] = []
    for frame in frames:
        url = _encode_frame(frame.path)
        if not url:
            continue
        content.append({"type": "image_url", "image_url": {"url": url}})
        content.append({"type": "text", "text": f"t={format_timestamp(frame.timestamp_s)}"})

    image_count = len([c for c in content if c["type"] == "image_url"])
    if not image_count:
        # The model will happily critique thin air off the curve alone. A critique
        # not grounded in frames is worse than no critique (G3).
        raise NoFramesError(
            f"No readable keyframes for persona '{persona_name}' "
            f"({len(frames)} frame path(s) unreadable)."
        )
    content.append({"type": "text", "text": CRITIC_USER_CLOSER})

    system = build_system_prompt(
        persona_name=persona_name,
        persona_system_prompt=persona_system_prompt,
        frame_count=image_count,
        segments=segments,
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": content},
    ]


def to_lines(text: str, limit: int = CRITIQUE_LINES) -> str:
    """Trim a critique to `limit` lines, one sentence each.

    The prompt asks for this, but the model reliably answers with one paragraph,
    so the shape is enforced here rather than hoped for.
    """
    lines = [_BULLET_RE.sub("", line).strip() for line in text.splitlines() if line.strip()]
    if len(lines) < 2:
        lines = [s.strip() for s in _SENTENCE_RE.split(text.strip()) if s.strip()]
    return "\n".join(lines[:limit])


def extract_highlighted_segments(text: str, segments: list[Segment]) -> list[int]:
    """Segments the critique explicitly calls out, via `m:ss` or `#index` references."""
    if not segments:
        return []
    hits: set[int] = set()
    for match in _SEGMENT_REF_RE.finditer(text):
        index = int(match.group(1))
        if any(s.index == index for s in segments):
            hits.add(index)
    last = max(segments, key=lambda s: s.end_s)
    for match in _TIMESTAMP_RE.finditer(text):
        at = int(match.group(1)) * 60 + int(match.group(2))
        # Adjacent segments share an endpoint, so the boundary belongs to the later
        # one — half-open [start, end), with the final segment closed at the end.
        for segment in segments:
            if segment.start_s <= at < segment.end_s:
                hits.add(segment.index)
                break
        else:
            if at == last.end_s:
                hits.add(last.index)
    return sorted(hits)


class CriticAgent:
    name = "critic_agent"

    def __init__(self) -> None:
        self._breaker = _CircuitBreaker()

    async def critique(
        self,
        *,
        persona_name: str,
        persona_system_prompt: str,
        frames: list[Frame],
        segments: list[Segment],
    ) -> CritiqueOutput:
        messages = build_messages(
            persona_name=persona_name,
            persona_system_prompt=persona_system_prompt,
            frames=frames,
            segments=segments,
        )
        if not is_openrouter_configured():
            return self._mock(persona_name, frames, segments)

        self._breaker.check()
        raw, reasoning_details, model = await self._call_openrouter(messages)
        text = to_lines(raw)
        return CritiqueOutput(
            critique_text=text,
            # Highlight from the trimmed text so the curve marks only what's shown.
            highlighted_segments=extract_highlighted_segments(text, segments),
            reasoning_details=reasoning_details,
            model=model,
        )

    async def _call_openrouter(
        self, messages: list[dict]
    ) -> tuple[str, list[dict] | None, str]:
        """Retry-with-backoff on 429/5xx (§9.2 — `:free` tier throttles aggressively)."""
        payload = {
            "model": settings.critic_vlm_model,
            "messages": messages,
            # reasoning_details is preserved verbatim so a follow-up turn
            # ("look again at 0:14") can echo it back unmodified.
            "reasoning": {"enabled": True},
        }
        headers = {
            "Authorization": f"Bearer {settings.openrouter_api_key}",
            "Content-Type": "application/json",
        }
        last_error: Exception | None = None
        timeout = httpx.Timeout(30.0, read=float(settings.agent_timeout_seconds))

        for attempt in range(1, settings.critic_vlm_max_attempts + 1):
            try:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.post(
                        f"{settings.openrouter_base_url.rstrip('/')}/chat/completions",
                        json=payload,
                        headers=headers,
                    )
                if response.status_code in RETRYABLE_STATUS:
                    raise httpx.HTTPStatusError(
                        f"OpenRouter {response.status_code}: {response.text[:300]}",
                        request=response.request,
                        response=response,
                    )
                response.raise_for_status()
                body = response.json()
                message = (body.get("choices") or [{}])[0].get("message") or {}
                text = (message.get("content") or "").strip()
                if not text:
                    raise ValueError(f"OpenRouter returned no content: {str(body)[:300]}")
                self._breaker.record_success()
                model = body.get("model") or settings.critic_vlm_model
                return text, message.get("reasoning_details"), model
            except Exception as exc:  # noqa: BLE001 — caller converts to a FAILED result
                last_error = exc
                if attempt >= settings.critic_vlm_max_attempts:
                    break
                backoff = (2 ** (attempt - 1)) + random.uniform(0, 0.5)
                logger.warning(
                    "OpenRouter attempt %s/%s failed (%s); retrying in %.1fs",
                    attempt,
                    settings.critic_vlm_max_attempts,
                    exc,
                    backoff,
                )
                await asyncio.sleep(backoff)

        self._breaker.record_failure()
        raise last_error or RuntimeError("OpenRouter call failed")

    def _mock(
        self, persona_name: str, frames: list[Frame], segments: list[Segment]
    ) -> CritiqueOutput:
        """No OPENROUTER_API_KEY — keep the harness runnable end-to-end."""
        weakest = min(segments, key=lambda s: s.engagement_score) if segments else None
        span = format_timestamp(frames[-1].timestamp_s) if frames else "0:00"
        beat = (
            f" The stretch around {format_timestamp(weakest.start_s)} is where it sags."
            if weakest
            else ""
        )
        return CritiqueOutput(
            critique_text=(
                f"[mock critique as {persona_name}] Saw {len(frames)} frames through "
                f"{span}.{beat} Set OPENROUTER_API_KEY for a real persona critique."
            ),
            highlighted_segments=[weakest.index] if weakest else [],
            reasoning_details=None,
            model="mock",
        )


critic_agent = CriticAgent()
