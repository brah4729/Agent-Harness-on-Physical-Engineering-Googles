"""Deterministic OpenAI-compatible stand-in model for local kit checks.

The kit's `model`, `smoke`, `mcp`, and `cancel` stages need a model endpoint.
Without a sponsored-model proxy, this server answers with a scripted, legal
chat completion so the build, egress, WebSocket, tool-loop, MCP, and
cancellation plumbing can still be exercised. It is a test double, not an
LLM: it cannot measure answer quality, prompt caching, or cost.

It speaks the streaming protocol the harness now uses (SSE chunks with
`stream_options.include_usage`), and also answers non-streamed requests.

Run for kit check:
    python tests/fake_model_server.py --port 8011 --name plebench-fake-model
    docker network create plebench-serve-egress            # once
    docker run -d --name plebench-fake-model \
      --network plebench-serve-egress --network-alias plebench-fake-model \
      -v "$PWD/tests":/tests:ro python:3.12-slim \
      python /tests/fake_model_server.py --port 8011
    MODEL_PROXY_URL=http://plebench-fake-model:8011/v1 MODEL_PROXY_KEY=local-dev \
      .venv/bin/python -m kit check ../Agent-Harness-on-Physical-Engineering-Googles --cancel-test
"""

from __future__ import annotations

import argparse
import json
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

SECRET = "open sesame"
WORD = re.compile(r"MCP-[0-9A-F]{8}")


def _text(text: str, finish: str = "stop", model: str = "local-dev") -> dict[str, Any]:
    """Build a non-streamed chat completion payload."""
    return {
        "id": "chatcmpl-standin",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": finish,
            }
        ],
        "usage": {
            "prompt_tokens": 200,
            "completion_tokens": 40,
            "total_tokens": 240,
            "prompt_tokens_details": {"cached_tokens": 0},
        },
    }


def _tool(name: str, call_id: str, arguments: dict[str, Any], model: str) -> dict[str, Any]:
    """Build a non-streamed tool-call completion payload."""
    return {
        "id": "chatcmpl-standin",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(arguments)},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {
            "prompt_tokens": 200,
            "completion_tokens": 40,
            "total_tokens": 240,
            "prompt_tokens_details": {"cached_tokens": 0},
        },
    }


def decide(body: dict[str, Any]) -> dict[str, Any]:
    """Choose one scripted reply from the request messages and tools."""
    model = str(body.get("model") or "local-dev")
    messages = body.get("messages") or []
    tools = {item["function"]["name"] for item in body.get("tools") or [] if "function" in item}
    tool_results = [m for m in messages if isinstance(m, dict) and m.get("role") == "tool"]
    tool_text = " ".join(str(m.get("content") or "") for m in tool_results)
    called: set[str] = set()
    for message in messages:
        if isinstance(message, dict) and message.get("role") == "assistant":
            for call in message.get("tool_calls") or []:
                called.add(str((call.get("function") or {}).get("name") or ""))
    instruction = " ".join(
        str(m.get("content") or "")
        for m in messages
        if isinstance(m, dict) and m.get("role") == "user"
    ).lower()

    # The kit's MCP stub mints a random `MCP-XXXXXXXX` word, so read it from the
    # tool result instead of hardcoding one.
    word = WORD.search(tool_text)
    secret = word.group(0) if word else (SECRET if SECRET in tool_text else "")
    if secret and "/app/mcp.txt" not in tool_text:
        return _tool(
            "write_file",
            "call_mcp_write",
            {"path": "/app/mcp.txt", "content": secret + "\n"},
            model,
        )
    if "/app/mcp.txt" in tool_text:
        return _text("Wrote /app/mcp.txt with the secret word. done", model=model)
    if "/app/hello.txt" in tool_text:
        return _text("Wrote /app/hello.txt. done", model=model)
    if "mcp.txt" in tool_text:
        return _text("Wrote /app/mcp.txt. done", model=model)
    if "hello.txt" in tool_text:
        return _text("Wrote /app/hello.txt. done", model=model)

    wants_mcp = "secret" in instruction or "mcp" in instruction or "app" in instruction
    if wants_mcp and "mcp_call" in tools:
        if "mcp_list" in tools and "mcp_list" not in called:
            return _tool("mcp_list", "call_list", {"query": "secret"}, model)
        if "mcp_call" not in called:
            return _tool("mcp_call", "call_mcp", {"tool": "secret_word", "arguments": "{}"}, model)
    if "write_file" in tools:
        if "mcp" in instruction:
            return _tool(
                "write_file",
                "call_write",
                {"path": "/app/mcp.txt", "content": "MCP-UNKNOWN\n"},
                model,
            )
        content = "HELLO\n" if "hello" in instruction else "done\n"
        name = "hello.txt" if "hello" in instruction else "out.txt"
        return _tool(
            "write_file",
            "call_write",
            {"path": f"/app/{name}", "content": content},
            model,
        )
    return _text("done", model=model)


def sse_chunks(reply: dict[str, Any]) -> list[str]:
    """Render a completion payload as OpenAI-style SSE `data:` lines."""
    model = reply.get("model", "local-dev")
    choice = reply["choices"][0]
    message = choice["message"]
    base = {
        "id": reply["id"],
        "object": "chat.completion.chunk",
        "created": reply["created"],
        "model": model,
    }
    out: list[str] = []
    first = dict(
        base, choices=[{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]
    )
    out.append("data: " + json.dumps(first) + "\n\n")
    if message.get("content"):
        for piece in (
            message["content"][: len(message["content"]) // 2],
            message["content"][len(message["content"]) // 2 :],
        ):
            if not piece:
                continue
            chunk = dict(
                base,
                choices=[{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
            )
            out.append("data: " + json.dumps(chunk) + "\n\n")
    for index, call in enumerate(message.get("tool_calls") or []):
        args = call["function"]["arguments"]
        split = max(1, len(args) // 2)
        pieces = [part for part in (args[:split], args[split:]) if part]
        for position, part in enumerate(pieces):
            first = position == 0
            chunk = dict(
                base,
                choices=[
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": index,
                                    "id": call["id"] if first else None,
                                    "type": "function",
                                    "function": {
                                        "name": call["function"]["name"] if first else None,
                                        "arguments": part,
                                    },
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ],
            )
            out.append("data: " + json.dumps(chunk) + "\n\n")
    final = dict(
        base, choices=[{"index": 0, "delta": {}, "finish_reason": choice["finish_reason"]}]
    )
    out.append("data: " + json.dumps(final) + "\n\n")
    usage = dict(base, choices=[], usage=reply["usage"])
    out.append("data: " + json.dumps(usage) + "\n\n")
    out.append("data: [DONE]\n\n")
    return out


class Handler(BaseHTTPRequestHandler):
    """Minimal OpenAI-compatible endpoint used only by local checks."""

    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) or b"{}"
        try:
            body = json.loads(raw)
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        reply = decide(body)
        if body.get("stream"):
            payload = "".join(sse_chunks(reply)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        payload = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        payload = json.dumps({"object": "list", "data": []}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args: object) -> None:
        """Silence the default request log."""


def main() -> int:
    parser = argparse.ArgumentParser(description="Deterministic OpenAI-compatible stand-in model")
    parser.add_argument("--port", type=int, default=8011)
    parser.add_argument("--host", default="0.0.0.0")
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"stand-in model listening on {args.host}:{args.port}", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
