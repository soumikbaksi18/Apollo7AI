import json
import time
from typing import TypeVar

from pydantic import BaseModel

from app.config import settings
from app.integrations.llm.client import get_openai_client

T = TypeVar("T", bound=BaseModel)


class LLMUsage(BaseModel):
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    latency_ms: int = 0


class LLMResult(BaseModel):
    data: dict
    usage: LLMUsage


def _sampling_parameters(model: str) -> dict[str, float]:
    """Reasoning models only accept their default sampling temperature."""
    if model.startswith(("gpt-5", "o")):
        return {}
    return {"temperature": 0.4}


async def complete_structured(
    *,
    system_prompt: str,
    user_prompt: str,
    output_model: type[T],
    model: str | None = None,
) -> tuple[T, LLMUsage]:
    client = get_openai_client()
    model_name = model or settings.openai_screenplay_model
    start = time.monotonic()

    response = await client.beta.chat.completions.parse(
        model=model_name,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        response_format=output_model,
        **_sampling_parameters(model_name),
    )

    latency_ms = int((time.monotonic() - start) * 1000)
    choice = response.choices[0]
    parsed = choice.message.parsed
    if parsed is None:
        raise ValueError("OpenAI returned no parsed structured output.")

    usage = LLMUsage(
        model=model_name,
        input_tokens=response.usage.prompt_tokens if response.usage else None,
        output_tokens=response.usage.completion_tokens if response.usage else None,
        latency_ms=latency_ms,
    )
    return parsed, usage


async def complete_json(
    *,
    system_prompt: str,
    user_prompt: str,
    model: str | None = None,
) -> LLMResult:
    """Fallback JSON-mode completion when parse helper is unavailable."""
    client = get_openai_client()
    model_name = model or settings.openai_screenplay_model
    start = time.monotonic()

    response = await client.chat.completions.create(
        model=model_name,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        response_format={"type": "json_object"},
        **_sampling_parameters(model_name),
    )

    content = response.choices[0].message.content or "{}"
    latency_ms = int((time.monotonic() - start) * 1000)
    return LLMResult(
        data=json.loads(content),
        usage=LLMUsage(
            model=model_name,
            input_tokens=response.usage.prompt_tokens if response.usage else None,
            output_tokens=response.usage.completion_tokens if response.usage else None,
            latency_ms=latency_ms,
        ),
    )
