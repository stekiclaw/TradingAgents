"""Regression coverage for the ChatGPT/Codex OAuth provider."""

from __future__ import annotations

import json

import pytest
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from typer.testing import CliRunner

from cli.main import app
from tradingagents.llm_clients.model_catalog import get_model_options
from tradingagents.llm_clients.openai_codex_client import (
    ChatOpenAICodex,
    CodexHTTPError,
    CodexIncompleteResponseError,
    OpenAICodexClient,
    _CodexTurn,
    _convert_messages,
)


@pytest.mark.unit
def test_codex_model_selection_is_custom_only():
    assert get_model_options("openai_codex", "quick") == [("Custom model ID", "custom")]
    assert get_model_options("openai_codex", "deep") == [("Custom model ID", "custom")]


@pytest.mark.unit
def test_tool_round_trip_preserves_responses_item_id():
    messages = [
        HumanMessage(content="Inspect the file"),
        AIMessage(
            content="",
            tool_calls=[
                {
                    "id": "call_1|fc_1",
                    "name": "read_file",
                    "args": {"path": "README.md"},
                    "type": "tool_call",
                }
            ],
        ),
        ToolMessage(content="contents", tool_call_id="call_1|fc_1"),
    ]

    _, items = _convert_messages(messages)

    assert items[1] == {
        "type": "function_call",
        "id": "fc_1",
        "call_id": "call_1",
        "name": "read_file",
        "arguments": '{"path": "README.md"}',
    }
    assert items[2] == {
        "type": "function_call_output",
        "call_id": "call_1",
        "output": "contents",
    }


@pytest.mark.unit
def test_client_forwards_configured_retry_budget():
    llm = OpenAICodexClient("gpt-test", max_retries=5).get_llm()
    assert isinstance(llm, ChatOpenAICodex)
    assert llm.max_retries == 5


@pytest.mark.unit
def test_transient_http_failures_honor_retry_budget(monkeypatch):
    calls = []

    def fake_call_once(self, body):
        calls.append(body)
        if len(calls) < 3:
            raise CodexHTTPError(429, "rate limited")
        return _CodexTurn(content="ok", tool_calls=[], finish_reason="stop")

    monkeypatch.setattr(ChatOpenAICodex, "_call_once", fake_call_once)
    monkeypatch.setattr("tradingagents.llm_clients.openai_codex_client.time.sleep", lambda _: None)
    llm = ChatOpenAICodex(model="gpt-test", max_retries=2)

    assert llm._call([HumanMessage(content="hi")]).content == "ok"
    assert len(calls) == 3


@pytest.mark.unit
def test_deterministic_http_failure_is_not_retried(monkeypatch):
    calls = []

    def fake_call_once(self, body):
        calls.append(body)
        raise CodexHTTPError(400, "bad body")

    monkeypatch.setattr(ChatOpenAICodex, "_call_once", fake_call_once)
    llm = ChatOpenAICodex(model="gpt-test", max_retries=5)

    with pytest.raises(CodexHTTPError) as exc_info:
        llm._call([HumanMessage(content="hi")])
    assert exc_info.value.status_code == 400
    assert len(calls) == 1


@pytest.mark.unit
def test_documented_analyze_subcommand_still_exists():
    result = CliRunner().invoke(app, ["analyze", "--help"])
    assert result.exit_code == 0
    assert "--checkpoint" in result.stdout


@pytest.mark.unit
def test_default_action_and_analyze_command_share_executor(monkeypatch):
    calls = []
    monkeypatch.setattr("cli.main._execute_analysis", lambda checkpoint, clear: calls.append((checkpoint, clear)))

    root_result = CliRunner().invoke(app, ["--checkpoint"])
    command_result = CliRunner().invoke(app, ["analyze", "--no-checkpoint"])

    assert root_result.exit_code == 0
    assert command_result.exit_code == 0
    assert calls == [(True, False), (False, False)]


def _sse(*events: dict) -> list[str]:
    lines: list[str] = []
    for event in events:
        lines.append(f"data: {json.dumps(event)}")
        lines.append("")
    return lines


def _stub_stream(monkeypatch, lines: list[str]) -> None:
    """Drive _call_once off a canned SSE body without touching the network."""

    class _Response:
        status_code = 200

        def iter_lines(self):
            return iter(lines)

        def read(self):  # pragma: no cover - only used on error paths
            return b""

    class _Stream:
        def __enter__(self):
            return _Response()

        def __exit__(self, *exc):
            return False

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def stream(self, *args, **kwargs):
            return _Stream()

    monkeypatch.setattr("tradingagents.llm_clients.openai_codex_client.httpx.Client", _Client)
    monkeypatch.setattr(ChatOpenAICodex, "_headers", lambda self: {})


@pytest.mark.unit
def test_truncated_stream_is_rejected_rather_than_returned_as_an_answer(monkeypatch):
    # HTTP 200 with readable text but no response.completed: a dropped connection
    # must not surface as a finished analysis.
    _stub_stream(monkeypatch, _sse({"type": "response.output_text.delta", "delta": "Buy AAPL bec"}))
    monkeypatch.setattr("tradingagents.llm_clients.openai_codex_client.time.sleep", lambda _: None)
    llm = ChatOpenAICodex(model="gpt-test", max_retries=0)

    with pytest.raises(CodexIncompleteResponseError):
        llm._call([HumanMessage(content="hi")])


@pytest.mark.unit
def test_truncated_stream_is_retried_within_the_retry_budget(monkeypatch):
    attempts = []

    def fake_call_once(self, body):
        attempts.append(body)
        if len(attempts) == 1:
            raise CodexIncompleteResponseError("truncated")
        return _CodexTurn(content="full answer", tool_calls=[], finish_reason="stop")

    monkeypatch.setattr(ChatOpenAICodex, "_call_once", fake_call_once)
    monkeypatch.setattr("tradingagents.llm_clients.openai_codex_client.time.sleep", lambda _: None)

    turn = ChatOpenAICodex(model="gpt-test", max_retries=1)._call([HumanMessage(content="hi")])

    assert turn.content == "full answer"
    assert len(attempts) == 2


@pytest.mark.unit
def test_token_usage_reaches_langchain_usage_metadata(monkeypatch):
    _stub_stream(
        monkeypatch,
        _sse(
            {"type": "response.output_text.delta", "delta": "done"},
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "usage": {
                        "input_tokens": 1200,
                        "output_tokens": 340,
                        "total_tokens": 1540,
                        "input_tokens_details": {"cached_tokens": 1024},
                        "output_tokens_details": {"reasoning_tokens": 256},
                    },
                },
            },
        ),
    )
    result = ChatOpenAICodex(model="gpt-test")._generate([HumanMessage(content="hi")])
    message = result.generations[0].message

    assert message.usage_metadata["input_tokens"] == 1200
    assert message.usage_metadata["output_tokens"] == 340
    assert message.usage_metadata["total_tokens"] == 1540
    assert message.usage_metadata["input_token_details"] == {"cache_read": 1024}
    assert message.usage_metadata["output_token_details"] == {"reasoning": 256}
    assert result.llm_output["token_usage"]["total_tokens"] == 1540


@pytest.mark.unit
def test_missing_usage_block_does_not_break_the_turn(monkeypatch):
    _stub_stream(
        monkeypatch,
        _sse(
            {"type": "response.output_text.delta", "delta": "done"},
            {"type": "response.completed", "response": {"status": "completed"}},
        ),
    )
    message = ChatOpenAICodex(model="gpt-test")._generate([HumanMessage(content="hi")]).generations[0].message

    assert message.content == "done"
    assert message.usage_metadata is None


@pytest.mark.unit
def test_encrypted_reasoning_is_captured_and_replayed_before_its_tool_call(monkeypatch):
    reasoning_item = {
        "type": "reasoning",
        "id": "rs_1",
        "summary": [],
        "encrypted_content": "gAAAAA-opaque",
    }
    _stub_stream(
        monkeypatch,
        _sse(
            {
                "type": "response.output_item.added",
                "item": {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "get_news"},
            },
            {"type": "response.output_item.done", "item": reasoning_item},
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_1",
                    "name": "get_news",
                    "arguments": '{"ticker": "AAPL"}',
                },
            },
            {"type": "response.completed", "response": {"status": "completed"}},
        ),
    )
    ai_message = ChatOpenAICodex(model="gpt-test")._generate([HumanMessage(content="hi")]).generations[0].message

    assert ai_message.additional_kwargs["codex_reasoning_items"] == [reasoning_item]

    _, items = _convert_messages(
        [
            HumanMessage(content="hi"),
            ai_message,
            ToolMessage(content="headlines", tool_call_id=ai_message.tool_calls[0]["id"]),
        ]
    )

    assert items[1] == reasoning_item
    assert items[2]["type"] == "function_call"
    assert items[3]["type"] == "function_call_output"


@pytest.mark.unit
def test_client_forwards_callbacks_so_token_stats_are_tracked():
    # TradingAgentsGraph passes the CLI's StatsCallbackHandler through the client
    # kwargs; dropping it left every Codex run reporting zero tokens.
    handler = BaseCallbackHandler()
    llm = OpenAICodexClient("gpt-test", callbacks=[handler]).get_llm()

    assert llm.callbacks == [handler]
