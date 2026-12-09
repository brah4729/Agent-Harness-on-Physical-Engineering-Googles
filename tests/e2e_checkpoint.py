"""End-to-end check of scheduled history compaction.

The fake model makes six short tool turns, then answers the checkpoint flush,
then finishes after the compacted transcript. Run with:

    uv run python tests/e2e_checkpoint.py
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

ROOT = Path(__file__).resolve().parents[1]
REQUESTS: list[list[dict]] = []
REQUEST_LOCK = threading.Lock()
TOOL_TURNS = 6


class FakeModel(BaseHTTPRequestHandler):
    """Tool turns, one checkpoint flush, then a final answer."""

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        messages = body.get("messages", [])
        with REQUEST_LOCK:
            REQUESTS.append(messages)
        tool_turns = sum(
            1
            for message in messages
            if message.get("role") == "assistant" and message.get("tool_calls")
        )
        user_text = "\n".join(
            str(message.get("content") or "")
            for message in messages
            if message.get("role") == "user"
        )
        last_user = next(
            (
                str(message.get("content") or "")
                for message in reversed(messages)
                if message.get("role") == "user"
            ),
            "",
        )
        if "CHECKPOINT:" in last_user:
            message = {"role": "assistant", "content": "Flushed state summary."}
            finish = "stop"
        elif "[CHECKPOINT " in user_text:
            message = {"role": "assistant", "content": "Finished after compaction."}
            finish = "stop"
        elif tool_turns < TOOL_TURNS:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"call_{tool_turns}",
                        "type": "function",
                        "function": {
                            "name": "bash",
                            "arguments": json.dumps({"command": f"echo step {tool_turns}"}),
                        },
                    }
                ],
            }
            finish = "tool_calls"
        else:
            message = {"role": "assistant", "content": "Finished without compaction."}
            finish = "stop"
        reply = {
            "id": "chatcmpl-checkpoint",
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


async def evaluate(ws_url: str) -> tuple[str, dict[str, int]]:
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
    async with connection:
        await connection.send(
            json.dumps(
                {
                    "type": "task",
                    "protocol": 1,
                    "session": "checkpoint",
                    "instruction": "Run several short commands, then summarize.",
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
            if kind == "exec":
                reply = {
                    "type": "result",
                    "id": request_id,
                    "exit_code": 0,
                    "output": "ok\n",
                    "truncated": False,
                    "timed_out": False,
                }
            elif kind == "read_file":
                data = b""
                reply = {
                    "type": "result",
                    "id": request_id,
                    "ok": True,
                    "content_b64": base64.b64encode(data).decode(),
                    "size": 0,
                    "truncated": False,
                }
            else:
                reply = {"type": "result", "id": request_id, "ok": False, "error": "unsupported"}
            await connection.send(json.dumps(reply))
    return final, usage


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
                "CHECKPOINT_TURNS": "6",
                "CHECKPOINT_MIN_TURNS": "6",
                "CHECKPOINT_KEEP_TURNS": "2",
                "CHECKPOINT_FLUSH_CALLS": "1",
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
            final, usage = asyncio.run(evaluate(f"ws://127.0.0.1:{port}"))
            assert final == "Finished after compaction.", final
            assert usage["calls"] == 8, usage
            trace = json.loads((Path(state_dir) / "trace.json").read_text(encoding="utf-8"))
            assert trace["checkpoints"] == 1, trace
            assert trace["checkpoint_tokens_saved"] > 0, trace
            assert trace["failure_tag"] == "ok", trace
            with REQUEST_LOCK:
                requests = list(REQUESTS)
            assert len(requests) == 8, len(requests)
            assert any(
                "[CHECKPOINT " in str(message.get("content"))
                for message in requests[-1]
                if message.get("role") == "user"
            ), "compacted checkpoint missing from final request"
            assert (
                sum(
                    1
                    for message in requests[-1]
                    if message.get("role") == "assistant" and message.get("tool_calls")
                )
                == 2
            ), "compaction kept the wrong number of tool turns"
            failed = False
            print(f"e2e-checkpoint: done -- {final!r}; usage={usage}; trace={trace}")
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
