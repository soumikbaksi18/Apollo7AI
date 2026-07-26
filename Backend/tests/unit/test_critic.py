import io

import numpy as np
import pytest

from app.agents.critic_agent import (
    NoFramesError,
    build_messages,
    extract_highlighted_segments,
    to_lines,
)
from app.agents.prompts.critic_prompts import build_system_prompt, format_timestamp
from app.domain.critic import Frame, Segment
from app.integrations.tribe import parse_npz
from app.services.critic_service import (
    attach_keyframes,
    parse_duration,
    plan_frame_timestamps,
)


def _npz(preds, segments):
    buf = io.BytesIO()
    np.savez(buf, preds=np.asarray(preds), segments=np.asarray(segments))
    return buf.getvalue()


def test_parse_npz_normalizes_engagement_to_unit_range():
    # 3 segments x 4 latent dims — rows reduce to L2 norms 2, 4, 6 → 0.0, 0.5, 1.0
    preds = [[1, 1, 1, 1], [2, 2, 2, 2], [3, 3, 3, 3]]
    segments, warning = parse_npz(_npz(preds, [[0, 2], [2, 4], [4, 6]]))
    assert warning is None
    assert [s.engagement_score for s in segments] == [0.0, 0.5, 1.0]
    assert (segments[1].start_s, segments[1].end_s) == (2.0, 4.0)


def test_parse_npz_flat_preds_do_not_divide_by_zero():
    segments, warning = parse_npz(_npz([[1, 1], [1, 1]], [[0, 2], [2, 4]]))
    assert warning is None
    assert [s.engagement_score for s in segments] == [0.5, 0.5]


def test_parse_npz_shape_mismatch_degrades_instead_of_raising():
    segments, warning = parse_npz(_npz([[1, 1], [2, 2], [3, 3]], [[0, 2], [2, 4]]))
    assert segments is None
    assert "mismatch" in warning


def test_parse_npz_missing_arrays_degrades():
    buf = io.BytesIO()
    np.savez(buf, something_else=np.zeros(3))
    segments, warning = parse_npz(buf.getvalue())
    assert segments is None and "missing" in warning


def test_parse_duration_from_ffmpeg_banner():
    stderr = (
        "Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'cut.mp4':\n"
        "  Duration: 00:01:30.05, start: 0.000000, bitrate: 1201 kb/s\n"
        "  Stream #0:0: Video: h264, yuv420p, 640x360, 24 fps\n"
    )
    assert parse_duration(stderr) == 90.05  # 1m30.05s


def test_parse_duration_handles_hours():
    assert parse_duration("  Duration: 02:01:30.00, start: 0.0\n") == 7290.0


def test_parse_duration_returns_none_when_absent():
    """No duration line (e.g. a live stream) — sampling degrades to fixed interval."""
    assert parse_duration("cut.mp4: Invalid data found when processing input\n") is None


async def test_tribe_failure_surfaces_the_server_error_message():
    """A bare 'FAILED' is undiagnosable — /status's error_message must reach the job."""
    import httpx

    from app.integrations.tribe import TribeClient

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/analyze-url"):
            return httpx.Response(200, json={"job_id": "job-1", "status": "PENDING"})
        return httpx.Response(
            200,
            json={
                "job_id": "job-1",
                "status": "FAILED",
                "error_message": "Can't load the model for 'facebook/vjepa2-vitg-fpc64-256'.",
            },
        )

    client = TribeClient()
    transport = httpx.MockTransport(handler)
    real = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs["transport"] = transport
        return real(*args, **kwargs)

    httpx.AsyncClient = patched
    try:
        outcome = await client.analyze(video_url="https://example.com/v.mp4")
    finally:
        httpx.AsyncClient = real

    assert outcome.status == "FAILED"
    assert outcome.segments is None
    assert "vjepa2" in outcome.warning
    assert "proceeding VLM-only" in outcome.warning


def test_frame_plan_uses_fixed_interval_when_under_the_cap():
    # 20s at 3s intervals = 6 frames, under the cap of 10
    step, count = plan_frame_timestamps(20.0, 3.0, 10)
    assert count == 6
    assert step * count == 20.0


def test_frame_plan_widens_step_to_span_long_videos():
    # 300s would be 100 frames at 3s — must still cover the whole cut, not just the head
    step, count = plan_frame_timestamps(300.0, 3.0, 10)
    assert count == 10
    assert step == 30.0


def test_frame_plan_handles_video_shorter_than_one_interval():
    step, count = plan_frame_timestamps(1.5, 3.0, 10)
    assert count == 1 and step == 0.75


def test_frame_plan_without_duration_falls_back_to_fixed_interval():
    assert plan_frame_timestamps(None, 3.0, 10) == (3.0, 10)


def test_highlighted_segments_from_timestamps_and_refs():
    segments = [
        Segment(index=0, start_s=0, end_s=10, engagement_score=0.9),
        Segment(index=1, start_s=10, end_s=20, engagement_score=0.2),
        Segment(index=2, start_s=20, end_s=30, engagement_score=0.5),
    ]
    text = "The cut dies at 0:14, and segment #2 never recovers."
    assert extract_highlighted_segments(text, segments) == [1, 2]


def test_highlighted_segments_empty_without_a_curve():
    assert extract_highlighted_segments("dead at 0:14", []) == []


def test_highlighted_segments_boundary_belongs_to_the_later_segment():
    """Adjacent segments share an endpoint — 0:10 is the start of #1, not the end of #0."""
    segments = [
        Segment(index=0, start_s=0, end_s=10, engagement_score=0.5),
        Segment(index=1, start_s=10, end_s=20, engagement_score=0.5),
    ]
    assert extract_highlighted_segments("it turns at 0:10", segments) == [1]
    # ...but the very last endpoint has no later segment to fall into
    assert extract_highlighted_segments("ends at 0:20", segments) == [1]
    assert extract_highlighted_segments("way past it at 9:59", segments) == []


def test_attach_keyframes_picks_the_frame_nearest_each_midpoint():
    segments = [
        Segment(index=0, start_s=0, end_s=6, engagement_score=0.5),
        Segment(index=1, start_s=6, end_s=12, engagement_score=0.5),
    ]
    frames = [Frame(timestamp_s=0, path="a.jpg"), Frame(timestamp_s=9, path="b.jpg")]
    attached = attach_keyframes(segments, frames)
    assert attached[0].keyframe_path == "a.jpg"
    assert attached[1].keyframe_path == "b.jpg"


def test_system_prompt_includes_curve_only_when_segments_exist():
    kwargs = {"persona_name": "Gen-Z scroller", "persona_system_prompt": "Hates slow intros", "frame_count": 4}
    with_curve = build_system_prompt(
        segments=[Segment(index=0, start_s=0, end_s=3, engagement_score=0.42)], **kwargs
    )
    assert "#0 0:00-0:03=0.42" in with_curve
    assert "Do not break character" in with_curve

    without = build_system_prompt(segments=[], **kwargs)
    assert "engagement" not in without.lower()
    assert "Gen-Z scroller" in without


def test_build_messages_interleaves_frames_with_timestamps(tmp_path):
    # 1x1 white JPEG — enough to prove the block layout without pulling in Pillow
    jpeg = bytes.fromhex(
        "ffd8ffe000104a46494600010100000100010000ffdb004300ffffffffffffffffffffffffffff"
        "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
        "ffffffffffffffffffffffffffffffffffc2000b080001000101011100ffc40014000100000000"
        "000000000000000000000009ffda0008010100000000013fffd9"
    )
    path = tmp_path / "f.jpg"
    path.write_bytes(jpeg)
    messages = build_messages(
        persona_name="Studio exec",
        persona_system_prompt="Cares about runtime",
        frames=[Frame(timestamp_s=0, path=str(path)), Frame(timestamp_s=63, path=str(path))],
        segments=[],
    )
    user = messages[1]["content"]
    assert [c["type"] for c in user] == ["image_url", "text", "image_url", "text", "text"]
    assert user[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert user[1]["text"] == "t=0:00" and user[3]["text"] == "t=1:03"
    assert "shown 2 frames" in messages[0]["content"]


def test_build_messages_refuses_when_no_frame_is_readable():
    """A critique ungrounded in frames is worse than none (G3)."""
    with pytest.raises(NoFramesError):
        build_messages(
            persona_name="Gen-Z scroller",
            persona_system_prompt="Hates slow intros",
            frames=[Frame(timestamp_s=0, path="does-not-exist.jpg")],
            segments=[Segment(index=0, start_s=0, end_s=3, engagement_score=0.5)],
        )


def test_to_lines_splits_a_paragraph_into_four():
    """The model answers with one paragraph despite the prompt — enforce the shape."""
    text = "One thing. Two thing! Three thing? Four thing. Five thing. Six thing."
    assert to_lines(text).splitlines() == [
        "One thing.",
        "Two thing!",
        "Three thing?",
        "Four thing.",
    ]


def test_to_lines_splits_sentences_glued_without_a_space():
    """Observed live: the model drops the space after a period."""
    text = "Opens strong.Then it sags at 0:27.The reveal lands.But the ending rushes."
    assert to_lines(text).splitlines() == [
        "Opens strong.",
        "Then it sags at 0:27.",
        "The reveal lands.",
        "But the ending rushes.",
    ]


def test_to_lines_does_not_split_decimals():
    assert to_lines("Runtime is 1.5 minutes long.") == "Runtime is 1.5 minutes long."


def test_to_lines_keeps_existing_lines_and_strips_bullets():
    text = "- First point\n2. Second point\n\n* Third point\nFourth\nFifth"
    assert to_lines(text).splitlines() == [
        "First point",
        "Second point",
        "Third point",
        "Fourth",
    ]


def test_to_lines_does_not_pad_when_short():
    assert to_lines("Only one sentence.") == "Only one sentence."
    assert to_lines("") == ""


def test_format_timestamp():
    assert format_timestamp(0) == "0:00"
    assert format_timestamp(74.6) == "1:14"
