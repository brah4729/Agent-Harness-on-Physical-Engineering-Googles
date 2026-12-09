"""Main control loop for the PLE symbolic blackboard harness.

One task = one ``taskbridge.Session``. The loop gives the model three container
tools (bash, read/write files) plus, when enabled by ablation flags, a shared
blackboard and a deterministic unit gate. The final model answer becomes the
``done`` message the grader reads.

Ablation flags (all default to the baseline, i.e. disabled):
    ENABLE_BLACKBOARD, ENABLE_QUAL_GATE, ENABLE_ATMS, ENABLE_NOGOODS, ENABLE_CBR

The symbolic modules are deliberately small and deterministic; see
``Agents/AGENTS.md`` for the architecture and ``Agents/CONTEXT.md`` for the
current implementation status.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import openai
import taskbridge

from core import atms
from core.blackboard import Blackboard
from core.llm import LLMClient
from core.nogoods import NogoodStore
from core.qualitative_gate import check_value
from core.telemetry import Telemetry

FLAG_NAMES = (
    "ENABLE_BLACKBOARD",
    "ENABLE_QUAL_GATE",
    "ENABLE_ATMS",
    "ENABLE_NOGOODS",
    "ENABLE_CBR",
)


def env_flag(name: str, default: bool = False) -> bool:
    """Read a boolean environment flag (``1/true/yes/on``)."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


FLAGS = {name: env_flag(name) for name in FLAG_NAMES}

WRAP_UP_SEC = 240  # ask for the summary this long before the time limit
WRAP_UP = {
    "role": "user",
    "content": "Time is almost up. Stop and reply with your summary.",
}
RESULT_CHARS = 20_000  # a longer tool result loses its middle
RETRY_WAITS = (5, 15, 30, 60, 120)
CONTEXT_FULL = re.compile(
    r"context.?(length|window)|prompt is too long|maximum prompt length"
    r"|exceed[^.]{0,40}(token|context)",
    re.I,
)
CUT_KEEP = 1000  # characters a tool result keeps once the context is full
MAX_NUDGES = 3  # empty or cut-off replies get a "continue" before we stop

PLAYBOOKS = Path(__file__).resolve().parent / "playbooks"

BASE_SYSTEM = """You are an expert engineer working on a task in a Linux container with no internet access. Your tools \
act inside it, and bash starts in {workdir}. Read the task and the files it points to before you start. Compute with \
code, not by hand. Write each deliverable exactly where and in the format the task asks, then open it again to check \
it. When you are done, reply without calling a tool: a short summary of each deliverable, where it is, and the key \
results."""

DISCIPLINE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "mechanical": (
        "mechanical",
        "hvac",
        "ashrae",
        "pump",
        "fan",
        "duct",
        "piping",
        "pipe",
        "pressure drop",
        "flow rate",
        "chiller",
        "boiler",
        "cooling",
        "compressor",
        "valve",
        "tank",
        "mep",
    ),
    "electrical": (
        "electrical",
        "voltage",
        "breaker",
        "cable",
        "transformer",
        "panelboard",
        "panel schedule",
        "circuit",
        "ampacity",
        "nec",
        "grounding",
        "short circuit",
        "switchgear",
        "ups",
        "conduit",
    ),
    "civil": (
        "civil",
        "site plan",
        "grading",
        "drainage",
        "stormwater",
        "foundation",
        "settlement",
        "bearing capacity",
        "retaining wall",
        "earthwork",
        "erosion",
        "pavement",
        "utility",
        "excavation",
    ),
    "structural": (
        "structural",
        "beam",
        "column",
        "seismic",
        "wind load",
        "load combination",
        "steel",
        "concrete",
        "rebar",
        "connection",
        "drift",
        "asce",
        "moment",
        "shear",
        "joist",
        "foundation design",
    ),
}


def detect_discipline(text: str) -> str:
    """Cheap deterministic discipline tag used to select a CBR playbook."""
    low = text.lower()
    scores = {
        name: sum(low.count(keyword) for keyword in keywords)
        for name, keywords in DISCIPLINE_KEYWORDS.items()
    }
    best = max(scores, key=scores.get)
    return best if scores[best] > 0 else "generic"


def load_playbook(discipline: str) -> str:
    """Load the advisory checklist for ``discipline`` (generic fallback)."""
    path = PLAYBOOKS / f"{discipline}.md"
    if not path.is_file():
        path = PLAYBOOKS / "generic.md"
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


@dataclass
class Context:
    """Mutable state shared by the tools during one task."""

    blackboard: Blackboard
    nogoods: NogoodStore
    telemetry: Telemetry
    stale_invalidations: int = 0


def tool(
    name: str,
    description: str,
    properties: dict[str, str],
    required: list[str] | None = None,
) -> dict[str, Any]:
    """Build an OpenAI function-tool definition."""
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {
                    key: {"type": value} for key, value in properties.items()
                },
                "required": required if required is not None else list(properties),
            },
        },
    }


BASE_TOOLS = [
    tool(
        "bash",
        "Run a bash command (120 s limit) and return its exit code and output.",
        {"command": "string"},
    ),
    tool("read_file", "Read a text file.", {"path": "string"}),
    tool(
        "write_file",
        "Create or overwrite a file; parent folders are created.",
        {"path": "string", "content": "string"},
    ),
]


def build_tools() -> list[dict[str, Any]]:
    """Return the base tools plus any tools unlocked by ablation flags."""
    tools = list(BASE_TOOLS)
    if FLAGS["ENABLE_BLACKBOARD"]:
        tools.append(
            tool(
                "blackboard",
                "Read or update the shared blackboard. action=set records a verified "
                "parameter with source_file/revision/depends_on; get/list return the "
                "compact slice; clash records an open conflict; deliverable records a "
                "written file; invalidate marks downstream dependents stale.",
                {
                    "action": "string",
                    "key": "string",
                    "value": "string",
                    "unit": "string",
                    "source_file": "string",
                    "revision": "string",
                    "depends_on": "string",
                    "text": "string",
                    "status": "string",
                },
                required=["action"],
            )
        )
    if FLAGS["ENABLE_QUAL_GATE"]:
        tools.append(
            tool(
                "check_value",
                "Deterministically check a value's units and plausible magnitude "
                "with pint before you use it in a deliverable.",
                {
                    "value": "string",
                    "expected_unit": "string",
                    "min_value": "number",
                    "max_value": "number",
                },
                required=["value"],
            )
        )
    return tools


def build_system(
    session: Any,
    discipline: str,
    blackboard: Blackboard,
    nogoods: NogoodStore,
) -> str:
    """Compose the system prompt from the base rules and enabled layers."""
    parts = [BASE_SYSTEM.format(workdir=session.workdir)]
    if FLAGS["ENABLE_CBR"]:
        playbook = load_playbook(discipline)
        if playbook:
            parts.append(
                "## Advisory playbook -- "
                f"{discipline}\n"
                "These are standard checks, not a rigid plan. Project-specific "
                "emails, RFIs, and drawings override them.\n\n" + playbook
            )
    if FLAGS["ENABLE_BLACKBOARD"]:
        parts.append(
            "## Shared blackboard\n"
            "Record every verified numeric parameter with the blackboard tool, "
            "including its source file, revision, and depends_on keys. Read the "
            "slice before writing a deliverable; prefer fresh parameters over "
            "stale or superseded ones.\n\n"
            + json.dumps(blackboard.slice(), indent=2, default=str)
        )
    if FLAGS["ENABLE_ATMS"]:
        parts.append(
            "## Provenance\n"
            "When a newer file revision or email replaces a premise, use "
            "blackboard action=invalidate on the changed key. Downstream "
            "parameters are marked stale by dependency walk; recompute them "
            "from the new source before using them."
        )
    if FLAGS["ENABLE_NOGOODS"]:
        rendered = nogoods.render()
        if rendered:
            parts.append("## Nogoods\n" + rendered)
    return "\n\n".join(parts)


def _coerce(raw: Any) -> Any:
    """Interpret a tool string as JSON when possible, else keep the string."""
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _blackboard_tool(ctx: Context, args: dict[str, Any]) -> str:
    """Execute one blackboard tool action."""
    action = str(args.get("action") or "").strip().lower()
    board = ctx.blackboard
    if action == "set":
        key = str(args.get("key") or "").strip()
        if not key:
            return "error: action=set requires key"
        depends_on = [
            item.strip()
            for item in str(args.get("depends_on") or "").split(",")
            if item.strip()
        ]
        previous = board.get_param(key)
        board.set_param(
            key,
            _coerce(args.get("value")),
            unit=args.get("unit"),
            source_file=args.get("source_file"),
            revision=args.get("revision"),
            depends_on=depends_on,
        )
        stale: list[str] = []
        if FLAGS["ENABLE_ATMS"] and previous is not None:
            changed = (
                previous.revision != args.get("revision")
                or previous.source_file != args.get("source_file")
            )
            if changed:
                stale = atms.mark_stale(board.params, key)
                ctx.stale_invalidations += len(stale)
        suffix = f"; stale: {', '.join(stale)}" if stale else ""
        return f"set {key} = {board.get_param(key).value}{suffix}"
    if action == "get":
        key = str(args.get("key") or "").strip()
        if key:
            param = board.get_param(key)
            if param is None:
                return f"error: no parameter named {key}"
            return json.dumps(param.model_dump(), default=str)
        return json.dumps(board.slice(), indent=2, default=str)
    if action in ("list", ""):
        return json.dumps(board.slice(), indent=2, default=str)
    if action == "clash":
        text = str(args.get("text") or "").strip()
        if not text:
            return "error: action=clash requires text"
        board.note_clash(text)
        return f"recorded clash: {text}"
    if action == "deliverable":
        path = str(args.get("key") or "").strip()
        if not path:
            return "error: action=deliverable requires key (the file path)"
        board.set_deliverable(path, str(args.get("status") or "written"))
        return f"deliverable {path}: {board.deliverables[path]}"
    if action == "invalidate":
        key = str(args.get("key") or "").strip()
        if not key:
            return "error: action=invalidate requires key"
        marked = atms.mark_stale(board.params, key)
        ctx.stale_invalidations += len(marked)
        return f"stale: {', '.join(marked)}" if marked else "no dependents"
    return f"error: unknown blackboard action {action!r}"


def _gate_tool(ctx: Context, args: dict[str, Any]) -> str:
    """Execute one deterministic unit/plausibility check."""
    result = check_value(
        args.get("value"),
        args.get("expected_unit"),
        min_value=args.get("min_value"),
        max_value=args.get("max_value"),
        name=str(args.get("name") or "value"),
    )
    if not result.ok:
        ctx.telemetry.bump("qualitative_gate_catches")
    return json.dumps(result.as_dict())


def clip(text: str, ctx: Context) -> str:
    """Trim a long tool result in the middle and count a blackboard prune."""
    if len(text) <= RESULT_CHARS:
        return text
    if FLAGS["ENABLE_BLACKBOARD"]:
        ctx.telemetry.bump("blackboard_prunes")
    half = RESULT_CHARS // 2
    return (
        f"{text[:half]}\n[... {len(text) - RESULT_CHARS} characters cut"
        f" ...]\n{text[-half:]}"
    )


async def run_tool(session: Any, fn: dict[str, Any], ctx: Context) -> str:
    """Execute one model tool call in the task container."""
    name = fn["name"]
    try:
        args = json.loads(fn["arguments"] or "{}")
        if not isinstance(args, dict):
            raise TypeError("not a JSON object")
        fn["arguments"] = json.dumps(args, allow_nan=False)
    except (TypeError, ValueError) as exc:
        fn["arguments"] = "{}"
        return (
            f"error: the arguments are not a JSON object ({exc}); send the call"
            " again"
        )
    try:
        if name == "bash":
            result = await session.exec(args["command"])
            return clip(f"exit code {result['exit_code']}\n{result['output']}", ctx)
        if name == "read_file":
            return clip(
                (await session.read_file(args["path"])).decode("utf-8", "replace"),
                ctx,
            )
        if name == "write_file":
            return (
                f"wrote {await session.write_file(args['path'], args['content'])}"
                f" bytes to {args['path']}"
            )
        if name == "blackboard":
            return _blackboard_tool(ctx, args)
        if name == "check_value":
            return _gate_tool(ctx, args)
        return f"error: there is no tool named {name}"
    except (taskbridge.TaskError, KeyError, ValueError) as exc:
        return f"error: {type(exc).__name__}: {exc}"


async def recover(
    session: Any,
    messages: list[dict[str, Any]],
    exc: openai.APIError,
    waits: Any,
    until: float,
) -> bool:
    """Handle a failed model call; return whether to retry it."""
    status = getattr(exc, "status_code", None)
    if status == 400 and CONTEXT_FULL.search(str(exc)):
        return await shorten(session, messages)
    wait = next(waits, None)
    if wait is None or not (
        status is None or status in (408, 409, 429) or status >= 500
    ):
        return False
    left = session.time_left()
    if left is not None and left > until:
        wait = min(wait, left - until)
    await session.log(
        f"model call failed ({str(exc)[:200]}); again in {wait:.0f} s"
    )
    await asyncio.sleep(wait)
    return True


async def shorten(session: Any, messages: list[dict[str, Any]]) -> bool:
    """Cut older long tool results when the context window is full."""
    long = [
        index
        for index, message in enumerate(messages)
        if message["role"] == "tool" and len(message["content"]) > 2 * CUT_KEEP
    ]
    if not long:
        return False
    cut = long[: max(1, len(long) // 2)]
    for index in cut:
        messages[index]["content"] = (
            messages[index]["content"][:CUT_KEEP]
            + "\n[... cut to save context; run the tool again if needed]"
        )
    await session.log(f"context full: cut {len(cut)} old tool results")
    return True


async def _loop(
    session: Any,
    messages: list[dict[str, Any]],
    llm: LLMClient,
    ctx: Context,
) -> str:
    """Run the tool-calling loop until the model answers without tools."""
    tools = build_tools()
    nudges, head, waits = 0, "", iter(RETRY_WAITS)
    while True:
        left = session.time_left()
        wrap_up = left is not None and left < WRAP_UP_SEC
        if wrap_up and messages[-1:] != [WRAP_UP]:
            messages.append(dict(WRAP_UP))
        try:
            reply = await llm.ask(
                messages,
                tools,
                wrap_up=wrap_up,
                timeout=None if left is None or wrap_up else left - WRAP_UP_SEC,
            )
        except asyncio.TimeoutError:
            continue
        except openai.APIError as exc:
            if await recover(session, messages, exc, waits, WRAP_UP_SEC):
                continue
            raise
        waits = iter(RETRY_WAITS)
        if reply.usage:
            details = getattr(reply.usage, "prompt_tokens_details", None)
            await session.usage(
                llm.model,
                reply.usage.prompt_tokens,
                reply.usage.completion_tokens,
                getattr(details, "cached_tokens", 0) or 0,
            )
        message = reply.choices[0].message
        cut = reply.choices[0].finish_reason == "length"
        text = head + (message.content or "")
        if text:
            session.final_message = text
        # Send the message back as the endpoint returned it: Gemini refuses a
        # tool call without its thought signature.
        turn = message.model_dump(exclude_none=True)
        if wrap_up or not message.tool_calls:
            if wrap_up or (message.content and not cut) or nudges == MAX_NUDGES:
                return session.final_message
            nudges, head = nudges + 1, text
            if message.content:
                messages.append(turn)
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "Your reply was cut off; continue where it stopped."
                        if cut
                        else "Continue the task, and finish with your summary."
                    ),
                }
            )
            continue
        nudges, head = 0, ""
        messages.append(turn)
        for call in turn["tool_calls"]:
            await session.log(
                f"{call['function']['name']} "
                f"{call['function']['arguments'][:200]}"
            )
            content = await run_tool(session, call["function"], ctx)
            messages.append(
                {"role": "tool", "tool_call_id": call["id"], "content": content}
            )
        if left is not None:
            messages[-1]["content"] += (
                f"\n[{int(session.time_left() // 60)} minutes left]"
            )


async def solve(session: Any) -> str:
    """Drive one PLE task from the task message to the final summary."""
    task = session.task
    task_id = str(task.get("session") or task.get("task_id") or "unknown")
    discipline = detect_discipline(session.instruction)
    telemetry = Telemetry(
        task_id=task_id,
        discipline=discipline,
        model_api=os.environ.get("MODEL_API", ""),
    )
    blackboard = Blackboard(task_id=task_id, discipline=discipline)
    nogoods = NogoodStore()
    ctx = Context(blackboard=blackboard, nogoods=nogoods, telemetry=telemetry)
    llm = LLMClient()
    messages = [
        {
            "role": "system",
            "content": build_system(session, discipline, blackboard, nogoods),
        },
        {"role": "user", "content": session.instruction},
    ]
    failure = "unknown"
    started = time.monotonic()
    try:
        answer = await _loop(session, messages, llm, ctx)
        left = session.time_left()
        failure = "timeout" if left is not None and left <= 0 else "ok"
        return answer
    except asyncio.CancelledError:
        failure = "cancelled"
        raise
    except Exception as exc:  # record the failure tag, then let taskbridge report it
        failure = type(exc).__name__
        raise
    finally:
        telemetry.fill(
            tokens_in=llm.usage.tokens_in,
            tokens_out=llm.usage.tokens_out,
            est_cost_usd=round(llm.usage.est_cost_usd, 6),
            blackboard_prunes=telemetry.data["blackboard_prunes"],
            atms_stale_invalidations=ctx.stale_invalidations,
            qualitative_gate_catches=telemetry.data["qualitative_gate_catches"],
            nogood_blocks=nogoods.blocks if FLAGS["ENABLE_NOGOODS"] else 0,
        )
        telemetry.data["runtime_sec"] = round(time.monotonic() - started, 3)
        telemetry.finish(failure)
        with contextlib.suppress(Exception):
            await session.log(telemetry.log_line())


if __name__ == "__main__":
    taskbridge.run(solve)
