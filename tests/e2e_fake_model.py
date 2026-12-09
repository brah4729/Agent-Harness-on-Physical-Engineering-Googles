"""End-to-end test with a fake OpenAI-compatible model and fake evaluator.

No Docker, no API key: a local HTTP server plays the model, `serve.py` runs the
real harness, and a WebSocket client plays the PLE evaluator. The fake model
writes one file, then summarizes. Run with:

    uv run python tests/e2e_fake_model.py
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class FakeModel(BaseHTTPRequestHandler):
    """First call: write /app/hello.txt. Later calls: final summary."""

    written: list[tuple[str, bytes]] = []

    def do_POST(self) -> None:  # noqa: N802 (http.server API)
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        messages = body.get("messages", [])
        if any(message.get("role") == "tool" for message in messages):
            message = {
                "role": "assistant",
                "content": "Wrote /app/hello.txt with the requested content.",
            }
            finish = "stop"
        else:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "write_file",
                            "arguments": json.dumps(
                                {"path": "/app/hello.txt", "content": "hello from e2e"}
                            ),
                        },
                    }
                ],
            }
            finish = "tool_calls"
        reply = {
            "id": "chatcmpl-e2e",
            "object": "chat.completion",
            "created": 0,
            "model": body.get("model", "local-dev"),
            "choices": [
                {"index": 0, "message": message, "finish_reason": finish}
            ],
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


async def evaluate(ws_url: str) -> tuple[str, dict[str, int]]:
    """Play the evaluator: send the task, serve container requests, read done."""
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
    final = ""
    written: dict[str, str] = {}
    async with connection:
        await connection.send(
            json.dumps(
                {
                    "type": "task",
                    "protocol": 1,
                    "session": "e2e",
                    "instruction": "Write /app/hello.txt and summarize the result.",
                    "workdir": "/app",
                    "limits": {
                        "agent_timeout_sec": 120,
                        "exec_timeout_sec": 60,
                        "max_output_bytes": 100000,
                        "max_write_bytes": 10000000,
                    },
                    "mcp_servers": [],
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
            if kind == "log":
                continue
            if kind == "result":
                continue
            request_id = message.get("id")
            if kind == "write_file":
                path = message.get("path", "")
                data = base64.b64decode(message.get("content_b64") or "")
                written[path] = data.decode("utf-8", "replace")
                reply = {"type": "result", "id": request_id, "ok": True, "size": len(data)}
            elif kind == "read_file":
                path = message.get("path", "")
                data = written.get(path, "").encode()
                reply = {
                    "type": "result",
                    "id": request_id,
                    "ok": path in written,
                    "content_b64": base64.b64encode(data).decode(),
                    "size": len(data),
                    "truncated": False,
                }
            elif kind == "exec":
                reply = {
                    "type": "result",
                    "id": request_id,
                    "exit_code": 0,
                    "output": "ok\n",
                    "truncated": False,
                    "timed_out": False,
                }
            else:
                reply = {"type": "result", "id": request_id, "ok": False, "error": "unsupported"}
            await connection.send(json.dumps(reply))
    assert written.get("/app/hello.txt") == "hello from e2e", written
    assert "hello.txt" in final, final
    assert usage["calls"] == 2, usage
    assert usage["input_tokens"] > 0 and usage["output_tokens"] > 0, usage
    return final, usage


def main() -> int:
    server, base_url = start_model()
    port = free_port()
    env = dict(os.environ)
    env.update(
        {
            "PORT": str(port),
            "MODEL_BASE_URL": base_url,
            "MODEL_API_KEY": "test-key",
            "MODEL_NAME": "local-dev",
            "MODEL_API": "openai-compatible/local-dev",
            "TRACE_METRICS_PATH": str(ROOT / "tests" / ".e2e_trace.json"),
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
    try:
        final, usage = asyncio.run(evaluate(f"ws://127.0.0.1:{port}"))
        trace_path = Path(env["TRACE_METRICS_PATH"])
        trace = json.loads(trace_path.read_text(encoding="utf-8"))
        assert trace["task_id"] == "e2e", trace
        assert trace["discipline"] == "mechanical", trace  # "hello" task has no clue
        assert trace["tokens_in"] == 200, trace
        assert trace["tokens_out"] == 40, trace
        assert trace["failure_tag"] == "ok", trace
        trace_path.unlink(missing_ok=True)
        print(f"e2e: done -- {final!r}; usage={usage}")
        return 0
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
        output = process.stdout.read() if process.stdout else ""
        if process.returncode not in (0, None) and "error" in output.lower():
            print(output)
        server.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
