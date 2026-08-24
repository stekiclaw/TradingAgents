"""openai_reasoning_effort must reach openai_codex, not just openai.

ChatOpenAICodex/OpenAICodexClient (tradingagents/llm_clients/openai_codex_client.py)
already accepts and forwards a reasoning_effort kwarg to the real Codex
Responses API, but TradingAgentsGraph._get_provider_kwargs only read the
openai_reasoning_effort config key for provider == "openai", so it was
silently dropped for openai_codex runs even though the client supported it.
"""

from __future__ import annotations

import pytest

from tradingagents.graph.trading_graph import TradingAgentsGraph


def _kwargs_for(provider, reasoning_effort):
    # Call the method without constructing the full graph, same pattern as
    # TestProviderKwargsTemperature in tests/test_temperature_config.py.
    graph = TradingAgentsGraph.__new__(TradingAgentsGraph)
    graph.config = {"llm_provider": provider, "openai_reasoning_effort": reasoning_effort}
    return TradingAgentsGraph._get_provider_kwargs(graph)


@pytest.mark.unit
class TestProviderKwargsReasoningEffort:
    def test_forwarded_for_openai(self):
        assert _kwargs_for("openai", "high")["reasoning_effort"] == "high"

    def test_forwarded_for_openai_codex(self):
        assert _kwargs_for("openai_codex", "xhigh")["reasoning_effort"] == "xhigh"

    def test_omitted_when_unset_openai_codex(self):
        assert "reasoning_effort" not in _kwargs_for("openai_codex", None)

    def test_omitted_for_unrelated_provider(self):
        assert "reasoning_effort" not in _kwargs_for("ollama", "high")
