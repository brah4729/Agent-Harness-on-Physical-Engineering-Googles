"""Local smoke tests for the scaffold.

Run with ``uv run python tests/smoke.py`` after installing dependencies. Covers
the symbolic modules, the telemetry writer, log sanitization, and a real
WebSocket handshake against ``serve.py`` (without calling a model).
"""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import ClassVar

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import harness
from core.atms import mark_stale
from core.blackboard import Blackboard
from core.compaction import checkpoint_message, compact_messages, estimate_tokens
from core.llm import LLMClient
from core.nogoods import NogoodStore
from core.paths import safe_task_id, task_state_path
from core.qualitative_gate import check_value
from core.telemetry import Telemetry
from core.watchdog import Watchdog
from harness import build_system, call_log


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


def test_file_ledger() -> None:
    board = Blackboard(task_id="ledger")
    board.touch_file("/app/spec.pdf", read=True, size=120, turn=1)
    assert board.files["/app/spec.pdf"].status == "inspected"
    assert board.files["/app/spec.pdf"].reads == 1
    board.touch_file("/app/spec.pdf", write=True, size=240, turn=2)
    assert board.files["/app/spec.pdf"].status == "written"
    assert board.files["/app/spec.pdf"].writes == 1
    board.set_deliverable("/app/out.docx", "written", turn=3)
    assert board.files["/app/out.docx"].status == "deliverable"
    board.touch_file("/app/spec.pdf", status="superseded", turn=4)
    board.touch_file("/app/spec.pdf", read=True, turn=5)
    assert board.files["/app/spec.pdf"].status == "superseded"
    board.set_param("flow", 12, unit="L/s", source_file="/app/spec.pdf", revision="B", turn=6)
    assert board.files["/app/spec.pdf"].revision == "B"
    assert "files" in board.slice()
    assert board.files_slice(status="superseded")["/app/spec.pdf"]["status"] == "superseded"


def test_watchdog() -> None:
    watchdog = Watchdog(
        started=0,
        budget_sec=100,
        initial_write_sec=10,
        initial_write_turns=3,
        write_gap_sec=10,
        write_gap_turns=2,
    )
    watchdog.mark_turn()
    watchdog.mark_turn()
    watchdog.mark_turn()
    alerts = watchdog.alerts(now=26, time_left=74)
    assert any("NO DELIVERABLE" in alert for alert in alerts), alerts
    assert any("MILESTONE 25%" in alert for alert in alerts), alerts
    assert not any("MILESTONE 25%" in alert for alert in watchdog.alerts(now=27, time_left=73))

    repeat, count = watchdog.note_bash("false", 1)
    assert not repeat and count == 1
    repeat, count = watchdog.note_bash("false", 1)
    assert repeat and count == 2
    assert any("REPEAT BASH" in alert for alert in watchdog.alerts(now=13, time_left=87))
    repeat, count = watchdog.note_bash("false", 0)
    assert not repeat and count == 0
    assert not any("REPEAT BASH" in alert for alert in watchdog.alerts(now=14, time_left=86))

    for _ in range(3):
        watchdog.note_read("/app/spec.pdf")
    assert any("REPEATED READ" in alert for alert in watchdog.alerts(now=15, time_left=85))
    watchdog.note_write("/app/spec.pdf", now=16)
    assert not any("REPEATED READ" in alert for alert in watchdog.alerts(now=17, time_left=83))


def test_watchdog_nogood_integration(tmp: Path) -> None:
    class FakeToolSession:
        workdir = "/app"

        async def log(self, message: str) -> None:
            _ = message

        async def exec(self, command: str) -> dict[str, object]:
            _ = command
            return {"exit_code": 1, "output": "no", "truncated": False, "timed_out": False}

    ctx = harness.Context(
        blackboard=Blackboard(task_id="watchdog"),
        nogoods=NogoodStore(str(tmp / "watchdog_nogoods.json")),
        telemetry=Telemetry("watchdog", path=str(tmp / "watchdog_trace.json")),
        watchdog=Watchdog(),
        blackboard_path=str(tmp / "watchdog_board.json"),
    )
    old = harness.FLAGS["ENABLE_NOGOODS"]
    harness.FLAGS["ENABLE_NOGOODS"] = True
    try:
        call = {"name": "bash", "arguments": json.dumps({"command": "false"})}
        asyncio.run(harness.run_tool(FakeToolSession(), call, ctx))
        asyncio.run(harness.run_tool(FakeToolSession(), call, ctx))
    finally:
        harness.FLAGS["ENABLE_NOGOODS"] = old
    assert ctx.telemetry.data["repeat_bash_failures"] == 1
    assert any(entry["kind"] == "command_failure" for entry in ctx.nogoods.entries)
    assert any("REPEAT BASH" in alert for alert in ctx.watchdog.alerts())


def test_finish_gate(tmp: Path) -> None:
    class FakeGateSession:
        workdir = "/app"
        present: ClassVar[set[str]] = set()

        def time_left(self) -> float:
            return 1000.0

        async def log(self, message: str) -> None:
            _ = message

        async def exec(self, command: str) -> dict[str, object]:
            if "/app/final.txt" in self.present:
                output = "OK\t/app/final.txt\n"
            else:
                output = "MISSING\t/app/final.txt\n"
            return {"exit_code": 0, "output": output, "truncated": False, "timed_out": False}

    board = Blackboard(task_id="gate")
    board.set_param("a", 1, source_file="/app/spec.pdf", turn=1)
    board.set_param("b", 2, depends_on=["a"], turn=1)
    mark_stale(board.params, "a")
    board.note_clash("beam conflicts with duct")
    board.set_deliverable("/app/final.txt", "written", turn=2)
    ctx = harness.Context(
        blackboard=board,
        nogoods=NogoodStore(str(tmp / "gate_nogoods.json")),
        telemetry=Telemetry("gate", path=str(tmp / "gate_trace.json")),
        watchdog=Watchdog(),
        blackboard_path=str(tmp / "gate_board.json"),
    )
    old = harness.FLAGS["ENABLE_BLACKBOARD"]
    old_atms = harness.FLAGS["ENABLE_ATMS"]
    harness.FLAGS["ENABLE_BLACKBOARD"] = True
    harness.FLAGS["ENABLE_ATMS"] = True
    try:
        deficits = asyncio.run(harness._finish_deficits(FakeGateSession(), ctx))
        assert any("STALE" in item for item in deficits), deficits
        assert any("OPEN clashes" in item for item in deficits), deficits
        assert any("MISSING deliverable" in item for item in deficits), deficits
        assert harness._blackboard_tool(
            ctx, {"action": "resolve", "text": "beam conflicts with duct"}
        ).startswith("resolved")
        harness._blackboard_tool(ctx, {"action": "set", "key": "b", "value": "3"})
        FakeGateSession.present.add("/app/final.txt")
        deficits = asyncio.run(harness._finish_deficits(FakeGateSession(), ctx))
        assert deficits == [], deficits
    finally:
        harness.FLAGS["ENABLE_BLACKBOARD"] = old
        harness.FLAGS["ENABLE_ATMS"] = old_atms


def test_compaction() -> None:
    messages = [
        {"role": "system", "content": "rules"},
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "1"}]},
        {"role": "tool", "tool_call_id": "1", "content": "old " * 1000},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "2"}]},
        {"role": "tool", "tool_call_id": "2", "content": "recent"},
        {"role": "assistant", "content": "summary"},
    ]
    checkpoint = checkpoint_message(4, "flush summary", '{"state": "snapshot"}')
    compacted = compact_messages(messages, checkpoint, keep_turns=1)
    assert compacted[0] == messages[0]
    assert "task" in compacted[1]["content"]
    assert "[CHECKPOINT" in compacted[1]["content"]
    assert compacted[2]["tool_calls"][0]["id"] == "2"
    assert estimate_tokens(compacted) < estimate_tokens(messages)
    assert not any(
        message.get("role") == "tool" and message.get("tool_call_id") not in {"2"}
        for message in compacted
    )


def test_compact_now(tmp: Path) -> None:
    class FakeCompactSession:
        async def log(self, message: str) -> None:
            _ = message

    board = Blackboard(task_id="compact")
    board.set_param("span", 6.0, unit="m", source_file="/app/spec.pdf", revision="B", turn=2)
    ctx = harness.Context(
        blackboard=board,
        nogoods=NogoodStore(str(tmp / "compact_nogoods.json")),
        telemetry=Telemetry("compact", path=str(tmp / "compact_trace.json")),
        watchdog=Watchdog(),
        blackboard_path=str(tmp / "compact_board.json"),
        turn=4,
    )
    messages = [
        {"role": "system", "content": "rules"},
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "1"}]},
        {"role": "tool", "tool_call_id": "1", "content": "old " * 1000},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "2"}]},
        {"role": "tool", "tool_call_id": "2", "content": "recent"},
        {"role": "assistant", "content": "summary"},
    ]
    old_keep = harness.CHECKPOINT_KEEP_TURNS
    harness.CHECKPOINT_KEEP_TURNS = 1
    try:
        compacted = asyncio.run(harness._compact_now(FakeCompactSession(), messages, ctx, "flush"))
    finally:
        harness.CHECKPOINT_KEEP_TURNS = old_keep
    assert compacted
    assert messages[0]["role"] == "system"
    assert "task" in messages[1]["content"]
    assert "[CHECKPOINT" in messages[1]["content"]
    roles = [str(message.get("role")) for message in messages]
    assert all(not (left == right == "user") for left, right in itertools.pairwise(roles)), roles
    assert ctx.checkpoints == 1
    assert ctx.turns_since_checkpoint == 0
    assert (tmp / "compact_board.json").is_file()


def test_cache_marker_skips_transient_tail() -> None:
    client = LLMClient(model="claude-test")
    messages = [
        {"role": "system", "content": "rules"},
        {"role": "user", "content": "task"},
        {"role": "user", "content": "<harness_state>tail</harness_state>"},
    ]
    marked = client.marked(messages, cacheable_count=2)
    assert isinstance(marked[0]["content"], list)
    assert isinstance(marked[1]["content"], list)
    assert marked[2] == messages[2]


def test_static_system_prompt() -> None:
    class FakeSession:
        workdir = "/app"
        mcp_servers: ClassVar[list[dict[str, str]]] = []

    board = Blackboard(task_id="static")
    board.set_param("secret", "must-not-enter-system", turn=1)
    old = harness.FLAGS["ENABLE_BLACKBOARD"]
    harness.FLAGS["ENABLE_BLACKBOARD"] = True
    try:
        prompt = build_system(FakeSession(), "generic")
        prompt_after_update = build_system(FakeSession(), "generic")
    finally:
        harness.FLAGS["ENABLE_BLACKBOARD"] = old
    assert "Shared blackboard" in prompt
    assert "must-not-enter-system" not in prompt
    assert prompt == prompt_after_update


def test_task_state_paths(tmp: Path) -> None:
    assert safe_task_id("a/b c") == "a_b_c"
    path = task_state_path("blackboard", "a/b c")
    assert path.endswith("blackboard-a_b_c.json")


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


def test_state_save_is_best_effort(tmp: Path) -> None:
    directory = tmp / "not-a-file"
    directory.mkdir()
    store = NogoodStore(str(directory))
    entry = store.record("command_failure", "same command failed twice", key="bash:abc")
    assert entry["kind"] == "command_failure"
    assert store.entries
    board = Blackboard(task_id="save")
    assert board.save(str(directory)) is False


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
        test_file_ledger()
        test_watchdog()
        test_watchdog_nogood_integration(tmp)
        test_finish_gate(tmp)
        test_compaction()
        test_compact_now(tmp)
        test_cache_marker_skips_transient_tail()
        test_static_system_prompt()
        test_task_state_paths(tmp)
        test_qualitative_gate()
        test_nogoods(tmp)
        test_state_save_is_best_effort(tmp)
        test_telemetry(tmp)
        test_call_log_hides_content()
        asyncio.run(websocket_handshake(tmp))
    print("smoke: all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
