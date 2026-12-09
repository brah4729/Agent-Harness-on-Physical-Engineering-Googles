"""Unified OpenAI-compatible client for the PLE model gateway.

Every model call in the harness goes through :class:`LLMClient`. It reads the
environment variables the evaluator injects (``MODEL_BASE_URL``/``OPENAI_BASE_URL``,
``MODEL_API_KEY``/``OPENAI_API_KEY``, ``MODEL_NAME``), retries transient
failures with tenacity, and accumulates token/cost telemetry.

The gateway serves the sponsored models through the OpenAI Chat Completions
API, so one client covers all of them.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from typing import Any

import openai
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

# Reasoning effort defaults mirror the official sample: Claude/GLM/GPT/DeepSeek
# take "max"; Gemini and the open-weight models take "high".
MAX_EFFORT_MODELS = ("claude", "glm", "gpt-6", "deepseek-v4")

MAX_OUTPUT_TOKENS = int(os.environ.get("MAX_OUTPUT_TOKENS", "32000"))
RETRYABLE_STATUS = {408, 409, 429}


def retryable(exc: BaseException) -> bool:
    """Return True for errors worth retrying without changing the request."""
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
    return isinstance(status, int) and (status in RETRYABLE_STATUS or status >= 500)


@dataclass
class UsageTotals:
    """Accumulated token and cost counters for one task."""

    calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read_tokens: int = 0
    est_cost_usd: float = 0.0


class LLMClient:
    """Thin, telemetry-aware wrapper around ``openai.AsyncOpenAI``."""

    def __init__(self, model: str | None = None) -> None:
        self.model = model or os.environ.get("MODEL_NAME", "local-dev")
        self.base_url = os.environ.get("MODEL_BASE_URL") or os.environ.get("OPENAI_BASE_URL")
        self.api_key = os.environ.get("MODEL_API_KEY") or os.environ.get(
            "OPENAI_API_KEY", "local-dev"
        )
        self.effort = os.environ.get("REASONING_EFFORT") or (
            "max" if any(name in self.model.lower() for name in MAX_EFFORT_MODELS) else "high"
        )
        self.cache_mark = "claude" in self.model.lower()
        self.input_cost = float(os.environ.get("INPUT_USD_PER_MTOK", "0") or 0)
        self.output_cost = float(os.environ.get("OUTPUT_USD_PER_MTOK", "0") or 0)
        self.usage = UsageTotals()
        # Calls run until the egress proxy's 30-minute idle limit; the harness
        # wraps them in its own task-deadline timeout.
        self.client = openai.AsyncOpenAI(
            base_url=self.base_url,
            api_key=self.api_key,
            max_retries=0,
            timeout=1800,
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
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                }
            else:
                out[index] = {**message, "cache_control": {"type": "ephemeral"}}
        return out

    async def ask(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        wrap_up: bool = False,
        timeout: float | None = None,
        cacheable_count: int | None = None,
    ) -> Any:
        """Call the model once (with bounded retries) and record usage.

        Args:
            messages: OpenAI chat messages.
            tools: Function-tool definitions; omitted or empty disables tools.
            wrap_up: When true, forbid further tool calls so the model answers.
            timeout: Optional overall timeout in seconds, used to stop a call
                before the task deadline.
            cacheable_count: Leading messages to mark as the cacheable prefix.
                Temporary trailing messages, such as the checkpoint flush
                prompt, are not marked.

        Returns:
            The ``ChatCompletion`` returned by the gateway.
        """
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": self.marked(messages, cacheable_count),
            "reasoning_effort": self.effort,
            "max_completion_tokens": MAX_OUTPUT_TOKENS,
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "none" if wrap_up else "auto"
        request = self._request(kwargs)
        reply = await asyncio.wait_for(request, timeout) if timeout is not None else await request
        self._record(reply)
        return reply

    async def _request(self, kwargs: dict[str, Any]) -> Any:
        """Perform one completion call, retrying transient failures."""
        async for attempt in AsyncRetrying(
            retry=retry_if_exception(retryable),
            wait=wait_exponential_jitter(initial=2, max=30),
            stop=stop_after_attempt(3),
            reraise=True,
        ):
            with attempt:
                return await self.client.chat.completions.create(**kwargs)
        raise RuntimeError("unreachable: tenacity exhausted without an error")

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
