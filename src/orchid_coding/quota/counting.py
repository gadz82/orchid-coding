"""The counting chat-model delegate: one instrument for tokens and calls.

``CountingChatModel`` wraps the model built by ``build_chat_model`` and forwards
every invocation. It records one usage row per window before returning and
counts the call against the per-task ceiling. The ceiling is the only quota
signal that raises: an exhausted window selects the declared fallback instead.

Usage metadata is not universal. When a provider omits it the delegate records
``characters // 4`` and marks the row ``estimated``, so a report never pretends
to a precision the provider did not supply.

Streaming is buffered only for accounting: the delegate forwards every chunk and
records one call when the stream ends (or is closed early). The v0 orchestrator
does not stream role calls; the interface stays complete for integrators.
"""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables import RunnableLambda
from pydantic import PrivateAttr

from ..run.session import PauseRequested
from .ledger import QuotaLedger, TaskCallCounter

__all__ = [
    "CountingChatModel",
    "CountingModelError",
    "QuotaExhausted",
    "UsageTokens",
    "estimate_tokens",
    "extract_usage",
]


class CountingModelError(RuntimeError):
    """The counting delegate was constructed or called incorrectly."""

    code = "counting_model_invalid"


class QuotaExhausted(PauseRequested):
    """No model in the route has budget left; the run must pause."""

    code = "quota_exhausted"

    def __init__(
        self,
        reason: str,
        *,
        windows: Sequence[str] = (),
        approval_id: str | None = None,
    ) -> None:
        super().__init__(reason, approval_id=approval_id)
        self.windows = tuple(windows)


@dataclass(frozen=True, slots=True)
class UsageTokens:
    """Prompt and completion tokens for one call, and whether they are estimated."""

    prompt_tokens: int
    completion_tokens: int
    estimated: bool


_TOOL_CONTENT_TYPES: frozenset[str] = frozenset({"tool_use", "function_call", "tool_call"})


def _has_tool_use_blocks(content: Any) -> bool:
    """Whether content blocks already carry the tool payload (Anthropic-style)."""

    if not isinstance(content, (list, tuple)):
        return False
    return any(isinstance(block, Mapping) and block.get("type") in _TOOL_CONTENT_TYPES for block in content)


def _tool_payload(value: BaseMessage) -> str:
    """The generated arguments of tool calls, which are completion text."""

    parts: list[str] = []
    tool_calls = getattr(value, "tool_calls", None)
    if tool_calls:
        parts.append(json.dumps(tool_calls, sort_keys=True, default=str))
    tool_call_chunks = getattr(value, "tool_call_chunks", None)
    if tool_call_chunks:
        parts.append(json.dumps(tool_call_chunks, sort_keys=True, default=str))
    return "".join(parts)


def _content_text(value: Any) -> str:
    """Flatten the text a message, a chunk or a structured-output payload carries."""

    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, BaseMessage):
        content = _content_text(value.content)
        payload = _tool_payload(value)
        if payload and not _has_tool_use_blocks(value.content):
            return content + payload
        return content
    if isinstance(value, Mapping):
        if "raw" in value:
            return _content_text(value["raw"])
        for key in ("content", "text", "output_text"):
            if key in value:
                return _content_text(value[key])
        return json.dumps(value, sort_keys=True, default=str)
    if isinstance(value, (list, tuple)):
        return "".join(_content_text(item) for item in value)
    content = getattr(value, "content", None)
    if content is not None:
        return _content_text(content)
    return str(value)


def estimate_tokens(value: Any) -> int:
    """The documented ``characters // 4`` estimate; rounded up for a non-empty text."""

    text = _content_text(value)
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 4))


def _mapping_usage(value: Any) -> tuple[int | None, int | None]:
    if not isinstance(value, Mapping):
        return None, None
    prompt = value.get("input_tokens", value.get("prompt_tokens"))
    completion = value.get("output_tokens", value.get("completion_tokens"))
    return (
        int(prompt) if isinstance(prompt, int) else None,
        int(completion) if isinstance(completion, int) else None,
    )


def _metadata_usage(response: Any) -> tuple[int | None, int | None]:
    """Read provider usage metadata from a response or a streamed chunk."""

    if isinstance(response, Mapping) and "raw" in response:
        return _metadata_usage(response["raw"])
    usage_metadata = getattr(response, "usage_metadata", None)
    if usage_metadata is None and isinstance(response, Mapping):
        usage_metadata = response.get("usage_metadata")
    prompt, completion = _mapping_usage(usage_metadata)
    if prompt is not None or completion is not None:
        return prompt, completion
    response_metadata = getattr(response, "response_metadata", None)
    if response_metadata is None and isinstance(response, Mapping):
        response_metadata = response.get("response_metadata")
    if isinstance(response_metadata, Mapping):
        for key in ("token_usage", "usage"):
            prompt, completion = _mapping_usage(response_metadata.get(key))
            if prompt is not None or completion is not None:
                return prompt, completion
    return None, None


def extract_usage(response: Any, prompt: Any) -> UsageTokens:
    """Extract tokens, falling back to the character estimate for a missing side."""

    prompt_tokens, completion_tokens = _metadata_usage(response)
    estimated = False
    content = _content_text(response)
    if prompt_tokens is None:
        prompt_tokens = estimate_tokens(prompt)
        estimated = True
    if completion_tokens is None:
        completion_tokens = estimate_tokens(content)
        estimated = True
    # A provider that reports zero for a side while returning text has not
    # measured it; estimate that side and keep the estimate visible.
    if prompt_tokens == 0 and _content_text(prompt):
        prompt_tokens = estimate_tokens(prompt)
        estimated = True
    if completion_tokens == 0 and content:
        completion_tokens = estimate_tokens(content)
        estimated = True
    return UsageTokens(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, estimated=estimated)


def _stream_usage(chunks: Sequence[Any], prompt: Any) -> UsageTokens:
    """Read the final usage chunk when it is complete, otherwise estimate the stream."""

    metadata_prompt: int | None = None
    metadata_completion: int | None = None
    for chunk in reversed(chunks):
        prompt_tokens, completion_tokens = _metadata_usage(chunk)
        if prompt_tokens is not None or completion_tokens is not None:
            metadata_prompt, metadata_completion = prompt_tokens, completion_tokens
            break
    content = _content_text(chunks)
    prompt_text = _content_text(prompt)
    estimated = False
    if metadata_prompt is None or (metadata_prompt == 0 and prompt_text):
        metadata_prompt = estimate_tokens(prompt_text)
        estimated = True
    if metadata_completion is None or (metadata_completion == 0 and content):
        metadata_completion = estimate_tokens(content)
        estimated = True
    return UsageTokens(
        prompt_tokens=metadata_prompt,
        completion_tokens=metadata_completion,
        estimated=estimated,
    )


class CountingChatModel(BaseChatModel):
    """A transparent ``BaseChatModel`` delegate that feeds the quota ledger."""

    _delegate: BaseChatModel = PrivateAttr()
    _fallback_delegate: BaseChatModel | None = PrivateAttr(default=None)
    _ledger: QuotaLedger = PrivateAttr()
    _run_id: str = PrivateAttr()
    _agent: str = PrivateAttr()
    _role: str = PrivateAttr()
    _primary_model: str = PrivateAttr()
    _fallback_model: str | None = PrivateAttr(default=None)
    _counter: TaskCallCounter = PrivateAttr()

    def __init__(
        self,
        *,
        delegate: BaseChatModel,
        ledger: QuotaLedger,
        run_id: str,
        agent: str,
        role: str,
        primary_model: str,
        counter: TaskCallCounter,
        fallback_delegate: BaseChatModel | None = None,
        fallback_model: str | None = None,
    ) -> None:
        super().__init__()
        if (fallback_delegate is None) != (fallback_model is None):
            raise CountingModelError("a fallback model needs both a delegate and a model id")
        if not ledger.supports(primary_model):
            raise CountingModelError(f"primary model {primary_model!r} is not in the quota matrix")
        if fallback_model is not None and not ledger.supports(fallback_model):
            raise CountingModelError(f"fallback model {fallback_model!r} is not in the quota matrix")
        self._delegate = delegate
        self._fallback_delegate = fallback_delegate
        self._ledger = ledger
        self._run_id = run_id
        self._agent = agent
        self._role = role
        self._primary_model = primary_model
        self._fallback_model = fallback_model
        self._counter = counter

    @property
    def _llm_type(self) -> str:
        return "orchid-counting"

    @property
    def _identifying_params(self) -> Mapping[str, Any]:
        return {
            "model": self._primary_model,
            "fallback_model": self._fallback_model,
            "role": self._role,
            "calls": self._counter.used,
            "call_limit": self._counter.limit,
        }

    @property
    def calls(self) -> int:
        """The per-task call count observed by this delegate."""

        return self._counter.used

    async def _selection(self) -> tuple[BaseChatModel, str]:
        selection = await self._ledger.select(
            run_id=self._run_id,
            role=self._role,
            primary=self._primary_model,
            fallback=self._fallback_model,
        )
        if selection.exhausted:
            raise QuotaExhausted(
                selection.reason or "quota exhausted",
                windows=selection.exhausted_windows,
            )
        if selection.downgraded:
            if self._fallback_delegate is None:
                raise QuotaExhausted(
                    selection.reason or "quota exhausted",
                    windows=selection.exhausted_windows,
                )
            return self._fallback_delegate, selection.model
        return self._delegate, selection.model

    async def _call_async(self, invoke: Any, *, estimate_input: Any) -> Any:
        self._counter.check()
        model, model_name = await self._selection()
        self._counter.record()
        response = await invoke(model)
        usage = extract_usage(response, estimate_input)
        await self._ledger.record(
            run_id=self._run_id,
            agent=self._agent,
            role=self._role,
            model=model_name,
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            estimated=usage.estimated,
        )
        return response

    def _run_sync(self, factory: Any) -> Any:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(factory())
        raise CountingModelError(
            "sync model invocation inside a running event loop is not supported; await ainvoke instead"
        )

    async def ainvoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
        return await self._call_async(
            lambda model: model.ainvoke(input, config=config, **kwargs),
            estimate_input=input,
        )

    def invoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
        return self._run_sync(lambda: self.ainvoke(input, config=config, **kwargs))

    def _generate(
        self,
        messages: Any,
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        message = self.invoke(messages, stop=stop, **kwargs)
        return ChatResult(generations=[ChatGeneration(message=message)])

    async def _agenerate(
        self,
        messages: Any,
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        message = await self.ainvoke(messages, stop=stop, **kwargs)
        return ChatResult(generations=[ChatGeneration(message=message)])

    def bind_tools(
        self,
        tools: Sequence[Any],
        *,
        tool_choice: str | None = None,
        **kwargs: Any,
    ) -> Any:
        bound_kwargs = dict(kwargs)
        if tool_choice is not None:
            bound_kwargs["tool_choice"] = tool_choice

        async def _ainvoke(input: Any, config: Any = None, **extra: Any) -> Any:
            return await self._call_async(
                lambda model: model.bind_tools(tools, **bound_kwargs).ainvoke(input, config=config, **extra),
                estimate_input=input,
            )

        def _invoke(input: Any, config: Any = None, **extra: Any) -> Any:
            return self._run_sync(lambda: _ainvoke(input, config=config, **extra))

        return RunnableLambda(_invoke, afunc=_ainvoke)

    def with_structured_output(
        self,
        schema: Any,
        *,
        include_raw: bool = False,
        **kwargs: Any,
    ) -> Any:
        async def _ainvoke(input: Any, config: Any = None, **extra: Any) -> Any:
            return await self._call_async(
                lambda model: model.with_structured_output(schema, include_raw=include_raw, **kwargs).ainvoke(
                    input, config=config, **extra
                ),
                estimate_input=input,
            )

        def _invoke(input: Any, config: Any = None, **extra: Any) -> Any:
            return self._run_sync(lambda: _ainvoke(input, config=config, **extra))

        return RunnableLambda(_invoke, afunc=_ainvoke)

    def _stream(
        self,
        messages: Any,
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        self._counter.check()
        model, model_name = self._run_sync(lambda: self._selection())
        self._counter.record()
        chunks: list[Any] = []
        try:
            for chunk in model.stream(messages, stop=stop, **kwargs):
                chunks.append(chunk)
                yield ChatGenerationChunk(message=chunk)
        finally:
            self._run_sync(lambda: self._record_stream(model_name, chunks, messages))

    async def _astream(
        self,
        messages: Any,
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        self._counter.check()
        model, model_name = await self._selection()
        self._counter.record()
        chunks: list[Any] = []
        try:
            async for chunk in model.astream(messages, stop=stop, **kwargs):
                chunks.append(chunk)
                yield ChatGenerationChunk(message=chunk)
        finally:
            await self._record_stream(model_name, chunks, messages)

    async def _record_stream(self, model_name: str, chunks: Sequence[Any], messages: Any) -> None:
        usage = _stream_usage(chunks, messages)
        await self._ledger.record(
            run_id=self._run_id,
            agent=self._agent,
            role=self._role,
            model=model_name,
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            estimated=usage.estimated,
        )
