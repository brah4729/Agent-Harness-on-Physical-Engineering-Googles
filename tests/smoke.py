"""Local smoke tests for the scaffold.

Run with ``uv run python tests/smoke.py`` after installing dependencies. Covers
the symbolic modules, the telemetry writer, log sanitization, and a real
WebSocket handshake against ``serve.py`` (without calling a model).
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.atms import mark_stale
from core.blackboard import Blackboard
from core.nogoods import NogoodStore
from core.qualitative_gate import check_value
from core.telemetry import Telemetry
from harness import call_log


def test_blackboard_and_atms() -> None:
    board = Blackboard(task_id="smoke")
    board.set_param("span", 6.0, unit="m", source_file="revA.pdf", revision="A")
    board.set_param(
        "moment",
        120,
        unit="kN*m",
        source_file="calc.xlsx",
        revision="A",
        depends_on=["span"],
    )
    board.set_param(
        "rebar",
        "H16",
        source_file="calc.xlsx",
        revision="A",
        depends_on=["moment"],
    )
    assert board.get_param("span").value == 6.0
    marked = mark_stale(board.params, "span")
    assert marked == ["moment", "rebar"], marked
    assert board.get_param("rebar").stale is True
    assert "params" in board.slice()


def test_qualitative_gate() -> None:
    converted = check_value("350 kPa", "psi")
    assert converted.ok, converted.message
    assert abs(float(converted.value) - 50.763) < 0.1, converted

    negative = check_value("-5 kPa", "kPa", min_value=0)
    assert not negative.ok

    mismatch = check_value("350 kPa", "m")
    assert not mismatch.ok and "expected m" in mismatch.message

    absurd = check_value("1e300 Pa", "Pa")
    assert not absurd.ok


def test_nogoods(tmp: Path) -> None:
    store = NogoodStore(str(tmp / "nogoods.json"))
    store.record("ifc_clash", "beam B12 intersects duct D4", key="B12")
    try:
        store.record("self_reflection", "maybe the load is wrong")
    except ValueError:
        pass
    else:
        raise AssertionError("a fuzzy nogood was accepted")
    rendered = store.render()
    assert "ifc_clash" in rendered and "B12" in rendered


def test_telemetry(tmp: Path) -> None:
    path = tmp / "trace_metrics.json"
    telemetry = Telemetry("task-1", "mechanical", "google-cloud/test", path=str(path))
    telemetry.bump("qualitative_gate_catches")
    telemetry.fill(tokens_in=1200, tokens_out=300, est_cost_usd=0.01)
    data = telemetry.finish("ok")
    assert path.is_file()
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["qualitative_gate_catches"] == 1
    assert stored["tokens_in"] == 1200
    assert stored["failure_tag"] == "ok"
    assert data["runtime_sec"] >= 0


def test_call_log_hides_content() -> None:
    call = {
        "function": {
            "name": "write_file",
            "arguments": json.dumps({"path": "/app/report.md", "content": "secret task content"}),
        }
    }
    logged = call_log(call)
    assert "/app/report.md" in logged and "secret task content" not in logged
    assert call_log({"function": {"name": "bash", "arguments": "{}"}}) == "bash"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def websocket_handshake(tmp: Path) -> None:
    import websockets

    port = free_port()
    env = dict(os.environ)
    env.update(
        {
            "PORT": str(port),
            "TRACE_METRICS_PATH": str(tmp / "ws_trace.json"),
            "MODEL_NAME": "local-dev",
        }
    )
    process = subprocess.Popen(  # noqa: ASYNC220 -- test-only subprocess
        [sys.executable, str(ROOT / "serve.py")],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    deadline = time.time() + 20
    connection = None
    try:
        while time.time() < deadline:
            try:
                connection = await websockets.connect(f"ws://127.0.0.1:{port}", open_timeout=1)
                break
            except OSError:
                await asyncio.sleep(0.1)
        if connection is None:
            raise AssertionError("serve.py did not start listening in time")
        await connection.send(json.dumps({"type": "bogus"}))
        reply = json.loads(await asyncio.wait_for(connection.recv(), 5))
        assert reply.get("type") == "error", reply
        assert "task message" in reply.get("message", ""), reply
    finally:
        if connection is not None:
            await connection.close()
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
        output = process.stdout.read() if process.stdout else ""
        if process.returncode not in (0, 1) and "error" in output.lower():
            print(output)


def main() -> int:
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        test_blackboard_and_atms()
        test_qualitative_gate()
        test_nogoods(tmp)
        test_telemetry(tmp)
        test_call_log_hides_content()
        asyncio.run(websocket_handshake(tmp))
    print("smoke: all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
