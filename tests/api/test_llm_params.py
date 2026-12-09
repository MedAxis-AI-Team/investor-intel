from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.config import Settings
from app.services.anthropic_client import AnthropicLlmClient


class _Messages:
    def __init__(self) -> None:
        self.kwargs: dict = {}

    async def create(self, **kwargs):
        self.kwargs = kwargs
        return SimpleNamespace(content=[SimpleNamespace(type="text", text="{}")], stop_reason="end_turn")


def _client(monkeypatch: pytest.MonkeyPatch, temperature: str | None) -> tuple[AnthropicLlmClient, _Messages]:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    if temperature is None:
        monkeypatch.delenv("LLM_TEMPERATURE", raising=False)
    else:
        monkeypatch.setenv("LLM_TEMPERATURE", temperature)
    llm = AnthropicLlmClient(settings=Settings(_env_file=None))
    messages = _Messages()
    llm._client = SimpleNamespace(messages=messages)
    return llm, messages


@pytest.mark.asyncio
async def test_temperature_omitted_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    llm, messages = _client(monkeypatch, None)
    await llm._json_call(system="s", user="u")
    assert "temperature" not in messages.kwargs


@pytest.mark.asyncio
async def test_temperature_sent_when_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    llm, messages = _client(monkeypatch, "0.0")
    await llm._json_call(system="s", user="u")
    assert messages.kwargs["temperature"] == 0.0
