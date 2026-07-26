from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from app.agents.cinematic_director import CinematicDirector
from app.domain.production import (
    ApprovalGate,
    CinematicProjectCreate,
    CinematicScript,
    CreativeBrief,
    ProductionStage,
)
from app.services.cinematic_service import CinematicProductionService
from pydantic import ValidationError

STORY = (
    "At dawn, a signal keeper discovers the final beacon is failing. "
    "She crosses an abandoned station carrying its worn ignition key. "
    "At the tower she must choose between escaping safely and relighting "
    "the beacon for strangers. She turns the key and reveals a path home."
)


def test_cinematic_create_contract_locks_initial_format() -> None:
    request = CinematicProjectCreate(title="The Last Signal", story=STORY)

    assert request.aspect_ratio == "16:9"
    assert request.output_resolution == "1080p"
    assert request.target_duration_seconds == 45
    assert request.autopilot_mode == "supervised"


@pytest.mark.parametrize("duration", [29, 61])
def test_cinematic_create_rejects_out_of_scope_duration(duration: int) -> None:
    with pytest.raises(ValidationError):
        CinematicProjectCreate(
            title="The Last Signal",
            story=STORY,
            target_duration_seconds=duration,
        )


def test_draft_script_produces_timed_five_shot_structure() -> None:
    request = CinematicProjectCreate(
        title="The Last Signal",
        story=STORY,
        target_duration_seconds=30,
    )
    brief = CinematicProductionService._draft_brief(request)
    script = CinematicProductionService._draft_script(
        brief.model_dump(mode="json"),
        STORY,
    )

    assert isinstance(brief, CreativeBrief)
    assert isinstance(script, CinematicScript)
    assert len(script.beats) == 5
    assert sum(beat.duration_seconds for beat in script.beats) == 30
    assert all(beat.duration_seconds <= 12 for beat in script.beats)
    assert script.continuity_facts


def test_cinematic_script_dialogue_has_strict_openai_schema() -> None:
    schema = CinematicScript.model_json_schema()
    dialogue_schema = schema["$defs"]["ScriptBeat"]["properties"]["dialogue"]
    turn_schema = schema["$defs"][dialogue_schema["items"]["$ref"].split("/")[-1]]

    assert set(turn_schema["required"]) == {"speaker", "text"}
    assert set(turn_schema["properties"]) == {"speaker", "text"}
    assert "additionalProperties" not in turn_schema


@pytest.mark.asyncio
async def test_script_approval_skips_world_review(monkeypatch) -> None:
    service = CinematicProductionService()
    project = SimpleNamespace(
        id=uuid4(),
        owner_id="owner",
        production_stage=ProductionStage.SCRIPT_REVIEW,
        current_workflow_run_id=uuid4(),
    )
    create_world = AsyncMock()
    approve_world = AsyncMock()
    create_voices = AsyncMock()
    record_event = Mock()
    monkeypatch.setattr(
        service,
        "_artifact_payload",
        AsyncMock(return_value={"title": "Approved script"}),
    )
    monkeypatch.setattr(service, "_create_world", create_world)
    monkeypatch.setattr(service, "_approve_generated_world", approve_world)
    monkeypatch.setattr(service, "_create_voices", create_voices)
    monkeypatch.setattr(service, "_record_event", record_event)

    await service._advance_after_gate(
        AsyncMock(),
        project,
        ApprovalGate.SCRIPT,
    )

    create_world.assert_awaited_once()
    approve_world.assert_awaited_once()
    create_voices.assert_awaited_once()
    assert project.production_stage == ProductionStage.VOICE_REVIEW
    assert record_event.call_args.kwargs["from_stage"] == ProductionStage.SCRIPT_REVIEW
    assert record_event.call_args.kwargs["to_stage"] == ProductionStage.VOICE_REVIEW


def test_world_id_normalization_preserves_valid_stable_ids() -> None:
    world = CinematicProductionService._draft_world()

    CinematicDirector._normalize_world_ids(world)

    assert world.character.entity_id == "char_protagonist"
    assert world.location.entity_id == "loc_primary"
    assert world.prop.entity_id == "prop_story_token"


def test_compiled_shot_prompt_has_reference_roles_and_rules() -> None:
    request = CinematicProjectCreate(title="The Last Signal", story=STORY)
    brief = CinematicProductionService._draft_brief(request)
    script = CinematicProductionService._draft_script(
        brief.model_dump(mode="json"),
        STORY,
    )

    prompt = CinematicProductionService._compile_shot_prompt(
        script.beats[0],
        "wide",
        "eye level",
        35,
        "locked frame",
    )

    assert "@protagonist" in prompt
    assert "@location" in prompt
    assert "Technical look:" in prompt
    assert "SHOT 01" in prompt
    assert "RULES:" in prompt
    assert "No text" in prompt
