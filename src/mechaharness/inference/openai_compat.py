"""OpenAI-compatible inference strategy.

Covers OpenAI, Azure OpenAI (compat endpoints), Groq, Together, Fireworks,
LM Studio, vLLM, Ollama (OpenAI mode), and most local OpenAI-shaped servers.

HTTP JSON is modeled in ``mechaharness.inference.openai_wire``. Portable domain
types stay in ``mechaharness.core.types``; this strategy maps between them.
"""

from __future__ import annotations

import json
import math
from collections.abc import AsyncIterator
from typing import Any

from pyiv.http import AsyncHttpClient, HttpError
from pyiv.process import OsEnvironment

from mechaharness.config import Settings
from mechaharness.core.exceptions import InferenceError
from mechaharness.core.types import (
    ChatMessage,
    CompletionRequest,
    CompletionResponse,
    Role,
    ToolCall,
    ToolDefinition,
    Usage,
)
from mechaharness.inference.base import InferenceStrategy
from mechaharness.inference.openai_request import OpenAIRequestPolicy, PreparedOpenAIRequest
from mechaharness.inference.openai_wire import (
    OpenAIChatCompletionChunk,
    OpenAIChatCompletionRequest,
    OpenAIChatCompletionResponse,
    OpenAIChatMessage,
    OpenAIFunction,
    OpenAIFunctionDef,
    OpenAIResponseMessage,
    OpenAIToolCall,
    OpenAIToolDef,
    OpenAIUsage,
    decode_tool_arguments,
)
from mechaharness.reason_connection import ReasonConnectionConfig


def _domain_tool_calls_to_wire(calls: list[ToolCall] | None) -> list[OpenAIToolCall] | None:
    if not calls:
        return None
    return [
        OpenAIToolCall(
            id=tc.id,
            type="function",
            function=OpenAIFunction(
                name=tc.name,
                arguments=json.dumps(tc.arguments),
            ),
        )
        for tc in calls
    ]


def _domain_messages_to_wire(messages: list[ChatMessage]) -> list[OpenAIChatMessage]:
    wire: list[OpenAIChatMessage] = []
    for msg in messages:
        wire.append(
            OpenAIChatMessage(
                role=msg.role.value,
                content=msg.content,
                name=msg.name,
                tool_call_id=msg.tool_call_id,
                tool_calls=_domain_tool_calls_to_wire(msg.tool_calls),
                reasoning_content=msg.reasoning_content,
            )
        )
    return wire


def _domain_tools_to_wire(tools: list[ToolDefinition] | None) -> list[OpenAIToolDef] | None:
    if not tools:
        return None
    return [
        OpenAIToolDef(
            type="function",
            function=OpenAIFunctionDef(
                name=tool.name,
                description=tool.description,
                parameters=tool.parameters or {"type": "object", "properties": {}},
            ),
        )
        for tool in tools
    ]


def _wire_tool_calls_to_domain(calls: list[OpenAIToolCall] | None) -> list[ToolCall] | None:
    if not calls:
        return None
    return [
        ToolCall(
            id=call.id,
            name=call.function.name,
            arguments=decode_tool_arguments(call.function.arguments),
        )
        for call in calls
    ]


def _wire_usage_to_domain(usage: OpenAIUsage | None) -> Usage:
    """Always return a Usage object (matches prior strategy behavior).

    Cached prompt tokens are lifted from ``prompt_tokens_details.cached_tokens``
    or a top-level ``cached_tokens`` field when providers report them.
    """
    if usage is None:
        return Usage()
    cached: int | None = None
    details = getattr(usage, "prompt_tokens_details", None)
    cached_raw = getattr(usage, "cached_tokens", None)
    if isinstance(details, dict) and details.get("cached_tokens") is not None:
        try:
            cached = int(details["cached_tokens"])
        except (TypeError, ValueError):
            cached = None
    elif cached_raw is not None:
        try:
            cached = int(cached_raw)
        except (TypeError, ValueError):
            cached = None
    else:
        extra = usage.model_extra or {}
        details_extra = extra.get("prompt_tokens_details")
        if isinstance(details_extra, dict) and details_extra.get("cached_tokens") is not None:
            try:
                cached = int(details_extra["cached_tokens"])
            except (TypeError, ValueError):
                cached = None
        elif extra.get("cached_tokens") is not None:
            try:
                cached = int(extra["cached_tokens"])
            except (TypeError, ValueError):
                cached = None
    return Usage(
        prompt_tokens=usage.prompt_tokens,
        completion_tokens=usage.completion_tokens,
        total_tokens=usage.total_tokens,
        cached_tokens=cached,
    )


def _wire_message_to_domain(message: OpenAIResponseMessage) -> ChatMessage:
    try:
        role = Role(message.role)
    except ValueError:
        role = Role.ASSISTANT
    return ChatMessage(
        role=role,
        content=message.content,
        name=message.name,
        tool_call_id=message.tool_call_id,
        tool_calls=_wire_tool_calls_to_domain(message.tool_calls),
        reasoning_content=message.resolved_reasoning_content,
    )


def domain_request_to_wire(
    request: CompletionRequest,
    *,
    default_model: str,
    stream: bool | None = None,
) -> OpenAIChatCompletionRequest:
    return OpenAIChatCompletionRequest(
        model=request.model or default_model,
        messages=_domain_messages_to_wire(request.messages),
        tools=_domain_tools_to_wire(request.tools),
        temperature=request.temperature,
        max_tokens=request.max_tokens,
        stop=request.stop,
        stream=stream,
    )


def wire_response_to_domain(wire: OpenAIChatCompletionResponse) -> CompletionResponse:
    if not wire.choices:
        raise InferenceError(f"Malformed OpenAI-compat response: no choices in {wire!r}")
    choice = wire.choices[0]
    return CompletionResponse(
        message=_wire_message_to_domain(choice.message),
        finish_reason=choice.finish_reason,
        usage=_wire_usage_to_domain(wire.usage),
        raw=wire.model_dump(mode="json"),
    )


class OpenAICompatStrategy(InferenceStrategy):
    """HTTP client for OpenAI Chat Completions and compatible local endpoints.

    Hosts inject an ``AsyncHttpClient`` and own its lifetime. Settings must
    contain the resolved endpoint and credentials; ``apply_backend_defaults``
    resolves ``OPENAI_API_KEY`` for the cloud backend. See the OpenAI setup
    guide for explicit live-test opt-in and local endpoint configuration.

    Example (in-memory HTTP response; no API credentials or network needed):
        >>> import asyncio
        >>> from pyiv.http import MemoryAsyncHttpClient
        >>> client = MemoryAsyncHttpClient()
        >>> client.add("POST", "http://example.invalid/v1/chat/completions", json={
        ...     "id": "demo", "object": "chat.completion", "created": 0,
        ...     "model": "demo", "choices": [{"index": 0,
        ...         "message": {"role": "assistant", "content": "ok"},
        ...         "finish_reason": "stop"}],
        ... })
        >>> settings = Settings(model="demo", base_url="http://example.invalid/v1",
        ...                     api_key=None)
        >>> from pyiv.process import MemoryEnvironment
        >>> from mechaharness.reason_connection import ReasonConnectionConfig
        >>> strategy = OpenAICompatStrategy(settings, client, timeout=5,
        ...     connection=ReasonConnectionConfig(settings, MemoryEnvironment()))
        >>> request = CompletionRequest(model="demo", messages=[
        ...     ChatMessage(role=Role.USER, content="hi")])
        >>> response = asyncio.run(strategy.complete(request))
        >>> response.message.content
        'ok'
    """

    name = "openai_compat"

    def __init__(
        self,
        settings: Settings,
        client: AsyncHttpClient,
        request_policy: OpenAIRequestPolicy | None = None,
        *,
        timeout: float | None = None,
        connection: ReasonConnectionConfig | None = None,
    ) -> None:
        # Compatibility composition boundary for callers constructing an adapter
        # directly. Config-created adapters always receive the bound connection.
        if connection is None:
            connection = ReasonConnectionConfig(settings, OsEnvironment(), timeout_seconds=timeout)
        self.base_url = connection.base_url.rstrip("/")
        self.api_key = connection.api_key
        self.default_model = settings.model
        self._timeout = float(timeout) if timeout is not None else connection.timeout_seconds
        if not math.isfinite(self._timeout) or self._timeout <= 0:
            raise ValueError("HTTP timeout must be positive and finite")
        self.request_policy = (
            request_policy if request_policy is not None else OpenAIRequestPolicy()
        )
        self._owns_client = False
        self._client = client

    def _build_headers(self, extra: dict[str, str] | None) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if extra:
            headers.update(extra)
        return headers

    def _completions_url(self) -> str:
        return f"{self.base_url}/chat/completions"

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "base_url": self.base_url,
            "default_model": self.default_model,
            "auth": "api_key" if self.api_key else "none",
        }

    def prepare_request(
        self, request: CompletionRequest, *, stream: bool | None = None
    ) -> PreparedOpenAIRequest:
        """Normalize once for transport and fingerprint the same full JSON body."""
        wire = domain_request_to_wire(request, default_model=self.default_model, stream=stream)
        return self.request_policy.prepare(
            wire.model_dump(mode="json", exclude_none=True),
            request.extra,
            endpoint=self.base_url,
        )

    def _build_body(
        self, request: CompletionRequest, *, stream: bool | None = None
    ) -> dict[str, Any]:
        return self.prepare_request(request, stream=stream).body

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        body = self._build_body(request)
        try:
            resp = await self._client.post(
                self._completions_url(),
                json=body,
                headers=self._build_headers(None),
                timeout=self._timeout,
            )
            resp.raise_for_status()
        except HttpError as exc:
            raise InferenceError(f"OpenAI-compat request failed: {exc}") from exc

        try:
            wire = OpenAIChatCompletionResponse.model_validate(resp.json())
            return wire_response_to_domain(wire)
        except InferenceError:
            raise
        except Exception as exc:
            raise InferenceError(f"Malformed OpenAI-compat response: {resp.text!r}") from exc

    async def stream(self, request: CompletionRequest) -> AsyncIterator[str]:
        body = self._build_body(request, stream=True)
        try:
            async with self._client.stream(
                "POST",
                self._completions_url(),
                json=body,
                headers=self._build_headers(None),
                timeout=self._timeout,
            ) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    payload = line[6:].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        chunk = OpenAIChatCompletionChunk.model_validate_json(payload)
                    except Exception:
                        continue
                    if not chunk.choices:
                        continue
                    text = chunk.choices[0].delta.content
                    if text:
                        yield text
        except HttpError as exc:
            raise InferenceError(f"OpenAI-compat stream failed: {exc}") from exc

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
