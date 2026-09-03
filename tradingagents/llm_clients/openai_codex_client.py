"""OpenAI Codex OAuth chat model.

Authenticates with a ChatGPT account session (via ``oauth-cli-kit``) instead
of an ``OPENAI_API_KEY``, and talks to the private ChatGPT/Codex backend
Responses endpoint that the Codex CLI/extension use internally. Wire
protocol (SSE event schema, headers, endpoint) mirrors vibe-trading's
``openai_codex`` provider, which already runs against this backend in
production; this version implements langchain_core's ``BaseChatModel`` (not
a hand-rolled dict-in/dict-out shim) so it drops into tradingagents'
LangGraph nodes exactly like ``ChatOpenAI`` does — ``bind_tools``,
``with_structured_output``, tool-call round-tripping.

ChatGPT OAuth tokens are not OpenAI API keys and this endpoint is not
OpenAI's public documented API, so this stays a separate provider rather
than a base_url override on the ``openai`` provider.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import Field

from .base_client import BaseLLMClient

DEFAULT_CODEX_URL = "https://chatgpt.com/backend-api/codex/responses"
DEFAULT_ORIGINATOR = "tradingagents"


class CodexAuthError(RuntimeError):
    """Raised when oauth-cli-kit has no valid Codex OAuth session."""


class CodexIncompleteResponseError(RuntimeError):
    """The SSE stream ended without ``response.completed``.

    A truncated stream still yields readable text, so accepting it would hand a
    half-written financial analysis to the graph as a finished one. Treated as
    retryable because the usual cause is a dropped connection.
    """


class CodexHTTPError(RuntimeError):
    """HTTP failure carrying a status code for retry classification."""

    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = int(status_code)
        super().__init__(f"OpenAI Codex HTTP {self.status_code}: {detail[:500]}")

    @property
    def retryable(self) -> bool:
        return self.status_code in {408, 409, 429} or self.status_code >= 500


def _get_codex_token() -> Any:
    try:
        from oauth_cli_kit import get_token
    except ImportError as exc:
        raise CodexAuthError(
            "OpenAI Codex OAuth requires oauth-cli-kit. Install dependencies, then run: "
            "python -m tradingagents.llm_clients.openai_codex_client login"
        ) from exc
    try:
        token = get_token()
    except Exception as exc:
        raise CodexAuthError(
            "OpenAI Codex is not logged in (or the shared OAuth token is unreadable). "
            "Run: python -m tradingagents.llm_clients.openai_codex_client login"
        ) from exc
    if not (token and getattr(token, "access", None) and getattr(token, "account_id", None)):
        raise CodexAuthError(
            "OpenAI Codex is not logged in. Run: "
            "python -m tradingagents.llm_clients.openai_codex_client login"
        )
    return token


def login_openai_codex(print_fn=None, prompt_fn=None) -> Any:
    """Run interactive ChatGPT/Codex OAuth login and persist the token."""
    from oauth_cli_kit import get_token, login_oauth_interactive

    try:
        token = get_token()
        if token and getattr(token, "access", None):
            return token
    except Exception:
        pass
    return login_oauth_interactive(print_fn=print_fn or print, prompt_fn=prompt_fn or input)


def _validate_codex_url(url: str) -> str:
    value = (url or DEFAULT_CODEX_URL).strip().rstrip("/")
    parsed = urlparse(value)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "chatgpt.com"
        or parsed.path != "/backend-api/codex/responses"
    ):
        raise ValueError(
            "OpenAI Codex OAuth only supports https://chatgpt.com/backend-api/codex/responses"
        )
    return value


def _strip_model_prefix(model: str) -> str:
    for prefix in ("openai-codex/", "openai_codex/"):
        if model.startswith(prefix):
            return model[len(prefix) :]
    return model


def _prompt_cache_key(input_items: list[dict[str, Any]]) -> str:
    raw = json.dumps(input_items, ensure_ascii=True, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _lc_content_to_input_parts(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "input_text", "text": content}]
    if isinstance(content, list):
        parts: list[dict[str, Any]] = []
        for item in content:
            if isinstance(item, str):
                parts.append({"type": "input_text", "text": item})
                continue
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            if item_type == "text":
                parts.append({"type": "input_text", "text": item.get("text", "")})
            elif item_type == "image_url":
                url = item.get("image_url")
                url = url.get("url") if isinstance(url, dict) else url
                if url:
                    parts.append({"type": "input_image", "image_url": url, "detail": "auto"})
        if parts:
            return parts
    return [{"type": "input_text", "text": ""}]


def _split_tool_call_id(tool_call_id: Any) -> tuple[str, str | None]:
    """Recover the Responses call/item IDs stored in a LangChain tool ID."""
    if isinstance(tool_call_id, str) and tool_call_id:
        if "|" in tool_call_id:
            call_id, item_id = tool_call_id.split("|", 1)
            return call_id, item_id or None
        return tool_call_id, None
    return "call_0", None


def _convert_messages(messages: list[BaseMessage]) -> tuple[str, list[dict[str, Any]]]:
    """LangChain messages -> (system instructions, Responses-API input items)."""
    system_prompt = ""
    input_items: list[dict[str, Any]] = []
    for idx, msg in enumerate(messages):
        if isinstance(msg, SystemMessage):
            if isinstance(msg.content, str):
                system_prompt = msg.content
        elif isinstance(msg, ToolMessage):
            output = (
                msg.content if isinstance(msg.content, str) else json.dumps(msg.content, ensure_ascii=False)
            )
            call_id, _ = _split_tool_call_id(msg.tool_call_id)
            input_items.append(
                {"type": "function_call_output", "call_id": call_id, "output": output}
            )
        elif isinstance(msg, AIMessage):
            # Reasoning items come back encrypted and opaque; the endpoint needs
            # them replayed verbatim, before the function_call they belong to, or
            # the next tool round loses the model's chain of thought.
            for item in msg.additional_kwargs.get("codex_reasoning_items") or []:
                if isinstance(item, dict):
                    input_items.append(item)
            if isinstance(msg.content, str) and msg.content:
                input_items.append(
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": msg.content}],
                        "status": "completed",
                        "id": f"msg_{idx}",
                    }
                )
            for tool_call in msg.tool_calls or []:
                call_id, item_id = _split_tool_call_id(tool_call.get("id"))
                input_items.append(
                    {
                        "type": "function_call",
                        # The private Responses endpoint requires the original
                        # output-item id on the next tool round. Store it beside
                        # the call id in LangChain's single tool-call id field.
                        "id": item_id or f"fc_{idx}",
                        "call_id": call_id,
                        "name": tool_call["name"],
                        "arguments": json.dumps(tool_call.get("args") or {}, ensure_ascii=False),
                    }
                )
        else:
            # HumanMessage and any unrecognized type fall back to plain user
            # text rather than silently dropping turns.
            input_items.append({"role": "user", "content": _lc_content_to_input_parts(msg.content)})
    return system_prompt, input_items


def _convert_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for tool in tools or []:
        fn = tool.get("function", tool) if isinstance(tool, dict) else tool
        name = fn.get("name")
        if not name:
            continue
        converted.append(
            {
                "type": "function",
                "name": name,
                "description": fn.get("description") or "",
                "parameters": fn.get("parameters") or {},
            }
        )
    return converted


def _decode_tool_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {"raw": raw}
    return parsed if isinstance(parsed, dict) else {"raw": raw}


def _int_or_zero(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _usage_metadata(usage: Any) -> dict[str, Any] | None:
    """Responses ``usage`` -> LangChain ``usage_metadata``.

    Without this the CLI's token counters (and any cost accounting downstream)
    read zero for every Codex call.
    """
    if not isinstance(usage, dict):
        return None
    input_tokens = _int_or_zero(usage.get("input_tokens"))
    output_tokens = _int_or_zero(usage.get("output_tokens"))
    total_tokens = _int_or_zero(usage.get("total_tokens")) or input_tokens + output_tokens
    metadata: dict[str, Any] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
    }

    cached = _int_or_zero((usage.get("input_tokens_details") or {}).get("cached_tokens")
                          if isinstance(usage.get("input_tokens_details"), dict) else 0)
    if cached:
        metadata["input_token_details"] = {"cache_read": cached}
    reasoning = _int_or_zero((usage.get("output_tokens_details") or {}).get("reasoning_tokens")
                             if isinstance(usage.get("output_tokens_details"), dict) else 0)
    if reasoning:
        metadata["output_token_details"] = {"reasoning": reasoning}
    return metadata


def _map_finish_reason(status: str | None) -> str:
    return {
        "completed": "stop",
        "incomplete": "length",
        "failed": "error",
        "cancelled": "error",
        "content_filter": "content_filter",
    }.get(status or "completed", "stop")


def _events_from_sse_lines(lines: Iterator[str]) -> Iterator[dict[str, Any]]:
    buffer: list[str] = []

    def flush() -> dict[str, Any] | None:
        data_lines = [line[5:].strip() for line in buffer if line.startswith("data:")]
        buffer.clear()
        if not data_lines:
            return None
        data = "\n".join(data_lines).strip()
        if not data or data == "[DONE]":
            return None
        try:
            event = json.loads(data)
        except json.JSONDecodeError:
            return None
        return event if isinstance(event, dict) else None

    for line in lines:
        if line == "":
            if buffer:
                event = flush()
                if event is not None:
                    yield event
            continue
        buffer.append(line)
    if buffer:
        event = flush()
        if event is not None:
            yield event


@dataclass
class _CodexTurn:
    """One completed Responses turn, in the shape ``_generate`` needs."""

    content: str
    tool_calls: list[dict[str, Any]]
    finish_reason: str
    usage_metadata: dict[str, Any] | None = None
    reasoning_items: list[dict[str, Any]] = field(default_factory=list)


class ChatOpenAICodex(BaseChatModel):
    """Chat model over the ChatGPT/Codex OAuth Responses endpoint."""

    model: str
    temperature: float = 0.0
    timeout: float = 120.0
    max_retries: int = 2
    reasoning_effort: str | None = None
    codex_url: str = Field(default=DEFAULT_CODEX_URL)

    def __init__(self, **kwargs: Any) -> None:
        kwargs["codex_url"] = _validate_codex_url(kwargs.get("codex_url") or DEFAULT_CODEX_URL)
        super().__init__(**kwargs)

    @property
    def _llm_type(self) -> str:
        return "openai-codex-oauth"

    def bind_tools(self, tools, *, tool_choice: str | None = None, **kwargs):
        converted = [convert_to_openai_tool(t) for t in tools]
        wire_tool_choice = "auto"
        if tool_choice in ("any", "required"):
            wire_tool_choice = "required"
        elif tool_choice == "none":
            wire_tool_choice = "none"
        return self.bind(tools=converted, tool_choice=wire_tool_choice, **kwargs)

    def _headers(self) -> dict[str, str]:
        token = _get_codex_token()
        return {
            "Authorization": f"Bearer {token.access}",
            "chatgpt-account-id": str(token.account_id),
            "OpenAI-Beta": "responses=experimental",
            "originator": DEFAULT_ORIGINATOR,
            "User-Agent": "tradingagents (python)",
            "accept": "text/event-stream",
            "content-type": "application/json",
        }

    def _body(
        self,
        messages: list[BaseMessage],
        tools: list[dict[str, Any]] | None,
        tool_choice: str | None,
    ) -> dict[str, Any]:
        system_prompt, input_items = _convert_messages(messages)
        body: dict[str, Any] = {
            "model": _strip_model_prefix(self.model),
            "store": False,
            "stream": True,
            "instructions": system_prompt,
            "input": input_items,
            "text": {"verbosity": "medium"},
            "include": ["reasoning.encrypted_content"],
            "prompt_cache_key": _prompt_cache_key(input_items),
            "tool_choice": tool_choice or "auto",
            "parallel_tool_calls": True,
        }
        converted_tools = _convert_tools(tools)
        if converted_tools:
            body["tools"] = converted_tools
        if self.reasoning_effort and self.reasoning_effort.lower() != "none":
            body["reasoning"] = {"effort": self.reasoning_effort.lower()}
        return body

    def _call_once(self, body: dict[str, Any]) -> _CodexTurn:
        content = ""
        tool_calls: list[dict[str, Any]] = []
        tool_buffers: dict[str, dict[str, Any]] = {}
        reasoning_items: list[dict[str, Any]] = []
        finish_reason = "stop"
        usage: dict[str, Any] | None = None
        completed = False

        with (
            httpx.Client(timeout=self.timeout, follow_redirects=True, trust_env=True) as client,
            client.stream("POST", self.codex_url, headers=self._headers(), json=body) as response,
        ):
                if response.status_code != 200:
                    raw = response.read().decode("utf-8", "ignore")
                    raise CodexHTTPError(response.status_code, raw)
                for event in _events_from_sse_lines(response.iter_lines()):
                    event_type = event.get("type")
                    if event_type == "response.output_item.added":
                        item = event.get("item") or {}
                        if item.get("type") == "function_call" and item.get("call_id"):
                            tool_buffers[item["call_id"]] = {
                                "id": item.get("id") or "fc_0",
                                "name": item.get("name") or "",
                                "arguments": item.get("arguments") or "",
                            }
                    elif event_type == "response.output_text.delta":
                        content += event.get("delta") or ""
                    elif event_type == "response.function_call_arguments.delta":
                        call_id = event.get("call_id")
                        if call_id in tool_buffers:
                            tool_buffers[call_id]["arguments"] += event.get("delta") or ""
                    elif event_type == "response.function_call_arguments.done":
                        call_id = event.get("call_id")
                        if call_id in tool_buffers:
                            tool_buffers[call_id]["arguments"] = event.get("arguments") or ""
                    elif event_type == "response.output_item.done":
                        item = event.get("item") or {}
                        if item.get("type") == "reasoning" and item.get("encrypted_content"):
                            # Kept opaque on purpose: only the endpoint can read it.
                            reasoning_items.append(item)
                        elif item.get("type") == "function_call" and item.get("call_id"):
                            call_id = item["call_id"]
                            buf = tool_buffers.get(call_id) or {}
                            item_id = buf.get("id") or item.get("id") or "fc_0"
                            args_raw = buf.get("arguments") or item.get("arguments") or "{}"
                            tool_calls.append(
                                {
                                    # LangChain exposes one id, while Responses
                                    # requires both values on the next tool turn.
                                    "id": f"{call_id}|{item_id}",
                                    "name": buf.get("name") or item.get("name") or "",
                                    "args": _decode_tool_args(args_raw),
                                    "type": "tool_call",
                                }
                            )
                    elif event_type == "response.completed":
                        response_payload = event.get("response") or {}
                        finish_reason = _map_finish_reason(response_payload.get("status"))
                        usage = _usage_metadata(response_payload.get("usage"))
                        completed = True
                    elif event_type in {"error", "response.failed"}:
                        detail = event.get("error") or event.get("message") or event
                        raise RuntimeError(f"OpenAI Codex response failed: {str(detail)[:500]}")

        if not completed:
            # HTTP 200 plus a silently truncated body: the text so far looks like
            # a finished answer, so reject it rather than let a partial analysis
            # reach the graph.
            raise CodexIncompleteResponseError(
                "OpenAI Codex stream ended without response.completed "
                f"({len(content)} chars, {len(tool_calls)} tool calls received)"
            )

        return _CodexTurn(
            content=content,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            usage_metadata=usage,
            reasoning_items=reasoning_items,
        )

    def _call(self, messages: list[BaseMessage], **kwargs: Any) -> _CodexTurn:
        body = self._body(messages, kwargs.get("tools"), kwargs.get("tool_choice"))
        retries = max(0, int(self.max_retries))
        for attempt in range(retries + 1):
            try:
                return self._call_once(body)
            except CodexHTTPError as exc:
                if not exc.retryable or attempt >= retries:
                    raise
            except (CodexIncompleteResponseError, httpx.TransportError):
                if attempt >= retries:
                    raise
            time.sleep(min(0.5 * (2**attempt), 4.0))
        raise RuntimeError("unreachable")

    def _generate(self, messages, stop=None, run_manager=None, **kwargs: Any) -> ChatResult:
        turn = self._call(messages, **kwargs)
        additional_kwargs: dict[str, Any] = {}
        if turn.reasoning_items:
            additional_kwargs["codex_reasoning_items"] = turn.reasoning_items
        message = AIMessage(
            content=turn.content,
            tool_calls=turn.tool_calls,
            additional_kwargs=additional_kwargs,
            usage_metadata=turn.usage_metadata,
        )
        generation = ChatGeneration(
            message=message,
            generation_info={"finish_reason": turn.finish_reason},
        )
        llm_output = {"token_usage": turn.usage_metadata} if turn.usage_metadata else {}
        return ChatResult(generations=[generation], llm_output=llm_output)


class OpenAICodexClient(BaseLLMClient):
    """Client wrapper matching tradingagents' BaseLLMClient factory contract."""

    def get_llm(self) -> Any:
        llm_kwargs: dict[str, Any] = {"model": self.model}
        for key in ("timeout", "temperature", "max_retries", "reasoning_effort", "callbacks"):
            if key in self.kwargs:
                llm_kwargs[key] = self.kwargs[key]
        if self.base_url:
            llm_kwargs["codex_url"] = self.base_url
        return ChatOpenAICodex(**llm_kwargs)

    def validate_model(self) -> bool:
        return True


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "login":
        token = login_openai_codex()
        print(f"Logged in. account_id={getattr(token, 'account_id', '?')}")
    else:
        print("Usage: python -m tradingagents.llm_clients.openai_codex_client login")
