from app.integrations.llm.structured_output import _sampling_parameters


def test_reasoning_models_use_default_sampling() -> None:
    assert _sampling_parameters("gpt-5.5") == {}
    assert _sampling_parameters("gpt-5.5-pro") == {}
    assert _sampling_parameters("o4-mini") == {}


def test_non_reasoning_models_keep_director_temperature() -> None:
    assert _sampling_parameters("gpt-4o") == {"temperature": 0.4}
