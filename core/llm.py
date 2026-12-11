"""Unified OpenAI-compatible client for the PLE model gateway.

Every model call in the harness goes through :class:`LLMClient`. It reads the
environment variables the evaluator injects (``MODEL_BASE_URL``/``OPENAI_BASE_URL``,
``MODEL_API_KEY``/``OPENAI_API_KEY``, ``MODEL_NAME``), retries transient
failures with tenacity, and accumulates token/cost telemetry.

The gateway serves the sponsored models through the OpenAI Chat Completions
API, so one client covers all of them.  Two provider quirks matter:

* Claude rejects ``temperature``/``top_p``/``top_k`` and ``thinking`` budgets,
  and needs an explicit ``max_tokens``.
* Gemini rejects ``thinkingBudget`` and caps output far below the Claude limit.

:func:`sanitize` removes those fields per model family.  Requests are streamed
so a long reasoning turn can be cancelled promptly; :meth:`LLMClient.ask`
reassembles the deltas into a normal ``ChatCompletion`` so the rest of the
harness is unchanged.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
from dataclasses import dataclass
from typing import Any

import openai
from openai.types.chat import ChatCompletion
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

CLAUDE = "claude"
GEMINI = "gemini"
BASE = "base"

# Hard per-family limits.  Claude has no usable default ``max_tokens`` on this
# proxy; Gemini rejects anything above 65536.
CLAUDE_DEFAULT_MAX_TOKENS = 32000
GEMINI_MAX_TOKENS = 65536
MAX_CACHE_MARKERS = 4

# The evaluator's proxy drops a request after 30 minutes idle; multi-minute
# reasoning turns must not time out client-side first.
READ_TIMEOUT_SEC = 1800.0

RETRYABLE_STATUS = {408, 409, 429}

# Fields the Claude proxy rejects outright.
CLAUDE_STRIPPED = ("temperature", "top_p", "top_k")
CACHE_MARKER = {"type": "ephemeral"}

MAX_OUTPUT_TOKENS = int(os.environ.get("MAX_OUTPUT_TOKENS", str(CLAUDE_DEFAULT_MAX_TOKENS)))


def model_family(model: str, api: str | None = None) -> str:
    """Classify a model id as ``claude``, ``gemini``, or ``base`` (case-insensitive)."""
    text = f"{model or ''} {api or ''}".lower()
    if CLAUDE in text:
        return CLAUDE
    if GEMINI in text:
        return GEMINI
    return BASE


def retryable(exc: BaseException) -> bool:
    """Return True for errors worth retrying without changing the request.

    HTTP 400 (``BadRequestError``) is a payload/schema bug: retrying it only
    burns the task budget, so it is always terminal.
    """
    if isinstance(exc, openai.BadRequestError):
        return False
    if isinstance(
        exc,
        (
            openai.APITimeoutError,
            openai.APIConnectionError,
            openai.RateLimitError,
            openai.InternalServerError,
        ),
    ):
        return True
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and 400 <= status < 500:
        return status in RETRYABLE_STATUS
    return isinstance(status, int) and status >= 500


def _strip_cache_markers(messages: list[Any]) -> int:
    """Remove cache breakpoints beyond the first :data:`MAX_CACHE_MARKERS`.

    Claude allows four ephemeral breakpoints per request; extra markers are a
    hard 400.  Returns how many were dropped.
    """
    remaining = MAX_CACHE_MARKERS
    dropped = 0
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict) or "cache_control" not in block:
                    continue
                if remaining > 0:
                    remaining -= 1
                else:
                    block.pop("cache_control", None)
                    dropped += 1
        if "cache_control" in message:
            if remaining > 0:
                remaining -= 1
            else:
                message.pop("cache_control", None)
                dropped += 1
    return dropped


def sanitize(payload: dict[str, Any], family: str | None = None) -> dict[str, Any]:
    """Return a copy of a chat-completions payload the model family accepts.

    Args:
        payload: Keyword arguments for ``chat.completions.create``.
        family: Model family from :func:`model_family`; inferred from the payload
            model when omitted.

    Returns:
        A sanitized copy.  The input payload is never mutated.
    """
    kind = family or model_family(str(payload.get("model") or ""))
    out = copy.deepcopy(payload)
    allowed = out.get("max_tokens", out.get("max_completion_tokens"))
    out.pop("max_completion_tokens", None)

    if kind == CLAUDE:
        for key in CLAUDE_STRIPPED:
            out.pop(key, None)
        thinking = out.get("thinking")
        if isinstance(thinking, dict) and "budget_tokens" in thinking:
            out.pop("thinking", None)
        out["max_tokens"] = int(allowed) if allowed else CLAUDE_DEFAULT_MAX_TOKENS
        messages = out.get("messages")
        if isinstance(messages, list):
            _strip_cache_markers(messages)
    elif kind == GEMINI:
        out.pop("thinkingBudget", None)
        extra = out.get("extra_body")
        if isinstance(extra, dict):
            extra.pop("thinkingBudget", None)
            if not extra:
                out.pop("extra_body", None)
        if allowed:
            out["max_tokens"] = min(int(allowed), GEMINI_MAX_TOKENS)
    elif allowed:
        out["max_tokens"] = int(allowed)
    return out


@dataclass
class UsageTotals:
    """Accumulated token and cost counters for one task."""

    calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read_tokens: int = 0
    est_cost_usd: float = 0.0


def _extra(item: Any) -> dict[str, Any]:
    """Return provider-specific extra fields (e.g. Gemini thought signatures)."""
    extra = getattr(item, "model_extra", None)
    if isinstance(extra, dict):
        return {key: value for key, value in extra.items() if value is not None}
    return {}


def assemble(chunks: list[Any], model: str = "") -> ChatCompletion:
    """Rebuild a non-streamed ``ChatCompletion`` from streamed deltas.

    Text deltas are concatenated, tool calls are merged by ``index`` (accumulating
    ``id``, ``function.name`` and ``function.arguments``), and the final finish
    reason and usage chunk are carried over.  Unknown provider fields such as a
    Gemini thought signature are preserved so they can be replayed.
    """
    text: list[str] = []
    calls: dict[int, dict[str, Any]] = {}
    finish_reason: str | None = None
    usage: Any = None
    reply_id = ""
    created = 0
    reply_model = model
    for chunk in chunks:
        reply_id = reply_id or getattr(chunk, "id", "") or ""
        created = created or int(getattr(chunk, "created", 0) or 0)
        reply_model = getattr(chunk, "model", "") or reply_model
        if getattr(chunk, "usage", None) is not None:
            usage = chunk.usage
        for choice in getattr(chunk, "choices", None) or []:
            finish_reason = getattr(choice, "finish_reason", None) or finish_reason
            delta = getattr(choice, "delta", None)
            if delta is None:
                continue
            if getattr(delta, "content", None):
                text.append(delta.content)
            for call in getattr(delta, "tool_calls", None) or []:
                index = int(getattr(call, "index", 0) or 0)
                slot = calls.setdefault(
                    index,
                    {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                )
                slot.update(_extra(call))
                if getattr(call, "id", None):
                    slot["id"] = call.id
                function = getattr(call, "function", None)
                if function is not None:
                    slot.update(_extra(function))
                    if getattr(function, "name", None):
                        slot["function"]["name"] += function.name
                    if getattr(function, "arguments", None):
                        slot["function"]["arguments"] += function.arguments
    message: dict[str, Any] = {
        "role": "assistant",
        "content": "".join(text) or None,
    }
    if calls:
        ordered = [calls[index] for index in sorted(calls)]
        for position, slot in enumerate(ordered):
            slot["id"] = slot["id"] or f"call_{position}"
        message["tool_calls"] = ordered
    payload: dict[str, Any] = {
        "id": reply_id or "chatcmpl-stream",
        "object": "chat.completion",
        "created": created,
        "model": reply_model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason or ("tool_calls" if calls else "stop"),
            }
        ],
    }
    if usage is not None:
        payload["usage"] = usage.model_dump() if hasattr(usage, "model_dump") else usage
    return ChatCompletion.model_validate(payload)


class LLMClient:
    """Thin, telemetry-aware wrapper around ``openai.AsyncOpenAI``."""

    def __init__(self, model: str | None = None) -> None:
        self.model = model or os.environ.get("MODEL_NAME", "local-dev")
        self.family = model_family(self.model, os.environ.get("MODEL_API", ""))
        self.base_url = os.environ.get("MODEL_BASE_URL") or os.environ.get("OPENAI_BASE_URL")
        self.api_key = os.environ.get("MODEL_API_KEY") or os.environ.get(
            "OPENAI_API_KEY", "local-dev"
        )
        # Only send reasoning_effort when the operator explicitly asked for it;
        # several pro models reject the field outright.
        self.effort = (os.environ.get("REASONING_EFFORT") or "").strip() or None
        self.cache_mark = self.family == CLAUDE
        self.input_cost = float(os.environ.get("INPUT_USD_PER_MTOK", "0") or 0)
        self.output_cost = float(os.environ.get("OUTPUT_USD_PER_MTOK", "0") or 0)
        self.usage = UsageTotals()
        # Calls run until the egress proxy's 30-minute idle limit; the harness
        # wraps them in its own task-deadline timeout.
        self.client = openai.AsyncOpenAI(
            base_url=self.base_url,
            api_key=self.api_key,
            max_retries=0,
            timeout=READ_TIMEOUT_SEC,
        )

    def marked(
        self,
        messages: list[dict[str, Any]],
        cacheable_count: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return messages with Claude prompt-cache breakpoints marked.

        Claude only reuses a prompt prefix when it is explicitly marked; other
        providers cache automatically.  ``cacheable_count`` is the number of
        leading messages to mark; callers can exclude a temporary trailing
        prompt from the cache prefix.
        """
        if not self.cache_mark or not messages:
            return messages
        limit = len(messages) if cacheable_count is None else min(cacheable_count, len(messages))
        if limit <= 0:
            return messages
        out = list(messages)
        for index in {0, limit - 1}:
            message, content = out[index], out[index].get("content")
            if isinstance(content, str) and content:
                out[index] = {
                    **message,
                    "content": [
                        {
                            "type": "text",
                            "text": content,
                            "cache_control": dict(CACHE_MARKER),
                        }
                    ],
                }
            else:
                out[index] = {**message, "cache_control": dict(CACHE_MARKER)}
        return out

    def payload(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        wrap_up: bool = False,
        cacheable_count: int | None = None,
    ) -> dict[str, Any]:
        """Build the sanitized request payload for one call."""
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": self.marked(messages, cacheable_count),
            "max_tokens": MAX_OUTPUT_TOKENS,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if self.effort:
            kwargs["reasoning_effort"] = self.effort
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "none" if wrap_up else "auto"
        return sanitize(kwargs, self.family)

    async def ask(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        wrap_up: bool = False,
        timeout: float | None = None,
        cacheable_count: int | None = None,
    ) -> ChatCompletion:
        """Call the model once (with bounded retries) and record usage.

        Args:
            messages: OpenAI chat messages.
            tools: Function-tool definitions; omitted or empty disables tools.
            wrap_up: When true, forbid further tool calls so the model answers.
            timeout: Optional overall timeout in seconds, used to stop a call
                before the task deadline.  It covers the whole stream.
            cacheable_count: Leading messages to mark as the cacheable prefix.
                Temporary trailing messages, such as the checkpoint flush
                prompt, are not marked.

        Returns:
            The reassembled ``ChatCompletion``.

        Raises:
            asyncio.CancelledError: Immediately, when a cancel frame arrives;
                the in-flight HTTP stream is closed first.
        """
        kwargs = self.payload(
            messages,
            tools,
            wrap_up=wrap_up,
            cacheable_count=cacheable_count,
        )
        request = self._request(kwargs)
        reply = await asyncio.wait_for(request, timeout) if timeout is not None else await request
        self._record(reply)
        return reply

    async def _request(self, kwargs: dict[str, Any]) -> ChatCompletion:
        """Perform one completion call, retrying transient failures."""
        async for attempt in AsyncRetrying(
            retry=retry_if_exception(retryable),
            wait=wait_exponential_jitter(initial=2, max=30),
            stop=stop_after_attempt(3),
            reraise=True,
        ):
            with attempt:
                return await self._complete_once(kwargs)
        raise RuntimeError("unreachable: tenacity exhausted without an error")

    async def _complete_once(self, kwargs: dict[str, Any]) -> ChatCompletion:
        """Stream one reply and reassemble it, falling back to a plain call."""
        stream = await self.client.chat.completions.create(**kwargs)
        if isinstance(stream, ChatCompletion):
            # A stand-in returned the whole object despite stream=True.
            return stream
        if not hasattr(stream, "__aiter__"):
            return await self._plain(kwargs)
        whole = await self._non_streamed(stream)
        if whole is not None:
            # A proxy that ignored stream=True answered with one JSON object;
            # parse the body it already sent instead of paying for a second call.
            return whole
        chunks: list[Any] = []
        try:
            async for chunk in stream:
                chunks.append(chunk)
        except asyncio.CancelledError:
            await self._close(stream)
            raise
        except BaseException:
            await self._close(stream)
            raise
        if not chunks:
            await self._close(stream)
            return await self._plain(kwargs)
        return assemble(chunks, self.model)

    async def _non_streamed(self, stream: Any) -> ChatCompletion | None:
        """Parse a non-SSE response the SDK wrapped in a stream, if that is what it is."""
        response = getattr(stream, "response", None)
        headers = getattr(response, "headers", None)
        if response is None or headers is None:
            return None
        content_type = str(headers.get("content-type") or "").lower()
        if "text/event-stream" in content_type or not content_type:
            return None
        try:
            if not getattr(response, "is_closed", False):
                await response.aread()
            payload = json.loads(response.text)
        except Exception:  # noqa: BLE001 - fall back to a plain call
            return None
        await self._close(stream)
        if not isinstance(payload, dict) or payload.get("object") != "chat.completion":
            return None
        try:
            return ChatCompletion.model_validate(payload)
        except ValueError:
            return None

    async def _plain(self, kwargs: dict[str, Any]) -> ChatCompletion:
        """Call the endpoint without streaming (fallback for test doubles)."""
        plain = dict(kwargs)
        plain.pop("stream", None)
        plain.pop("stream_options", None)
        return await self.client.chat.completions.create(**plain)

    @staticmethod
    async def _close(stream: Any) -> None:
        """Close an HTTP stream without masking the original error."""
        closer = getattr(stream, "close", None) or getattr(stream, "aclose", None)
        if closer is None:
            return
        try:
            result = closer()
            if asyncio.iscoroutine(result):
                await result
        except Exception:  # noqa: BLE001 - closing must never raise
            _ = None

    def _record(self, reply: Any) -> None:
        """Accumulate token counts and estimated USD cost from one reply."""
        usage = getattr(reply, "usage", None)
        if usage is None:
            self.usage.calls += 1
            return
        detail = getattr(usage, "prompt_tokens_details", None)
        cached = int(getattr(detail, "cached_tokens", 0) or 0) if detail else 0
        tokens_in = int(getattr(usage, "prompt_tokens", 0) or 0)
        tokens_out = int(getattr(usage, "completion_tokens", 0) or 0)
        self.usage.calls += 1
        self.usage.tokens_in += tokens_in
        self.usage.tokens_out += tokens_out
        self.usage.cache_read_tokens += cached
        self.usage.est_cost_usd += (
            tokens_in * self.input_cost + tokens_out * self.output_cost
        ) / 1_000_000
