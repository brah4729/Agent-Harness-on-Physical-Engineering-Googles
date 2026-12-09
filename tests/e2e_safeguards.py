"""End-to-end safeguards test with a fake model and fake evaluator.

Covers the blackboard/file ledger, the pre-done gate bounce, and the
cache-safe state block.  Run with:

    uv run python tests/e2e_safeguards.py
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUESTS: list[list[dict]] = []
REQUEST_LOCK = threading.Lock()


class FakeModel(BaseHTTPRequestHandler):
    """Deliberately finish once with a missing deliverable, then fix it."""

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        messages = body.get("messages", [])
        with REQUEST_LOCK:
            REQUESTS.append(messages)
        user_text = "\n".join(
            str(message.get("content") or "")
            for message in messages
            if message.get("role") == "user"
        )
        has_tool = any(message.get("role") == "tool" for message in messages)
        wrote = any(
            "wrote " in str(message.get("content") or "")
            for message in messages
            if message.get("role") == "tool"
        )
        if "FINISH BLOCKED" in user_text and not wrote:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"write_{len(REQUESTS)}",
                        "type": "function",
                        "function": {
                            "name": "write_file",
                            "arguments": json.dumps(
                                {"path": "/app/final.txt", "content": "final answer\n"}
                            ),
                        },
                    }
                ],
            }
            finish = "tool_calls"
        elif not has_tool:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "register",
                        "type": "function",
                        "function": {
                            "name": "blackboard",
                            "arguments": json.dumps(
                                {"action": "deliverable", "key": "/app/final.txt"}
                            ),
                        },
                    }
                ],
            }
            finish = "tool_calls"
        elif wrote:
            message = {"role": "assistant", "content": "Done: /app/final.txt is final."}
            finish = "stop"
        else:
            message = {"role": "assistant", "content": "Done. The deliverable is ready."}
            finish = "stop"
        reply = {
            "id": "chatcmpl-safeguards",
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


def _exec_reply(command: str, written: dict[str, str]) -> str:
    match = re.search(r"for p in (.*?); do", command)
    if not match:
        return "ok\n"
    paths = shlex.split(match.group(1))
    lines = []
    for path in paths:
        if path not in written:
            lines.append(f"MISSING\t{path}")
        elif not written[path]:
            lines.append(f"EMPTY\t{path}")
        else:
            lines.append(f"OK\t{path}")
    return "\n".join(lines) + "\n"


async def evaluate(ws_url: str) -> tuple[str, dict[str, int], dict[str, str]]:
    """Play the evaluator, including the finish-gate exec requests."""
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
                    "session": "safeguards",
                    "instruction": (
                        "Create /app/final.txt and register it as the deliverable. "
                        "Do not finish until it exists."
                    ),
                    "workdir": "/app",
                    "limits": {
                        "agent_timeout_sec": 3600,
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
            if kind in ("log", "result"):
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
                    "output": _exec_reply(message.get("command", ""), written),
                    "truncated": False,
                    "timed_out": False,
                }
            else:
                reply = {"type": "result", "id": request_id, "ok": False, "error": "unsupported"}
            await connection.send(json.dumps(reply))
    return final, usage, written


def main() -> int:
    server, base_url = start_model()
    port = free_port()
    with tempfile.TemporaryDirectory() as state_dir:
        env = dict(os.environ)
        env.update(
            {
                "PORT": str(port),
                "MODEL_BASE_URL": base_url,
                "MODEL_API_KEY": "test-key",
                "MODEL_NAME": "local-dev",
                "MODEL_API": "openai-compatible/local-dev",
                "TRACE_METRICS_PATH": str(Path(state_dir) / "trace.json"),
                "HARNESS_STATE_DIR": state_dir,
                "ENABLE_BLACKBOARD": "1",
                "ENABLE_ATMS": "1",
                "ENABLE_NOGOODS": "1",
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
            final, usage, written = asyncio.run(evaluate(f"ws://127.0.0.1:{port}"))
            assert written.get("/app/final.txt", "").strip() == "final answer", written
            assert "Done" in final, final
            assert usage["calls"] == 4, usage
            trace = json.loads((Path(state_dir) / "trace.json").read_text(encoding="utf-8"))
            assert trace["done_gate_bounces"] == 1, trace
            assert trace["finish_verified"] is True, trace
            assert trace["files_tracked"] >= 1, trace
            assert trace["checkpoints"] == 0, trace

            with REQUEST_LOCK:
                requests = list(REQUESTS)
            assert len(requests) == 4, len(requests)
            systems = [request[0] for request in requests]
            assert all(system == systems[0] for system in systems), "system prompt changed"
            assert "blackboard: params=" not in str(systems[0]), systems[0]
            assert "turn: 1" not in str(systems[0]), systems[0]
            tool_contents = [
                str(message.get("content"))
                for request in requests
                for message in request
                if message.get("role") == "tool"
            ]
            assert any("<harness_state>" in content for content in tool_contents)
            assert all(
                "MILESTONE" not in str(system) and "NO DELIVERABLE" not in str(system)
                for system in systems
            )
            failed = False
            print(f"e2e-safeguards: done -- {final!r}; usage={usage}; trace={trace}")
            return 0
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
            if failed:
                output = process.stdout.read() if process.stdout else ""
                print("serve output:", output[-4000:], flush=True)
            server.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
