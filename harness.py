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
from dataclasses import dataclass, field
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
    re.IGNORECASE,
)
CUT_KEEP = 1000  # characters a tool result keeps once the context is full
MAX_NUDGES = 3  # empty or cut-off replies get a "continue" before we stop

PLAYBOOKS = Path(__file__).resolve().parent / "playbooks"

BASE_SYSTEM = """You are an expert engineer working on a task in a Linux container with no internet access. Your tools \
act inside it, and bash starts in {workdir}. Start by listing {workdir} and reading the full instruction and the files \
it points to. Compute with code, not by hand, and work in small verified steps. Write an initial deliverable early, \
then refine it; always leave a valid file on disk. Match the exact deliverable paths, filenames, and formats the task \
asks for, and reopen each file after writing. When you are done, reply without calling a tool: a short summary of each \
deliverable, where it is, and the key results."""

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
    mcp_clients: dict[str, Any] = field(default_factory=dict)
    mcp_ready: set[str] = field(default_factory=set)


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
                "properties": {key: {"type": value} for key, value in properties.items()},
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


def mcp_servers(session: Any) -> dict[str, str]:
    """Return the task's MCP app servers as ``name -> URL``."""
    found: dict[str, str] = {}
    for server in getattr(session, "mcp_servers", None) or []:
        if not isinstance(server, dict):
            continue
        name, url = server.get("name"), server.get("url")
        if isinstance(name, str) and isinstance(url, str) and name and url:
            found[name] = url
    return found


def call_log(call: dict[str, Any]) -> str:
    """Summarize a tool call without copying task or file content to the log."""
    fn = call.get("function")
    if not isinstance(fn, dict):
        return "?"
    name = str(fn.get("name") or "?")
    try:
        args = json.loads(fn.get("arguments") or "{}")
    except (TypeError, ValueError):
        return name
    if not isinstance(args, dict):
        return name
    if name == "read_file":
        return f"{name} {args.get('path', '')}"
    if name == "write_file":
        return f"{name} {args.get('path', '')} ({len(str(args.get('content', '')))} chars)"
    if name == "blackboard":
        return f"{name} {args.get('action', '')} {args.get('key', '')}"
    if name == "check_value":
        return f"{name} {args.get('name', '')} {args.get('expected_unit', '')}"
    if name == "mcp_list":
        return f"{name} {args.get('server', '')}"
    if name == "mcp_call":
        return f"{name} {args.get('server', '')}/{args.get('tool', '')}"
    return name


def build_tools(session: Any = None) -> list[dict[str, Any]]:
    """Return the base tools plus flags and MCP tools for this task."""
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
    if session is not None and mcp_servers(session):
        tools.extend(
            [
                tool(
                    "mcp_list",
                    "List tools exposed by a task app (MCP) server. Pass query=... "
                    "to filter and get input schemas; without a query only names and "
                    "short descriptions are returned (default 5, max 10).",
                    {"server": "string", "query": "string", "limit": "number"},
                    required=[],
                ),
                tool(
                    "mcp_call",
                    "Call one tool on a task app (MCP) server. arguments is a JSON "
                    'object string, e.g. \'{"path": "/app/report.docx"}\'.',
                    {"server": "string", "tool": "string", "arguments": "string"},
                    required=["tool"],
                ),
            ]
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
    servers = mcp_servers(session)
    if servers:
        names = ", ".join(sorted(servers))
        parts.append(
            "## Task app servers (MCP)\n"
            f"The task provides app server(s): {names}. These are the only way to "
            "read or write documents, spreadsheets, email, and CAD files. Use "
            "mcp_list (optionally with a query) to discover tool names and input "
            "schemas, then mcp_call with the tool name and a JSON object in "
            "`arguments`. Do not guess tool names or arguments."
        )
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
            "stale or superseded ones.\n\n" + json.dumps(blackboard.slice(), indent=2, default=str)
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
            item.strip() for item in str(args.get("depends_on") or "").split(",") if item.strip()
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
            changed = previous.revision != args.get("revision") or previous.source_file != args.get(
                "source_file"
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


def _limit(raw: Any, default: int = 5, cap: int = 10) -> int:
    """Clamp a tool's ``limit`` argument to a small, useful range."""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return min(value, cap) if value > 0 else default


def _server_choice(session: Any, requested: Any) -> tuple[str, str]:
    """Resolve an MCP server name (defaulting when there is only one)."""
    servers = mcp_servers(session)
    if not servers:
        raise ValueError("this task has no MCP app servers")
    name = str(requested or "").strip()
    if not name:
        if len(servers) == 1:
            name = next(iter(servers))
        else:
            raise ValueError("choose a server: " + ", ".join(sorted(servers)))
    if name not in servers:
        raise ValueError(f"no MCP server named {name}; choose: " + ", ".join(sorted(servers)))
    return name, servers[name]


async def _mcp_client(session: Any, ctx: Context, requested: Any) -> tuple[str, Any]:
    """Return an initialized MCP client for one task app server."""
    name, url = _server_choice(session, requested)
    client = ctx.mcp_clients.get(name)
    if client is None:
        client = taskbridge.MCPClient(session, url, client="ple-symbolic")
        ctx.mcp_clients[name] = client
    if name not in ctx.mcp_ready:
        await client.initialize()
        ctx.mcp_ready.add(name)
    return name, client


async def _mcp_list(session: Any, ctx: Context, args: dict[str, Any]) -> str:
    """Discover MCP tools without dumping a huge catalog into context."""
    name, client = await _mcp_client(session, ctx, args.get("server"))
    tools = await client.list_tools()
    query = str(args.get("query") or "").strip().lower()
    limit = _limit(args.get("limit"))
    matched = [
        item
        for item in tools
        if not query or query in (item["name"] + " " + item["description"]).lower()
    ]
    if query:
        listing = [
            {
                "name": item["name"],
                "description": item["description"][:400],
                "input_schema": item["inputSchema"],
            }
            for item in matched[:limit]
        ]
    else:
        listing = [
            {"name": item["name"], "description": item["description"][:200]}
            for item in matched[:limit]
        ]
    payload: dict[str, Any] = {
        "server": name,
        "total": len(tools),
        "matched": len(matched),
        "tools": listing,
    }
    if not query and len(tools) > limit:
        payload["hint"] = "pass query=... to filter and get input schemas"
    return clip(json.dumps(payload, ensure_ascii=False), ctx)


async def _mcp_call(session: Any, ctx: Context, args: dict[str, Any]) -> str:
    """Invoke one MCP tool with a JSON object of arguments."""
    _, client = await _mcp_client(session, ctx, args.get("server"))
    tool_name = str(args.get("tool") or "").strip()
    if not tool_name:
        return "error: mcp_call requires tool"
    raw = args.get("arguments") or "{}"
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(parsed, dict):
            raise TypeError("arguments must be a JSON object")
    except (TypeError, ValueError) as exc:
        return f"error: mcp_call arguments are not a JSON object ({exc})"
    result = await client.call_tool(tool_name, parsed)
    return clip(json.dumps(result, ensure_ascii=False, default=str), ctx)


def clip(text: str, ctx: Context) -> str:
    """Trim a long tool result in the middle and count a blackboard prune."""
    if len(text) <= RESULT_CHARS:
        return text
    if FLAGS["ENABLE_BLACKBOARD"]:
        ctx.telemetry.bump("blackboard_prunes")
    half = RESULT_CHARS // 2
    return f"{text[:half]}\n[... {len(text) - RESULT_CHARS} characters cut ...]\n{text[-half:]}"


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
        return f"error: the arguments are not a JSON object ({exc}); send the call again"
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
        if name == "mcp_list":
            return await _mcp_list(session, ctx, args)
        if name == "mcp_call":
            return await _mcp_call(session, ctx, args)
        return f"error: there is no tool named {name}"
    except (taskbridge.TaskError, taskbridge.MCPError, KeyError, ValueError) as exc:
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
    if wait is None or not (status is None or status in (408, 409, 429) or status >= 500):
        return False
    left = session.time_left()
    if left is not None and left > until:
        wait = min(wait, left - until)
    await session.log(f"model call failed ({str(exc)[:200]}); again in {wait:.0f} s")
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
    tools = build_tools(session)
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
        except TimeoutError:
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
            await session.log(call_log(call))
            content = await run_tool(session, call["function"], ctx)
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": content})
        if left is not None:
            messages[-1]["content"] += f"\n[{int(session.time_left() // 60)} minutes left]"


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
            atms_stale_invalidations=ctx.stale_invalidations,
            nogood_blocks=nogoods.blocks if FLAGS["ENABLE_NOGOODS"] else 0,
        )
        telemetry.finish(failure)
        with contextlib.suppress(Exception):
            await session.log(telemetry.log_line())


if __name__ == "__main__":
    taskbridge.run(solve)
