"""End-to-end test against a real local model served by Ollama.

Unlike ``tests/e2e_fake_model.py`` (scripted HTTP replies), this drives the real
harness with a real LLM, so it exercises streaming, tool-call reassembly, the
state snapshots, and the finish path against genuine model output.

It needs an Ollama daemon with a tool-capable model. Point ``OLLAMA_BASE_URL`` at
the daemon's OpenAI-compatible root (default ``http://127.0.0.1:11434/v1``) and
pick a model with ``OLLAMA_MODEL`` (default ``lfm3:1.7b``).

    python tests/e2e_local_model.py

The task is small and matched to what a 1-2B model can do: write one file, then
stop. A larger model will do better; the point is to prove the plumbing works
against a real model, not to measure quality.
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
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE_URL = os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1").rstrip("/")
MODEL = os.environ.get("OLLAMA_MODEL", "lfm3:1.7b")
TIMEOUT = float(os.environ.get("E2E_MODEL_TIMEOUT", "180"))


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def require_model() -> None:
    """Fail early with a clear message when the daemon or model is missing."""
    try:
        with urllib.request.urlopen(f"{BASE_URL}/models", timeout=5) as response:
            payload = json.loads(response.read() or b"{}")
    except OSError as exc:
        raise SystemExit(f"cannot reach an Ollama daemon at {BASE_URL}: {exc}") from exc
    names = {item.get("id") for item in payload.get("data") or []}
    if MODEL not in names:
        raise SystemExit(f"model {MODEL!r} is not available at {BASE_URL}; have: {sorted(names)}")


async def play_evaluator(ws_url: str) -> tuple[str, dict[str, int], dict[str, str]]:
    """Play the evaluator: send the task, answer container requests, read done."""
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
    written: dict[str, str] = {}
    files: dict[str, str] = {}
    final = ""
    async with connection:
        await connection.send(
            json.dumps(
                {
                    "type": "task",
                    "protocol": 1,
                    "session": "e2e-local",
                    "instruction": (
                        "Create the file /app/thread.txt whose entire content is the "
                        "single line OPEN-1234. Use write_file. Then reply done."
                    ),
                    "workdir": "/app",
                    "limits": {
                        "agent_timeout_sec": 1800,
                        "exec_timeout_sec": 120,
                        "max_output_bytes": 100000,
                        "max_write_bytes": 10000000,
                    },
                    "mcp_servers": [],
                }
            )
        )
        while True:
            message = json.loads(await asyncio.wait_for(connection.recv(), TIMEOUT))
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
                files[path] = data.decode("utf-8", "replace")
                written[path] = files[path]
                reply = {"type": "result", "id": request_id, "ok": True, "size": len(data)}
            elif kind == "read_file":
                path = message.get("path", "")
                data = files.get(path, "").encode()
                reply = {
                    "type": "result",
                    "id": request_id,
                    "ok": path in files,
                    "content_b64": base64.b64encode(data).decode(),
                    "size": len(data),
                    "truncated": False,
                }
            elif kind == "exec":
                command = message.get("command", "")
                sandbox = str(Path(tempfile.gettempdir()) / "harness_e2e_local_app")
                real = command.replace("/app", sandbox)
                completed = await asyncio.create_subprocess_shell(
                    real,
                    cwd=sandbox,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                out, _ = await asyncio.wait_for(
                    completed.communicate(), timeout=message.get("timeout_sec", 60)
                )
                reply = {
                    "type": "result",
                    "id": request_id,
                    "exit_code": completed.returncode,
                    "output": (out or b"").decode("utf-8", "replace"),
                    "truncated": False,
                    "timed_out": False,
                }
            else:
                reply = {"type": "result", "id": request_id, "ok": False, "error": "unsupported"}
            await connection.send(json.dumps(reply))
    return final, usage, files


def main() -> int:
    require_model()
    sandbox = Path(tempfile.gettempdir()) / "harness_e2e_local_app"
    sandbox.mkdir(parents=True, exist_ok=True)
    for stale in sandbox.glob("thread.txt"):
        stale.unlink(missing_ok=True)
    port = free_port()
    env = dict(os.environ)
    env.update(
        {
            "PORT": str(port),
            "MODEL_BASE_URL": BASE_URL,
            "MODEL_API_KEY": "ollama",
            "MODEL_NAME": MODEL,
            "MODEL_API": f"openai-compatible/{MODEL}",
            "TRACE_METRICS_PATH": str(Path(tempfile.gettempdir()) / "harness_local_trace.json"),
            "LOG_LEVEL": "info",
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
        final, usage, files = asyncio.run(play_evaluator(f"ws://127.0.0.1:{port}"))
        trace_path = Path(env["TRACE_METRICS_PATH"])
        trace = json.loads(trace_path.read_text(encoding="utf-8")) if trace_path.exists() else {}
        trace_path.unlink(missing_ok=True)

        created = "/app/thread.txt" in files
        body = files.get("/app/thread.txt", "").strip()
        on_disk = sandbox / "thread.txt"
        if not body and on_disk.exists():
            body = on_disk.read_text(encoding="utf-8", errors="replace").strip()
            created = True
        print(f"model        : {MODEL} via {BASE_URL}")
        print(f"done         : {final!r}")
        print(f"usage        : {usage}")
        print(f"files        : {sorted(files)}")
        print(f"thread.txt   : {body!r}")
        print(f"trace        : {json.dumps(trace, sort_keys=True)}")

        if not created:
            print("FAIL: the model never wrote /app/thread.txt", file=sys.stderr)
            return 1
        if "OPEN-1234" not in body:
            print(f"FAIL: wrong content in /app/thread.txt: {body!r}", file=sys.stderr)
            return 1
        if usage["calls"] == 0:
            print("FAIL: no model calls were reported", file=sys.stderr)
            return 1
        print("e2e-local: OK -- real model wrote the file and the harness finished")
        failed = False
        return 0
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
        if failed and process.stdout:
            print("serve output:", process.stdout.read()[-3000:], flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
