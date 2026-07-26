import asyncio
import os
import shutil
import subprocess
import wave
from base64 import b64decode
from io import BytesIO
from pathlib import Path
from typing import Any
from uuid import uuid4

import app.api.v1.cinematic as cinematic_routes
import pytest
from app.config import Settings
from app.core.database import engine
from app.integrations.media_service.cinematic_asset_service import (
    CharacterJob,
    GeneratedImage,
)
from app.integrations.media_service.cinematic_audio_service import AudioRender
from app.integrations.media_service.cinematic_render import local_cinematic_renderer
from app.main import app
from app.services.cinematic_service import CinematicProductionService
from fastapi.testclient import TestClient

pytestmark = pytest.mark.integration

PNG = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def wav_bytes(duration_seconds: int = 1) -> bytes:
    output = BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(48_000)
        audio.writeframes(b"\0\0" * 48_000 * duration_seconds)
    return output.getvalue()


class FakeAssetClient:
    async def generate_image(self, **_: Any) -> GeneratedImage:
        return GeneratedImage(content=PNG, model="gpt-image-2")

    async def create_character_job(self, **_: Any) -> CharacterJob:
        return CharacterJob(job_id="character-job-1", status="queued")

    async def character_status(self, job_id: str) -> CharacterJob:
        return CharacterJob(
            job_id=job_id,
            status="completed",
            stage="completed",
            assets={"angle_grid": {"available": True}},
            costs={"total_observed_usd": 0.12},
        )

    async def character_asset(self, **_: Any) -> tuple[bytes, str]:
        return PNG, "image/png"


class FakeAudioClient:
    async def render(self, **_: Any) -> AudioRender:
        return AudioRender(
            job_id="audio-job-1",
            duration_seconds=30,
            audio_url="/out/audio-job-1/final.wav",
            captions_url="/out/audio-job-1/captions.srt",
            has_music=True,
            voices={"Narrator": "fictional-voice-1"},
            captions=[{"text": "The last signal."}],
            cue_sheet=[{"at_seconds": 0, "event": "music_in"}],
        )

    async def asset(self, path: str) -> tuple[bytes, str]:
        if path.endswith(".srt"):
            return (
                b"1\n00:00:00,000 --> 00:00:01,000\nThe last signal.\n",
                "application/x-subrip",
            )
        return wav_bytes(), "audio/wav"


class FakeVideoClient:
    def __init__(self, final_video: bytes):
        self.final_video = final_video
        self.approved_scenes: list[str] = []
        self.attached_audio_scenes: list[str] = []
        self.revised_assets: list[str] = []
        self.retried_scenes: list[str] = []
        self.force_attention = False

    async def create_job(self, *_: Any, **__: Any) -> dict[str, Any]:
        return {
            "job_id": "video-job-1",
            "status": "accepted",
            "status_url": "/v1/video-jobs/video-job-1",
        }

    def _anchor_assets(self) -> dict[str, dict[str, Any]]:
        assets = {
            f"anchor-{index}": {
                "asset_id": f"anchor-{index}",
                "scene_id": f"shot_{index:03d}",
                "kind": "start_frame",
                "current_version": (
                    2 if f"anchor-{index}" in self.revised_assets else 1
                ),
                "versions": [
                    {
                        "version": 1,
                        "sha256": f"anchor-sha-{index}",
                        "bytes": len(PNG),
                        "mime_type": "image/png",
                        "content_url": "provider-private",
                        "created_at": "2026-07-26T00:00:00Z",
                        "review_state": "pending",
                    },
                    *(
                        [
                            {
                                "version": 2,
                                "sha256": f"anchor-sha-{index}-revised",
                                "bytes": len(PNG),
                                "mime_type": "image/png",
                                "content_url": "provider-private",
                                "created_at": "2026-07-26T00:01:00Z",
                                "review_state": "pending",
                            }
                        ]
                        if f"anchor-{index}" in self.revised_assets
                        else []
                    ),
                ],
                "shared_by": [],
            }
            for index in range(1, 6)
        }
        for index in range(1, 6):
            if f"shot_{index:03d}" not in self.attached_audio_scenes:
                continue
            assets[f"audio-{index}"] = {
                "asset_id": f"audio-{index}",
                "scene_id": f"shot_{index:03d}",
                "kind": "scene_audio",
                "current_version": 1,
                "versions": [
                    {
                        "version": 1,
                        "sha256": f"audio-sha-{index}",
                        "bytes": len(wav_bytes()),
                        "mime_type": "audio/wav",
                        "content_url": "provider-private",
                        "created_at": "2026-07-26T00:00:00Z",
                        "review_state": "pending",
                    }
                ],
                "shared_by": [],
            }
        return assets

    async def status(self, job_id: str) -> dict[str, Any]:
        assets = self._anchor_assets()
        scenes = [
            {
                "scene_id": f"shot_{index:03d}",
                "sequence_number": index,
                "title": f"Scene {index}",
                "status": (
                    "needs_attention"
                    if self.force_attention and index == 1
                    else (
                        "completed"
                        if self.approved_scenes
                        else "awaiting_approval"
                    )
                ),
                "scene_version": (
                    2 if f"anchor-{index}" in self.revised_assets else 1
                ),
                "shot_ids": [f"shot_{index:03d}"],
                "asset_ids": [f"anchor-{index}"],
                "audio_asset_id": (
                    f"audio-{index}"
                    if f"shot_{index:03d}" in self.attached_audio_scenes
                    else None
                ),
                "video_attempts": [
                    {
                        "attempt": 1,
                        "status": "passed",
                        "critic": {
                            "passed": True,
                            "identity_score": 9.2,
                            "anchor_score": 9.0,
                            "continuity_score": 8.9,
                            "action_score": 9.1,
                            "camera_score": 8.8,
                            "overall_score": 9.0,
                        },
                    }
                ],
                "completed_video_asset_id": (
                    f"scene-video-{index}" if self.approved_scenes else None
                ),
            }
            for index in range(1, 6)
        ]
        if self.force_attention:
            return {
                "job_id": job_id,
                "state_version": 5,
                "status": "needs_attention",
                "stage": "needs_attention",
                "scenes": scenes,
                "assets": assets,
                "costs": {"total_observed_usd": 1.5},
            }
        if not self.approved_scenes:
            return {
                "job_id": job_id,
                "state_version": 3 if self.revised_assets else 2,
                "status": "awaiting_scene_approval",
                "stage": "awaiting_scene_approval",
                "scenes": scenes,
                "assets": assets,
                "costs": {"total_observed_usd": 0.75},
            }
        for index in range(1, 6):
            assets[f"scene-video-{index}"] = {
                "asset_id": f"scene-video-{index}",
                "scene_id": f"shot_{index:03d}",
                "kind": "scene_video",
                "current_version": 1,
                "versions": [],
                "shared_by": [],
            }
        assets["project-video"] = {
            "asset_id": "project-video",
            "scene_id": "project",
            "kind": "project_video",
            "current_version": 1,
            "versions": [
                {
                    "version": 1,
                    "sha256": "provider-master-sha",
                    "bytes": len(self.final_video),
                    "mime_type": "video/mp4",
                    "content_url": "provider-private",
                    "created_at": "2026-07-26T00:00:00Z",
                    "review_state": "approved",
                }
            ],
            "shared_by": [],
        }
        return {
            "job_id": job_id,
            "state_version": 4,
            "status": "completed",
            "stage": "completed",
            "scenes": scenes,
            "assets": assets,
            "final_video_asset_id": "project-video",
            "model_versions": {"video": "veo-3.1"},
            "costs": {"total_observed_usd": 2.5},
            "provider_events": [{"provider": "gemini", "status": "completed"}],
        }

    async def approve_scene(self, **data: Any) -> dict[str, Any]:
        self.approved_scenes.append(str(data["scene_id"]))
        return {"accepted": True}

    async def attach_scene_audio(self, **data: Any) -> dict[str, Any]:
        self.attached_audio_scenes.append(str(data["scene_id"]))
        return {"accepted": True}

    async def revise_scene_asset(self, **data: Any) -> dict[str, Any]:
        self.revised_assets.append(str(data["asset_id"]))
        return {"accepted": True}

    async def retry_scene_video(self, **data: Any) -> dict[str, Any]:
        self.retried_scenes.append(str(data["scene_id"]))
        self.force_attention = False
        return {"accepted": True}

    async def asset(
        self,
        *,
        asset_id: str,
        **_: Any,
    ) -> tuple[bytes, str]:
        if asset_id == "project-video":
            return self.final_video, "video/mp4"
        return PNG, "image/png"


def provider_video(path: Path) -> bytes:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg is required for the media integration assertion"
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=0x171717:s=640x360:r=24:d=1",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=180:sample_rate=48000:duration=1",
            "-shortest",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            path.as_posix(),
        ],
        check=True,
    )
    return path.read_bytes()


@pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="Set RUN_DATABASE_INTEGRATION=1 with a migrated test PostgreSQL database.",
)
def test_story_to_downloadable_cinematic_master(tmp_path) -> None:
    owner_id = str(uuid4())
    headers = {"X-User-Id": owner_id}
    story = (
        "At dawn, a signal keeper discovers the final beacon is failing. "
        "She crosses the abandoned station with its worn ignition key while "
        "a storm closes over the valley. At the tower she must choose between "
        "escaping safely and relighting the beacon for strangers. She turns "
        "the key, the light returns, and the storm reveals a path home."
    )

    with TestClient(app) as client:
        response = client.post(
            "/v1/cinematic/projects",
            headers=headers,
            json={
                "title": "The Last Signal",
                "story": story,
                "genre": "grounded science-fiction drama",
                "tone": ["tense", "hopeful"],
                "target_duration_seconds": 30,
            },
        )
        assert response.status_code == 201, response.text
        project = response.json()
        project_id = project["id"]
        assert project["stage"] == "brief_review"

        expected_stages = {
            "brief": "script_review",
            "script": "voice_review",
            "voice": "storyboard_review",
            "storyboard": "final_cut_review",
        }
        for gate, expected_stage in expected_stages.items():
            response = client.post(
                f"/v1/cinematic/projects/{project_id}/gates/{gate}",
                headers=headers,
                json={"decision": "approved"},
            )
            assert response.status_code == 200, response.text
            project = response.json()["project"]
            assert project["stage"] == expected_stage

        assert len(project["tasks"]) == 11
        assert all(task["status"] == "completed" for task in project["tasks"])
        kinds = {artifact["kind"] for artifact in project["artifacts"]}
        assert {
            "creative_brief",
            "script",
            "character",
            "location",
            "prop",
            "visual_bible",
            "voice",
            "shot",
            "storyboard",
            "preview_clip",
            "final_clip",
            "edit_timeline",
            "delivery",
        }.issubset(kinds)

        response = client.get("/v1/cinematic/providers", headers=headers)
        assert response.status_code == 200, response.text
        providers = {item["provider_id"]: item for item in response.json()}
        assert set(providers) == {
            "openai_director",
            "gpt_image_2",
            "sora_2_pro",
            "openai_tts",
        }

        response = client.get(
            f"/v1/cinematic/projects/{project_id}/provider-package",
            headers=headers,
        )
        assert response.status_code == 200, response.text
        provider_package = response.json()
        assert provider_package["ready"] is False
        assert provider_package["generation_duration_seconds"] == 30
        assert provider_package["target_duration_seconds"] == 30
        assert provider_package["blockers"]

        response = client.get(
            f"/v1/cinematic/projects/{project_id}/master",
            headers=headers,
        )
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("video/mp4")
        master = tmp_path / "master.mp4"
        master.write_bytes(response.content)
        assert master.stat().st_size > 10_000

        ffprobe = shutil.which("ffprobe")
        assert ffprobe, "ffprobe is required for the media integration assertion"
        probe = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "stream=codec_name,width,height,r_frame_rate",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1",
                master.as_posix(),
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert "codec_name=h264" in probe
        assert "codec_name=aac" in probe
        assert "width=1920" in probe
        assert "height=1080" in probe
        assert "r_frame_rate=24/1" in probe
        assert "duration=30." in probe

        response = client.post(
            f"/v1/cinematic/projects/{project_id}/gates/final_cut",
            headers=headers,
            json={"decision": "approved"},
        )
        assert response.status_code == 200, response.text
        completed = response.json()["project"]
        assert completed["stage"] == "completed"
        assert completed["status"] == "COMPLETED"
        assert completed["pending_gate"] is None
        assert completed["progress"] == 1.0


@pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="Set RUN_DATABASE_INTEGRATION=1 with a migrated test PostgreSQL database.",
)
def test_autopilot_turns_one_story_into_a_completed_master(tmp_path) -> None:
    owner_id = str(uuid4())
    headers = {"X-User-Id": owner_id}
    story = (
        "At dawn, a signal keeper discovers the final beacon is failing. "
        "She crosses the abandoned station with its worn ignition key while "
        "a storm closes over the valley. At the tower she must choose between "
        "escaping safely and relighting the beacon for strangers. She turns "
        "the key, the light returns, and the storm reveals a path home."
    )
    asyncio.run(engine.dispose(close=False))

    with TestClient(app) as client:
        response = client.post(
            "/v1/cinematic/projects",
            headers=headers,
            json={
                "title": "The Last Signal — Autopilot",
                "story": story,
                "autopilot_mode": "autopilot",
                "target_duration_seconds": 30,
            },
        )

        assert response.status_code == 201, response.text
        project = response.json()
        assert project["autopilot_mode"] == "autopilot"
        assert project["stage"] == "completed"
        assert project["status"] == "COMPLETED"
        assert project["pending_gate"] is None
        assert project["progress"] == 1.0
        assert all(task["status"] == "completed" for task in project["tasks"])
        delivery = next(
            item for item in project["artifacts"] if item["kind"] == "delivery"
        )
        assert delivery["state"] == "locked"

        master = client.get(
            f"/v1/cinematic/projects/{project['id']}/master",
            headers=headers,
        )
        assert master.status_code == 200, master.text
        assert master.headers["content-type"].startswith("video/mp4")
        assert len(master.content) > 10_000


@pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="Set RUN_DATABASE_INTEGRATION=1 with a migrated test PostgreSQL database.",
)
def test_world_revision_creates_a_new_asset_version() -> None:
    owner_id = str(uuid4())
    headers = {"X-User-Id": owner_id}
    story = (
        "At dawn, a signal keeper discovers the final beacon is failing. "
        "She crosses the abandoned station with its worn ignition key while "
        "a storm closes over the valley. At the tower she must choose between "
        "escaping safely and relighting the beacon for strangers. She turns "
        "the key, the light returns, and the storm reveals a path home."
    )
    asyncio.run(engine.dispose(close=False))

    with TestClient(app) as client:
        response = client.post(
            "/v1/cinematic/projects",
            headers=headers,
            json={
                "title": "The Last Signal — Revision",
                "story": story,
                "target_duration_seconds": 30,
            },
        )
        assert response.status_code == 201, response.text
        project_id = response.json()["id"]
        for gate in ("brief",):
            response = client.post(
                f"/v1/cinematic/projects/{project_id}/gates/{gate}",
                headers=headers,
                json={"decision": "approved"},
            )
            assert response.status_code == 200, response.text

        response = client.post(
            f"/v1/cinematic/projects/{project_id}/gates/script",
            headers=headers,
            json={"decision": "approved"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["project"]["stage"] == "voice_review"

        location = next(
            item
            for item in response.json()["project"]["artifacts"]
            if item["kind"] == "location"
        )
        original_geography = location["payload"]["geography"]
        response = client.post(
            (
                f"/v1/cinematic/projects/{project_id}/artifacts/"
                f"{location['id']}/revisions"
            ),
            headers=headers,
            json={
                "instruction": "Add a narrow iron footbridge in the midground.",
                "preserve": ["lighting and all existing landmarks"],
            },
        )

        assert response.status_code == 200, response.text
        revised_project = response.json()["project"]
        assert revised_project["stage"] == "voice_review"
        revised = next(
            item
            for item in revised_project["artifacts"]
            if item["kind"] == "location"
        )
        assert revised["revision"] == 2
        assert revised["parent_revision_id"] == location["id"]
        assert revised["payload"]["geography"] != original_geography

        image = client.get(
            revised["payload"]["preview_url"],
            headers=headers,
        )
        assert image.status_code == 200
        assert image.headers["content-type"].startswith("image/png")


@pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="Set RUN_DATABASE_INTEGRATION=1 with a migrated test PostgreSQL database.",
)
def test_service_backed_story_to_provider_master(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_id = str(uuid4())
    headers = {"X-User-Id": owner_id}
    story = (
        "At dawn, a signal keeper discovers the final beacon is failing. "
        "She crosses the abandoned station with its worn ignition key while "
        "a storm closes over the valley. At the tower she must choose between "
        "escaping safely and relighting the beacon for strangers. She turns "
        "the key, the light returns, and the storm reveals a path home."
    )
    fake_video = FakeVideoClient(provider_video(tmp_path / "provider.mp4"))
    service = CinematicProductionService(
        runtime=Settings(
            database_url="postgresql+asyncpg://unused",
            cinematic_media_mode="services",
            object_storage_local_path=tmp_path.as_posix(),
            media_service_base_url="https://media.example",
            media_service_token="media-token",
            cinematic_worker_proxy_token="worker-token",
            character_service_base_url="https://character.example",
            character_service_token="character-token",
            audio_service_base_url="https://audio.example",
            audio_service_token="audio-token",
        ),
        asset_client=FakeAssetClient(),
        audio_client=FakeAudioClient(),
        video_client=fake_video,
    )
    monkeypatch.setattr(
        cinematic_routes,
        "cinematic_production_service",
        service,
    )
    monkeypatch.setattr(local_cinematic_renderer, "root", tmp_path)
    asyncio.run(engine.dispose(close=False))

    with TestClient(app) as client:
        response = client.post(
            "/v1/cinematic/projects",
            headers=headers,
            json={
                "title": "The Last Signal — Provider",
                "story": story,
                "genre": "grounded science-fiction drama",
                "tone": ["tense", "hopeful"],
                "target_duration_seconds": 30,
            },
        )
        assert response.status_code == 201, response.text
        project_id = response.json()["id"]

        for gate, expected_stage in (
            ("brief", "script_review"),
            ("script", "voice_review"),
        ):
            response = client.post(
                f"/v1/cinematic/projects/{project_id}/gates/{gate}",
                headers=headers,
                json={"decision": "approved"},
            )
            assert response.status_code == 200, response.text
            assert response.json()["project"]["stage"] == expected_stage

        response = client.get(
            (
                f"/v1/cinematic/projects/{project_id}/assets/"
                "character_portrait/char_protagonist"
            ),
            headers=headers,
        )
        assert response.status_code == 200
        assert response.content == PNG

        response = client.post(
            f"/v1/cinematic/projects/{project_id}/sync",
            headers=headers,
        )
        assert response.status_code == 200, response.text
        character = next(
            item
            for item in response.json()["artifacts"]
            if item["kind"] == "character"
        )
        assert character["payload"]["reference_status"] == "approved"
        assert character["payload"]["angle_grid_url"]

        for gate, expected_stage in (
            ("world", "voice_review"),
            ("voice", "storyboard_review"),
            ("storyboard", "preview_generation"),
        ):
            response = client.post(
                f"/v1/cinematic/projects/{project_id}/gates/{gate}",
                headers=headers,
                json={"decision": "approved"},
            )
            assert response.status_code == 200, response.text
            assert response.json()["project"]["stage"] == expected_stage

        response = client.post(
            f"/v1/cinematic/projects/{project_id}/sync",
            headers=headers,
        )
        assert response.status_code == 200, response.text
        assert response.json()["stage"] == "preview_generation"
        assert len(fake_video.attached_audio_scenes) == 5

        response = client.post(
            f"/v1/cinematic/projects/{project_id}/sync",
            headers=headers,
        )
        assert response.status_code == 200, response.text
        anchor_review = response.json()
        assert anchor_review["stage"] == "storyboard_review"
        assert anchor_review["next_action"].startswith(
            "Review and approve the generated"
        )
        anchors = next(
            item
            for item in anchor_review["artifacts"]
            if item["kind"] == "storyboard"
            and item["entity_id"] == "provider_anchors"
        )
        first_anchor = anchors["payload"]["scenes"][0]["assets"][0]
        response = client.get(first_anchor["preview_url"], headers=headers)
        assert response.status_code == 200
        assert response.content == PNG

        response = client.post(
            (
                f"/v1/cinematic/projects/{project_id}/provider-scenes/"
                f"{anchors['payload']['scenes'][0]['scene_id']}/assets/"
                f"{first_anchor['asset_id']}/revisions"
            ),
            headers=headers,
            json={
                "instruction": "Make the dawn mist slightly denser.",
                "expected_scene_version": 1,
                "expected_asset_version": 1,
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["project"]["stage"] == "preview_generation"
        assert fake_video.revised_assets == [first_anchor["asset_id"]]

        response = client.post(
            f"/v1/cinematic/projects/{project_id}/sync",
            headers=headers,
        )
        assert response.status_code == 200, response.text
        anchor_review = response.json()
        revised_anchors = next(
            item
            for item in anchor_review["artifacts"]
            if item["kind"] == "storyboard"
            and item["entity_id"] == "provider_anchors"
        )
        revised_first = revised_anchors["payload"]["scenes"][0]["assets"][0]
        assert revised_first["version"] == 2

        response = client.post(
            f"/v1/cinematic/projects/{project_id}/gates/storyboard",
            headers=headers,
            json={"decision": "approved"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["project"]["stage"] == "final_generation"
        assert len(fake_video.approved_scenes) == 5

        fake_video.force_attention = True
        response = client.post(
            f"/v1/cinematic/projects/{project_id}/sync",
            headers=headers,
        )
        assert response.status_code == 200, response.text
        needs_attention = response.json()
        assert needs_attention["stage"] == "needs_attention"

        response = client.post(
            f"/v1/cinematic/projects/{project_id}/retry",
            headers=headers,
            json={"instruction": "Preserve the approved face and rerun the scene."},
        )
        assert response.status_code == 200, response.text
        assert response.json()["project"]["stage"] == "final_generation"
        assert fake_video.retried_scenes == ["shot_001"]

        response = client.post(
            f"/v1/cinematic/projects/{project_id}/sync",
            headers=headers,
        )
        assert response.status_code == 200, response.text
        final_review = response.json()
        assert final_review["stage"] == "final_cut_review"
        kinds = {item["kind"] for item in final_review["artifacts"]}
        assert {
            "audio",
            "captions",
            "final_clip",
            "edit_timeline",
            "delivery",
        }.issubset(kinds)
        delivery = next(
            item
            for item in final_review["artifacts"]
            if item["kind"] == "delivery"
        )
        assert delivery["payload"]["provenance"]["mode"] == (
            "provider_cinematic_render"
        )
        assert delivery["payload"]["provenance"]["video_provider"] == "veo_3_1"

        response = client.get(
            f"/v1/cinematic/projects/{project_id}/master",
            headers=headers,
        )
        assert response.status_code == 200, response.text
        master = tmp_path / "downloaded-provider-master.mp4"
        master.write_bytes(response.content)
        media = subprocess.run(
            [
                shutil.which("ffprobe") or "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "stream=codec_name,width,height,r_frame_rate",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1",
                master.as_posix(),
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert "codec_name=h264" in media
        assert "codec_name=aac" in media
        assert "width=1920" in media
        assert "height=1080" in media
        assert "r_frame_rate=24/1" in media
        assert "duration=30." in media

        response = client.post(
            f"/v1/cinematic/projects/{project_id}/gates/final_cut",
            headers=headers,
            json={"decision": "approved"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["project"]["stage"] == "completed"
