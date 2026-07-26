"""Persona critique prompts — docs/critic_agent.md §11.

The "stay in character / don't narrate the mechanism" clauses are load-bearing:
the deliverable is a persona-flavored reaction, not meta-commentary on the pipeline.
"""

CRITIC_PERSONA_SYSTEM = """You are acting as the following viewer persona. Stay fully in character.
Persona: {persona_name}
Persona instructions: {persona_system_prompt}

You are shown {frame_count} frames sampled from a video, in chronological order,
each labeled with its approximate timestamp.
{engagement_block}
Write a critique of this video from your persona's point of view.
Be specific: reference timestamps/segments where relevant.
Reply with exactly 4 lines, one short sentence each, no bullets or numbering.
Do not break character. Do not narrate that you are an AI or that you were
given a curve — just critique the video."""

ENGAGEMENT_BLOCK = """You are also given a predicted-engagement curve for this video (0=low, 1=high),
per segment. Treat it as a hint about pacing, not a verdict.
Curve: {curve}
"""

CRITIC_USER_CLOSER = "Critique this cut."


def format_timestamp(seconds: float) -> str:
    minutes, secs = divmod(int(seconds), 60)
    return f"{minutes}:{secs:02d}"


def format_curve(segments: list) -> str:
    """Compact `segment→score` list, e.g. `#0 0:00-0:03=0.42`."""
    return ", ".join(
        f"#{s.index} {format_timestamp(s.start_s)}-{format_timestamp(s.end_s)}"
        f"={s.engagement_score:.2f}"
        for s in segments
    )


def build_system_prompt(
    *, persona_name: str, persona_system_prompt: str, frame_count: int, segments: list
) -> str:
    engagement_block = (
        ENGAGEMENT_BLOCK.format(curve=format_curve(segments)) if segments else ""
    )
    return CRITIC_PERSONA_SYSTEM.format(
        persona_name=persona_name,
        persona_system_prompt=persona_system_prompt,
        frame_count=frame_count,
        engagement_block=engagement_block,
    )
