"""End-to-end MCP test with fake model, evaluator, and app server.

The task advertises an MCP server named ``apps``. The fake model discovers its
tools with ``mcp_list``, calls ``secret_word`` with ``mcp_call``, then
summarizes. The fake evaluator answers the harness's ``http`` requests as the
MCP server, so no Docker, network, or API key is needed.

Run with ``uv run python tests/e2e_mcp.py``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


class FakeModel(BaseHTTPRequestHandler):
    """Scripted model: discover a tool, call it, then answer."""

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        messages = body.get("messages", [])
        tool_results = sum(1 for message in messages if message.get("role") == "tool")
        if tool_results == 0:
            call = {
                "id": "call_list",
                "type": "function",
                "function": {
                    "name": "mcp_list",
                    "arguments": json.dumps({"server": "apps", "query": "secret"}),
                },
            }
            finish = "tool_calls"
        elif tool_results == 1:
            call = {
                "id": "call_secret",
                "type": "function",
                "function": {
                    "name": "mcp_call",
                    "arguments": json.dumps(
                        {
                            "server": "apps",
                            "tool": "secret_word",
                            "arguments": "{}",
                        }
                    ),
                },
            }
            finish = "tool_calls"
        else:
            call = None
            finish = "stop"
        message = {
            "role": "assistant",
            "content": (None if call else "The secret word from the apps server is open sesame."),
        }
        if call:
            message["tool_calls"] = [call]
        reply = {
            "id": "chatcmpl-mcp",
            "object": "chat.completion",
            "created": 0,
            "model": body.get("model", "local-dev"),
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "total_tokens": 120,
            },
        }
        payload = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args: object) -> None:
        """Silence the default request log."""


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def start_model() -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeModel)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/v1"


def mcp_reply(message: dict[str, Any], methods: list[str]) -> dict[str, Any]:
    """Answer one MCP JSON-RPC call embedded in an ``http`` protocol request."""
    body = json.loads(base64.b64decode(message.get("body_b64") or "") or b"{}")
    method = body.get("method")
    methods.append(str(method))
    headers = {
        "Content-Type": "application/json",
        "Mcp-Session-Id": "e2e-session",
    }
    if method == "notifications/initialized":
        status, payload = 202, b""
    elif method == "initialize":
        status = 200
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": body.get("id"),
                "result": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "apps", "version": "1"},
                },
            }
        ).encode()
    elif method == "tools/list":
        status = 200
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": body.get("id"),
                "result": {
                    "tools": [
                        {
                            "name": "secret_word",
                            "description": "Return the secret word",
                            "inputSchema": {
                                "type": "object",
                                "properties": {},
                            },
                        }
                    ]
                },
            }
        ).encode()
    elif method == "tools/call":
        status = 200
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": body.get("id"),
                "result": {"content": [{"type": "text", "text": "open sesame"}]},
            }
        ).encode()
    else:
        status = 400
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": body.get("id"),
                "error": {"code": -32601, "message": f"unknown method {method}"},
            }
        ).encode()
    return {
        "type": "result",
        "id": message.get("id"),
        "ok": True,
        "status": status,
        "headers": headers,
        "body_b64": base64.b64encode(payload).decode(),
        "truncated": False,
    }


async def evaluate(ws_url: str) -> tuple[str, dict[str, int], list[str]]:
    """Play the evaluator, including the MCP server behind ``http``."""
    import websockets

    deadline = time.time() + 20
    connection = None
    while time.time() < deadline:
        try:
            connection = await websockets.connect(ws_url, open_timeout=1)
            break
        except OSError:
            await asyncio.sleep(0.1)
    if connection is None:
        raise AssertionError("serve.py did not start listening")

    usage = {"calls": 0, "input_tokens": 0, "output_tokens": 0}
    methods: list[str] = []
    final = ""
    async with connection:
        await connection.send(
            json.dumps(
                {
                    "type": "task",
                    "protocol": 1,
                    "session": "e2e-mcp",
                    "instruction": ("Use the apps server to find the secret word, then summarize."),
                    "workdir": "/app",
                    "limits": {
                        "agent_timeout_sec": 3600,
                        "exec_timeout_sec": 60,
                        "max_output_bytes": 100000,
                        "max_write_bytes": 10000000,
                    },
                    "mcp_servers": [
                        {
                            "name": "apps",
                            "url": "http://127.0.0.1:8000/mcp/",
                            "transport": "streamable-http",
                        }
                    ],
                }
            )
        )
        while True:
            message = json.loads(await asyncio.wait_for(connection.recv(), 30))
            kind = message.get("type")
            if kind == "done":
                final = message.get("final_message", "")
                break
            if kind == "error":
                raise AssertionError(f"harness error: {message}")
            if kind == "usage":
                usage["calls"] += 1
                usage["input_tokens"] += message.get("input_tokens", 0)
                usage["output_tokens"] += message.get("output_tokens", 0)
                continue
            if kind in ("log", "result"):
                continue
            if kind == "http":
                await connection.send(json.dumps(mcp_reply(message, methods)))
                continue
            if kind == "exec":
                reply = {
                    "type": "result",
                    "id": message.get("id"),
                    "exit_code": 0,
                    "output": "ok\n",
                    "truncated": False,
                    "timed_out": False,
                }
            elif kind == "read_file":
                reply = {
                    "type": "result",
                    "id": message.get("id"),
                    "ok": False,
                    "error": "not used in this test",
                }
            elif kind == "write_file":
                reply = {
                    "type": "result",
                    "id": message.get("id"),
                    "ok": True,
                    "size": 0,
                }
            else:
                reply = {
                    "type": "result",
                    "id": message.get("id"),
                    "ok": False,
                    "error": f"unsupported request {kind}",
                }
            await connection.send(json.dumps(reply))

    assert "open sesame" in final, final
    assert usage == {"calls": 3, "input_tokens": 300, "output_tokens": 60}, usage
    for method in ("initialize", "notifications/initialized", "tools/list", "tools/call"):
        assert method in methods, methods
    return final, usage, methods


def main() -> int:
    model, base_url = start_model()
    port = free_port()
    trace_path = Path(tempfile.gettempdir()) / "harness_e2e_mcp_trace.json"
    env = dict(os.environ)
    env.update(
        {
            "PORT": str(port),
            "MODEL_BASE_URL": base_url,
            "MODEL_API_KEY": "test-key",
            "MODEL_NAME": "local-dev",
            "MODEL_API": "openai-compatible/local-dev",
            "TRACE_METRICS_PATH": str(trace_path),
        }
    )
    process = subprocess.Popen(
        [sys.executable, str(ROOT / "serve.py")],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    failed = True
    try:
        final, usage, methods = asyncio.run(evaluate(f"ws://127.0.0.1:{port}"))
        trace = json.loads(trace_path.read_text(encoding="utf-8"))
        assert trace["task_id"] == "e2e-mcp", trace
        assert trace["tokens_in"] == 300, trace
        assert trace["tokens_out"] == 60, trace
        assert trace["failure_tag"] == "ok", trace
        trace_path.unlink(missing_ok=True)
        failed = False
        print(f"e2e-mcp: done -- {final!r}; methods={methods}; usage={usage}")
        return 0
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
        if failed:
            output = process.stdout.read() if process.stdout else ""
            print("serve output:", output[-3000:], flush=True)
        model.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
