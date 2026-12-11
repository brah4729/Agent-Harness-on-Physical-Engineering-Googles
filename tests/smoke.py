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

import openai

import harness
from core.atms import mark_stale
from core.blackboard import Blackboard
from core.compaction import checkpoint_message, compact_messages, estimate_tokens
from core.llm import LLMClient, assemble, model_family, retryable, sanitize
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


def test_model_family_and_sanitizer() -> None:
    assert model_family("google-cloud/claude-opus-5-5") == "claude"
    assert model_family("GEMINI-4-ARGON") == "gemini"
    assert model_family("openai-compatible/local-dev") == "base"
    assert model_family("local-dev", "google-cloud/claude-opus-5-5") == "claude"

    claude = sanitize(
        {
            "model": "claude-opus-5-5",
            "temperature": 0.7,
            "top_p": 0.9,
            "top_k": 5,
            "thinking": {"type": "enabled", "budget_tokens": 4096},
            "max_completion_tokens": 5000,
            "messages": [{"role": "user", "content": "hi"}],
        }
    )
    for stripped in ("temperature", "top_p", "top_k", "thinking", "max_completion_tokens"):
        assert stripped not in claude, claude
    assert claude["max_tokens"] == 5000
    # Default max_tokens when unset, and the marker survives.
    defaulted = sanitize({"model": "claude-opus-5-5", "messages": []})
    assert defaulted["max_tokens"] == 32000, defaulted
    marked = sanitize(
        {
            "model": "claude-opus-5-5",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "a", "cache_control": {"type": "ephemeral"}}
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "b", "cache_control": {"type": "ephemeral"}}
                    ],
                },
            ],
        }
    )
    assert marked["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}

    # More than four breakpoints are a 400 on Claude; the extras are dropped.
    many = sanitize(
        {
            "model": "claude-opus-5-5",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": str(i), "cache_control": {"type": "ephemeral"}}
                    ],
                }
                for i in range(7)
            ],
        }
    )
    kept = sum(
        1
        for message in many["messages"]
        for block in message["content"]
        if "cache_control" in block
    )
    assert kept == 4, kept

    gemini = sanitize(
        {
            "model": "gemini-4-argon",
            "thinkingBudget": 8192,
            "extra_body": {"thinkingBudget": 256},
            "max_tokens": 200000,
        }
    )
    assert "thinkingBudget" not in gemini and "extra_body" not in gemini, gemini
    assert gemini["max_tokens"] == 65536, gemini
    under = sanitize({"model": "gemini-4-argon", "max_tokens": 4096})
    assert under["max_tokens"] == 4096, under

    # Other families keep their sampling fields.
    base = sanitize({"model": "local-dev", "temperature": 0.2, "max_tokens": 900})
    assert base["temperature"] == 0.2 and base["max_tokens"] == 900


def test_reasoning_effort_passthrough() -> None:
    messages = [{"role": "user", "content": "hi"}]
    old = os.environ.pop("REASONING_EFFORT", None)
    try:
        quiet = LLMClient(model="local-dev")
        assert "reasoning_effort" not in quiet.payload(messages)
        os.environ["REASONING_EFFORT"] = "low"
        loud = LLMClient(model="local-dev")
        assert loud.payload(messages)["reasoning_effort"] == "low"
        streamed = loud.payload(messages)
        assert streamed["stream"] is True
        assert streamed["stream_options"] == {"include_usage": True}
    finally:
        os.environ.pop("REASONING_EFFORT", None)
        if old is not None:
            os.environ["REASONING_EFFORT"] = old


def test_stream_reassembly() -> None:
    """Streamed deltas rebuild into one ChatCompletion, including tool calls."""
    from openai.types.chat import ChatCompletionChunk

    def chunk(choices: list[dict[str, object]], usage: dict[str, object] | None = None):
        payload: dict[str, object] = {
            "id": "chatcmpl-s",
            "object": "chat.completion.chunk",
            "created": 7,
            "model": "local-dev",
            "choices": choices,
        }
        if usage is not None:
            payload["usage"] = usage
        return ChatCompletionChunk.model_validate(payload)

    def part(delta: dict[str, object], finish: str | None = None) -> dict[str, object]:
        return {"index": 0, "delta": delta, "finish_reason": finish}

    chunks = [
        chunk([part({"role": "assistant", "content": "Hel"})]),
        chunk(
            [
                part(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_a",
                                "type": "function",
                                "function": {"name": "write_fi", "arguments": '{"pa'},
                            }
                        ]
                    }
                )
            ]
        ),
        chunk(
            [
                part(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"name": "le", "arguments": 'th": "/app/x"}'},
                            }
                        ]
                    }
                )
            ]
        ),
        chunk(
            [
                part(
                    {
                        "tool_calls": [
                            {
                                "index": 1,
                                "id": "call_b",
                                "type": "function",
                                "function": {"name": "bash", "arguments": '{"command"'},
                            }
                        ]
                    }
                )
            ]
        ),
        chunk([part({}, "tool_calls")]),
        chunk(
            [],
            {
                "prompt_tokens": 90,
                "completion_tokens": 12,
                "total_tokens": 102,
                "prompt_tokens_details": {"cached_tokens": 40},
            },
        ),
    ]
    reply = assemble(chunks, "local-dev")
    message = reply.choices[0].message
    assert message.content == "Hel", message.content
    assert reply.choices[0].finish_reason == "tool_calls"
    calls = message.model_dump(exclude_none=True)["tool_calls"]
    assert calls[0]["id"] == "call_a"
    assert calls[0]["function"]["name"] == "write_file"
    assert calls[0]["function"]["arguments"] == '{"path": "/app/x"}'
    assert calls[1]["id"] == "call_b"
    assert calls[1]["function"]["name"] == "bash"
    assert calls[1]["function"]["arguments"] == '{"command"'
    assert reply.usage.prompt_tokens_details.cached_tokens == 40
    # A text-only stream is a plain answer.
    plain = assemble([chunk([part({"content": "done"}, "stop")])])
    assert plain.choices[0].message.content == "done"
    assert plain.choices[0].finish_reason == "stop"
    # A stream with no usage chunk still assembles.
    assert assemble([chunk([part({"content": "x"}, "stop")])]).usage is None


def test_bad_request_is_never_retried() -> None:
    assert not retryable(openai.BadRequestError("bad", response=_fake_response(), body=None))
    assert retryable(openai.RateLimitError("slow", response=_fake_response(), body=None))
    assert retryable(openai.InternalServerError("boom", response=_fake_response(), body=None))
    assert not retryable(openai.AuthenticationError("no", response=_fake_response(), body=None))

    calls: list[int] = []

    async def boom(**kwargs: object) -> object:
        calls.append(1)
        raise openai.BadRequestError("invalid", response=_fake_response(), body=None)

    async def run() -> None:
        client = LLMClient(model="local-dev")
        client.client.chat.completions.create = boom  # type: ignore[method-assign]
        try:
            await client.ask([{"role": "user", "content": "hi"}])
        except openai.BadRequestError:
            return
        raise AssertionError("BadRequestError was swallowed")

    asyncio.run(run())
    assert len(calls) == 1, calls


def _fake_response() -> object:
    import httpx2

    return httpx2.Response(400, request=httpx2.Request("POST", "http://127.0.0.1/v1"))


def test_cancellation_closes_stream() -> None:
    class SlowStream:
        def __init__(self) -> None:
            self.closed = False

        def __aiter__(self) -> SlowStream:
            return self

        async def __anext__(self) -> object:
            await asyncio.sleep(30)
            raise StopAsyncIteration

        async def close(self) -> None:
            self.closed = True

    stream = SlowStream()

    async def create(**kwargs: object) -> SlowStream:
        return stream

    async def run() -> None:
        client = LLMClient(model="local-dev")
        client.client.chat.completions.create = create  # type: ignore[method-assign]
        task = asyncio.ensure_future(client.ask([{"role": "user", "content": "hi"}]))
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("ask() swallowed asyncio.CancelledError")
        assert stream.closed, "the in-flight stream was not closed"

    asyncio.run(run())


def test_cancel_keeps_progress_message(tmp: Path) -> None:
    class FakeSession:
        workdir = "/app"
        final_message = ""

        async def log(self, message: str) -> None:
            _ = message

        async def write_file(self, path: str, content: str) -> int:
            return len(content)

    board = Blackboard(task_id="cancel")
    ctx = harness.Context(
        blackboard=board,
        nogoods=NogoodStore(str(tmp / "cancel_nogoods.json")),
        telemetry=Telemetry("cancel", path=str(tmp / "cancel_trace.json")),
        watchdog=Watchdog(),
        blackboard_path=str(tmp / "cancel_board.json"),
    )
    session = FakeSession()
    old = harness.FLAGS["ENABLE_BLACKBOARD"]
    harness.FLAGS["ENABLE_BLACKBOARD"] = False
    try:
        call = {
            "name": "write_file",
            "arguments": json.dumps({"path": "/app/report.md", "content": "x" * 20}),
        }
        asyncio.run(harness.run_tool(session, call, ctx))
        assert "/app/report.md" in session.final_message, session.final_message
        # A checkpoint or a late progress note keeps the saved path visible.
        harness.note_progress(ctx, session)
        assert "report.md" in session.final_message, session.final_message
        assert "1 file(s)" in session.final_message, session.final_message
    finally:
        harness.FLAGS["ENABLE_BLACKBOARD"] = old


def test_blackboard_set_runs_gate(tmp: Path) -> None:
    """blackboard set auto-runs the pint gate when both layers are enabled."""
    board = Blackboard(task_id="autogate")
    ctx = harness.Context(
        blackboard=board,
        nogoods=NogoodStore(str(tmp / "autogate_nogoods.json")),
        telemetry=Telemetry("autogate", path=str(tmp / "autogate_trace.json")),
        watchdog=Watchdog(),
        blackboard_path=str(tmp / "autogate_board.json"),
    )
    flags = dict(harness.FLAGS)
    harness.FLAGS["ENABLE_BLACKBOARD"] = True
    harness.FLAGS["ENABLE_QUAL_GATE"] = True
    try:
        # A dimensionally wrong value is kept but flagged, without a nogood.
        out = harness._blackboard_tool(
            ctx, {"action": "set", "key": "span", "value": "350 kPa", "unit": "m"}
        )
        assert out.startswith("set span = 350 kPa"), out
        assert "GATE WARNING" in out and "expected m" in out, out
        assert ctx.telemetry.data["qualitative_gate_catches"] == 1
        assert ctx.nogoods.entries == [], ctx.nogoods.entries
        span = board.get_param("span")
        assert span is not None and span.value == "350 kPa"

        # An absurd magnitude is also caught.
        out = harness._blackboard_tool(
            ctx, {"action": "set", "key": "stress", "value": "1e300", "unit": "Pa"}
        )
        assert "GATE WARNING" in out and "plausible maximum" in out, out
        assert ctx.telemetry.data["qualitative_gate_catches"] == 2

        # A valid value passes quietly.
        out = harness._blackboard_tool(
            ctx, {"action": "set", "key": "head", "value": "350", "unit": "kPa"}
        )
        assert out.startswith("set head = 350") and "gate ok" in out, out
        assert ctx.telemetry.data["qualitative_gate_catches"] == 2

        # Non-quantity parameters are never checked.
        out = harness._blackboard_tool(ctx, {"action": "set", "key": "rebar", "value": "H16"})
        assert "GATE" not in out and "gate ok" not in out, out

        # The standalone check_value tool still works with the blackboard off.
        harness.FLAGS["ENABLE_BLACKBOARD"] = False
        before = ctx.telemetry.data["qualitative_gate_catches"]
        flagged = json.loads(
            harness._gate_tool(ctx, {"value": "-5 kPa", "expected_unit": "kPa", "min_value": 0})
        )
        assert flagged["ok"] is False
        assert ctx.telemetry.data["qualitative_gate_catches"] == before + 1
        assert ctx.nogoods.entries == []
        # Other actions are unaffected by the automatic gate.
        harness.FLAGS["ENABLE_BLACKBOARD"] = True
        assert harness._blackboard_tool(ctx, {"action": "clash", "text": "x"}).startswith(
            "recorded clash"
        )
        assert ctx.telemetry.data["qualitative_gate_catches"] == before + 1
    finally:
        harness.FLAGS.clear()
        harness.FLAGS.update(flags)


def test_mcp_namespace_index(tmp: Path) -> None:
    """A 300-tool, >500 KB catalog must stay compact in a queryless listing."""
    groups = {
        "cad": 60,
        "excel": 55,
        "email": 40,
        "doc": 40,
        "ifc": 35,
        "bim": 35,
        "schedule": 35,
    }
    tools = []
    for prefix, count in groups.items():
        for index in range(count):
            tools.append(
                {
                    "name": f"{prefix}_op_{index:03d}",
                    "description": (
                        f"{prefix} operation {index} for the project. "
                        + "Long catalog filler text. " * 40
                    ),
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            f"arg_{n}": {"type": "string", "description": "detail " * 20}
                            for n in range(8)
                        },
                    },
                }
            )
    catalog_bytes = len(json.dumps({"tools": tools}))
    assert len(tools) == 300 and catalog_bytes > 500_000, (len(tools), catalog_bytes)

    class FakeClient:
        async def list_tools(self) -> list[dict[str, object]]:
            return tools

        async def call_tool(self, name: str, arguments: dict[str, object]) -> dict[str, object]:
            return {"content": [{"type": "text", "text": name}]}

    class FakeSession:
        workdir = "/app"
        mcp_servers: ClassVar[list[dict[str, str]]] = [
            {"name": "apps", "url": "http://127.0.0.1:8000/mcp/"}
        ]

        async def log(self, message: str) -> None:
            _ = message

    ctx = harness.Context(
        blackboard=Blackboard(task_id="catalog"),
        nogoods=NogoodStore(str(tmp / "catalog_nogoods.json")),
        telemetry=Telemetry("catalog", path=str(tmp / "catalog_trace.json")),
        watchdog=Watchdog(),
        mcp_clients={"apps": FakeClient()},
        mcp_ready={"apps"},
    )
    session = FakeSession()

    listing = json.loads(asyncio.run(harness._mcp_list(session, ctx, {})))
    assert listing["total"] == 300, listing["total"]
    assert len(listing["tools"]) == 5, listing["tools"]
    assert "namespaces" in listing, listing
    assert "cad (60)" in listing["namespaces"], listing["namespaces"]
    assert "excel (55)" in listing["namespaces"], listing["namespaces"]
    assert 'query="<prefix>"' in listing["hint"], listing["hint"]
    assert len(json.dumps(listing)) < 4000, len(json.dumps(listing))

    filtered = json.loads(asyncio.run(harness._mcp_list(session, ctx, {"query": "cad_"})))
    assert filtered["matched"] == 60, filtered["matched"]
    assert len(filtered["tools"]) == 5
    assert all(item["name"].startswith("cad_") for item in filtered["tools"])
    assert all("input_schema" in item for item in filtered["tools"])

    exact = json.loads(asyncio.run(harness._mcp_list(session, ctx, {"query": "excel_op_014"})))
    assert exact["matched"] == 1, exact["matched"]
    assert exact["tools"][0]["name"] == "excel_op_014"
    assert exact["tools"][0]["input_schema"]["type"] == "object"


def test_collect_metrics(tmp: Path) -> None:
    """The offline collector scans logs, dedupes, and writes JSON + CSV."""
    sys.path.insert(0, str(ROOT / "scripts"))
    import collect_metrics

    logs = tmp / "logs"
    (logs / "nested").mkdir(parents=True)
    first = {
        "task_id": "t-1",
        "discipline": "mechanical",
        "model_api": "google-cloud/test",
        "score": None,
        "runtime_sec": 120.0,
        "tokens_in": 1000,
        "tokens_out": 200,
        "cache_read_tokens": 500,
        "est_cost_usd": 0.01,
        "failure_tag": "ok",
        "finish_verified": True,
    }
    second = dict(
        first,
        task_id="t-2",
        runtime_sec=60.0,
        tokens_in=2000,
        tokens_out=400,
        cache_read_tokens=0,
        est_cost_usd=0.02,
        failure_tag="timeout",
    )
    third = dict(
        first,
        task_id="t-3",
        runtime_sec=180.0,
        tokens_in=0,
        tokens_out=0,
        cache_read_tokens=0,
        est_cost_usd=0.0,
        failure_tag="ValueError",
    )
    stale = dict(first, runtime_sec=999.0)  # superseded by a later line in the same file

    (logs / "run_a.log").write_text(
        "\n".join(
            [
                "some output",
                "TRACE_METRICS " + json.dumps(first, sort_keys=True),
                "TRACE_METRICS " + json.dumps(stale, sort_keys=True),
                "TRACE_METRICS {not json}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (logs / "nested" / "run_b.log").write_text(
        "TRACE_METRICS " + json.dumps(second, sort_keys=True) + "\n"
        "TRACE_METRICS " + json.dumps(third, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    # Non-log files are skipped entirely.
    (logs / "notes.md").write_text("TRACE_METRICS " + json.dumps(first) + "\n", encoding="utf-8")

    records, skipped = collect_metrics.read_records([str(logs)])
    rows, dropped = collect_metrics.dedupe(records)
    assert len(records) == 4, [record["task_id"] for record in records]
    assert len(rows) == 3 and dropped == 1, (len(rows), dropped)
    assert len(skipped) == 1, skipped

    summary = collect_metrics.summarize(rows)
    assert summary["tasks"] == 3
    assert summary["total_tokens"] == 3600
    assert summary["cache_read_tokens"] == 500
    assert summary["total_est_cost_usd"] == 0.03
    # Last line wins for a repeated (task_id, run_id): 999.0 replaces 120.0.
    kept_first = next(row for row in rows if row["task_id"] == "t-1")
    assert kept_first["runtime_sec"] == 999.0, kept_first
    assert summary["mean_runtime_sec"] == round((999.0 + 60.0 + 180.0) / 3, 3)
    assert summary["failure_tags"] == {"ValueError": 1, "ok": 1, "timeout": 1}
    assert 0.0 < summary["cache_hit_ratio"] < 1.0

    json_out, csv_out = tmp / "out" / "metrics.json", tmp / "out" / "metrics.csv"
    import contextlib
    import io

    quiet = io.StringIO()
    with contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
        code = collect_metrics.main(
            [str(logs), "--json-out", str(json_out), "--csv-out", str(csv_out)]
        )
    assert code == 0, code
    assert "tasks: 3" in quiet.getvalue(), quiet.getvalue()
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert payload["summary"]["tasks"] == 3
    assert [row["task_id"] for row in payload["tasks"]] == ["t-1", "t-2", "t-3"]
    assert set(payload["tasks"][0]) == set(collect_metrics.COLUMNS)

    import csv

    with csv_out.open(encoding="utf-8", newline="") as handle:
        table = list(csv.DictReader(handle))
    assert [row["task_id"] for row in table] == ["t-1", "t-2", "t-3"]
    assert table[0]["discipline"] == "mechanical"
    assert table[1]["failure_tag"] == "timeout"
    # A scan with no matches is reported, not crashed.
    empty = tmp / "empty"
    empty.mkdir()
    with contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
        assert collect_metrics.main([str(empty)]) == 1

    sys.path.remove(str(ROOT / "scripts"))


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
        test_model_family_and_sanitizer()
        test_reasoning_effort_passthrough()
        test_stream_reassembly()
        test_bad_request_is_never_retried()
        test_cancellation_closes_stream()
        test_cancel_keeps_progress_message(tmp)
        test_blackboard_set_runs_gate(tmp)
        test_mcp_namespace_index(tmp)
        test_collect_metrics(tmp)
        asyncio.run(websocket_handshake(tmp))
    print("smoke: all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
