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
import hashlib
import json
import os
import posixpath
import re
import shlex
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import openai

import taskbridge
from core import atms
from core.blackboard import Blackboard
from core.compaction import checkpoint_message, compact_messages, estimate_tokens
from core.llm import LLMClient
from core.nogoods import NogoodStore
from core.paths import task_state_path
from core.qualitative_gate import check_value, ureg
from core.telemetry import Telemetry
from core.watchdog import Watchdog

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
CHECKPOINT_INPUT_TOKENS = int(os.environ.get("CHECKPOINT_INPUT_TOKENS", "70000"))
CHECKPOINT_TURNS = int(os.environ.get("CHECKPOINT_TURNS", "20"))
CHECKPOINT_MIN_TURNS = int(os.environ.get("CHECKPOINT_MIN_TURNS", "6"))
CHECKPOINT_KEEP_TURNS = int(os.environ.get("CHECKPOINT_KEEP_TURNS", "4"))
CHECKPOINT_FLUSH_CALLS = int(os.environ.get("CHECKPOINT_FLUSH_CALLS", "3"))
MAX_DONE_BOUNCES = int(os.environ.get("MAX_DONE_BOUNCES", "2"))
STATE_MAX_CHARS = int(os.environ.get("STATE_MAX_CHARS", "3000"))
FINISH_BOUNCE_HEADROOM_SEC = 120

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
    watchdog: Watchdog = field(default_factory=Watchdog)
    stale_invalidations: int = 0
    mcp_clients: dict[str, Any] = field(default_factory=dict)
    mcp_ready: set[str] = field(default_factory=set)
    turn: int = 0
    last_prompt_tokens: int = 0
    turns_since_checkpoint: int = 0
    checkpoints: int = 0
    done_bounces: int = 0
    state_tool_id: str = ""
    state_chars: int = 0
    blackboard_path: str = ""
    written: list[str] = field(default_factory=list)
    last_text: str = ""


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
                "compact slice; files returns the file ledger (optionally filtered by "
                "key/status); file records a path/revision/status; clash records an "
                "open conflict; resolve removes one; deliverable registers a written "
                "file; drop removes an obsolete parameter; invalidate marks downstream "
                "dependents stale.",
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
                    "note": "string",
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
                    "to filter and get input schemas; without a query you get the total "
                    "count, a prefix/namespace index for large catalogs, and a few "
                    "sample names (default 5, max 10).",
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


def build_system(session: Any, discipline: str) -> str:
    """Compose the static system prompt for the whole task.

    Dynamic blackboard, file-ledger, nogood, and watchdog state is deliberately
    kept out of this prompt.  It is attached to the latest tool result instead,
    so the cached prefix stays byte-identical across updates.
    """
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
            "including its source file, revision, and depends_on keys. Before "
            "writing a deliverable, call blackboard action=list and prefer fresh "
            "parameters over stale or superseded ones. Use blackboard action=files "
            "to see which documents have already been inspected or superseded. "
            "Register every deliverable path with blackboard action=deliverable; "
            "use action=file to mark a non-native/MCP read, and action=resolve or "
            "action=drop to clear a gate condition that is no longer relevant."
        )
        parts.append(
            "## Finish gate\n"
            "Before you finish, every registered deliverable must exist as a "
            "non-empty regular file, no parameter may remain stale, and no clash "
            "may remain open. The harness will bounce up to "
            f"{MAX_DONE_BOUNCES} premature finish attempts with the exact deficits."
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
        parts.append(
            "## Nogoods\n"
            "The state snapshot may include deterministic failures from earlier "
            "attempts. Do not repeat a listed command or approach; change it and "
            "verify the result."
        )
    parts.append(
        "## Harness state block\n"
        "After tool use, a compact <harness_state> block is appended to the latest "
        "tool result. It is a harness snapshot, not a new user request. Continue "
        "the task from it; use the available state tools when you need full detail. "
        "Each snapshot is frozen into its tool result when created; the latest "
        "snapshot is authoritative, and the block may be truncated."
    )
    return "\n\n".join(parts)


def _coerce(raw: Any) -> Any:
    """Interpret a tool string as JSON when possible, else keep the string."""
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _gate_set_value(ctx: Context, args: dict[str, Any], key: str) -> str:
    """Run the zero-token qualitative gate on a numeric ``blackboard set``.

    Only values that parse as a physical quantity are checked; free text (model
    numbers, part names) passes through untouched.  Failures are soft warnings
    in the tool result — never a hard nogood and never an extra model call.
    """
    raw = _coerce(args.get("value"))
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return ""
    unit = str(args.get("unit") or "").strip() or None
    text = str(raw).strip()
    if not text:
        return ""
    if isinstance(raw, str):
        try:
            quantity = ureg.parse_expression(text)
        except Exception:  # noqa: BLE001 - free text is not a physical quantity
            return ""
        if quantity.dimensionless and unit is None:
            return ""
    result = check_value(raw, unit, name=key)
    if result.ok:
        return f"; gate ok: {result.normalized}"
    ctx.telemetry.bump("qualitative_gate_catches")
    return f"; GATE WARNING (value kept, verify before use): {result.message}"


def _blackboard_tool(ctx: Context, args: dict[str, Any], session: Any | None = None) -> str:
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
        source_file = args.get("source_file")
        if source_file and session is not None:
            source_file = _norm_path(session, source_file)
        previous = board.get_param(key)
        board.set_param(
            key,
            _coerce(args.get("value")),
            unit=args.get("unit"),
            source_file=source_file,
            revision=args.get("revision"),
            depends_on=depends_on,
            note=args.get("note"),
            turn=ctx.turn,
        )
        stale: list[str] = []
        if FLAGS["ENABLE_ATMS"] and previous is not None:
            changed = (
                previous.revision != args.get("revision") or previous.source_file != source_file
            )
            if changed:
                stale = atms.mark_stale(board.params, key)
                ctx.stale_invalidations += len(stale)
        suffix = f"; stale: {', '.join(stale)}" if stale else ""
        if FLAGS["ENABLE_QUAL_GATE"]:
            suffix += _gate_set_value(ctx, args, key)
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
    if action == "files":
        return json.dumps(
            board.files_slice(
                query=args.get("key"),
                status=args.get("status"),
            ),
            indent=2,
            default=str,
        )
    if action == "file":
        path = str(args.get("key") or "").strip()
        if not path:
            return "error: action=file requires key (the file path)"
        if session is not None:
            path = _norm_path(session, path)
        status = str(args.get("status") or "").strip() or None
        record = board.touch_file(
            path,
            status=status,
            revision=args.get("revision"),
            note=args.get("note"),
            turn=ctx.turn,
        )
        if status in ("written", "deliverable"):
            ctx.watchdog.note_write(path)
        return json.dumps({path: record.model_dump()}, default=str)
    if action == "clash":
        text = str(args.get("text") or "").strip()
        if not text:
            return "error: action=clash requires text"
        board.note_clash(text)
        return f"recorded clash: {text}"
    if action == "resolve":
        text = str(args.get("text") or "").strip()
        if not text:
            return "error: action=resolve requires text"
        if board.resolve_clash(text):
            return f"resolved clash: {text}"
        return f"error: no open clash with that exact text; open: {board.open_clashes}"
    if action == "deliverable":
        path = str(args.get("key") or "").strip()
        if not path:
            return "error: action=deliverable requires key (the file path)"
        if session is not None:
            path = _norm_path(session, path)
        board.set_deliverable(path, str(args.get("status") or "written"), turn=ctx.turn)
        ctx.watchdog.note_write(path)
        return f"deliverable {path}: {board.deliverables[path]}"
    if action == "drop":
        key = str(args.get("key") or "").strip()
        if not key:
            return "error: action=drop requires key"
        removed = board.drop_param(key)
        if removed is None:
            return f"error: no parameter named {key}"
        marked = atms.mark_stale(board.params, key)
        ctx.stale_invalidations += len(marked)
        suffix = f"; stale dependents: {', '.join(marked)}" if marked else ""
        return f"dropped {key}{suffix}"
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


PREFIX_SPLIT = re.compile(r"[_.\-/]")


def namespace_index(names: list[str], limit: int = 12) -> list[tuple[str, int]]:
    """Group tool names by the prefix before their first separator.

    Large MCP catalogs (hundreds of tools, > 500 KB) cannot be listed into
    context.  A compact prefix index such as ``cad_ (42), excel_ (35)`` lets the
    model ask for one group at a time.  Tools with no separator are grouped
    under their own name, so the function never invents a namespace.
    """
    counts: Counter[str] = Counter()
    for name in names:
        head = PREFIX_SPLIT.split(name, maxsplit=1)[0] if PREFIX_SPLIT.search(name) else name
        counts[head or name] += 1
    return counts.most_common(limit)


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
        payload: dict[str, Any] = {
            "server": name,
            "total": len(tools),
            "matched": len(matched),
            "tools": listing,
        }
        if len(matched) > limit:
            payload["hint"] = f"{len(matched) - limit} more matches; narrow the query"
        return clip(json.dumps(payload, ensure_ascii=False), ctx)

    listing = [
        {"name": item["name"], "description": item["description"][:200]} for item in matched[:limit]
    ]
    payload = {
        "server": name,
        "total": len(tools),
        "matched": len(matched),
        "tools": listing,
    }
    if len(tools) > limit:
        groups = namespace_index([item["name"] for item in tools])
        rendered = ", ".join(f"{prefix} ({count})" for prefix, count in groups)
        payload["namespaces"] = rendered
        payload["hint"] = (
            f'{len(tools)} tools in {len(groups)} groups; call mcp_list(query="<prefix>") '
            "to list one group with input schemas"
        )
    else:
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


def _norm_path(session: Any, raw: Any) -> str:
    """Normalize a task path so relative and absolute aliases share a ledger row."""
    path = str(raw or "").strip()
    if not path:
        return path
    workdir = str(getattr(session, "workdir", "") or "/")
    if path.startswith("/"):
        return posixpath.normpath(path)
    return posixpath.normpath(posixpath.join(workdir, path))


def _format_left(seconds: float | None) -> str:
    """Format remaining seconds for the compact state block."""
    if seconds is None:
        return "unknown"
    minutes = max(0, int(seconds // 60))
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def _short(value: Any, limit: int = 80) -> str:
    """Render one value compactly without changing its meaning."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[: limit - 3] + "..."


WRITE_VERBS = frozenset(
    {
        "add",
        "append",
        "apply",
        "copy",
        "create",
        "delete",
        "edit",
        "export",
        "generate",
        "insert",
        "modify",
        "move",
        "post",
        "put",
        "remove",
        "rename",
        "render",
        "save",
        "send",
        "set",
        "update",
        "upload",
        "write",
    }
)


def _looks_like_write(tool_name: str) -> bool:
    """Conservatively recognize a successful MCP tool that changes state."""
    tokens = re.split(r"[^a-z0-9]+", tool_name.lower())
    return any(token in WRITE_VERBS for token in tokens if token)


def _state_text(ctx: Context, session: Any) -> str:
    """Build the compact state snapshot attached to a tool result."""
    board = ctx.blackboard
    left = session.time_left()
    alerts = ctx.watchdog.alerts(time_left=left)
    lines = [
        "<harness_state>",
        f"turn: {ctx.turn}",
        f"time_left: {_format_left(left)}",
        f"next_checkpoint_in: {max(0, CHECKPOINT_TURNS - ctx.turns_since_checkpoint)} turns",
    ]
    if alerts:
        lines.append("alerts:")
        lines.extend(f"- {alert}" for alert in alerts)
    if FLAGS["ENABLE_BLACKBOARD"]:
        stale = sorted(key for key, param in board.params.items() if param.stale)
        recent_params = sorted(
            board.params.items(),
            key=lambda item: item[1].updated_turn,
            reverse=True,
        )[:5]
        lines.append(
            f"blackboard: params={len(board.params)} stale={len(stale)} "
            f"clashes={len(board.open_clashes)} deliverables={len(board.deliverables)}"
        )
        if stale:
            lines.append(f"stale_keys: {', '.join(stale[:12])}")
        if recent_params:
            rendered = []
            for key, param in recent_params:
                unit = f" {param.unit}" if param.unit else ""
                rendered.append(f"{key}={_short(param.value, 50)}{unit}")
            lines.append(f"recent_params: {'; '.join(rendered)}")
        if board.deliverables:
            rendered = [
                f"{path}({status})" for path, status in list(board.deliverables.items())[:8]
            ]
            lines.append(f"deliverables: {'; '.join(rendered)}")
        if board.open_clashes:
            rendered = [_short(text, 120) for text in board.open_clashes[:2]]
            lines.append(f"open_clashes: {'; '.join(rendered)}")
        counts = Counter(record.status for record in board.files.values())
        files_line = " ".join(
            f"{name}={counts.get(name, 0)}"
            for name in ("inspected", "written", "deliverable", "superseded")
        )
        lines.append(f"files: {files_line}")
        recent_files = sorted(
            board.files.items(), key=lambda item: item[1].last_turn, reverse=True
        )[:5]
        if recent_files:
            rendered = []
            for path, record in recent_files:
                rev = f"@{record.revision}" if record.revision else ""
                rendered.append(f"{path}({record.status}{rev})")
            lines.append(f"recent_files: {'; '.join(rendered)}")
        superseded = [
            path for path, record in board.files.items() if record.status == "superseded"
        ][:5]
        if superseded:
            lines.append(f"superseded_files: {'; '.join(superseded)}")
        if FLAGS["ENABLE_NOGOODS"]:
            rendered_nogoods = ctx.nogoods.render(limit=3)
            if rendered_nogoods:
                lines.append("nogoods:")
                lines.append(_short(rendered_nogoods, 700))
    lines.append(
        "note: harness state, not a new user request. Continue the task; "
        + (
            "call blackboard action=list/files for full detail."
            if FLAGS["ENABLE_BLACKBOARD"]
            else "use the tools for any detail you need."
        )
    )
    lines.append("</harness_state>")
    text = "\n".join(lines)
    if len(text) > STATE_MAX_CHARS:
        hint = (
            "call blackboard action=list/files"
            if FLAGS["ENABLE_BLACKBOARD"]
            else "use the tools for detail"
        )
        text = (
            text[: max(0, STATE_MAX_CHARS - 120)].rstrip()
            + f"\n... [state truncated; {hint}]\n</harness_state>"
        )
    ctx.state_chars = max(ctx.state_chars, len(text))
    return text


def add_user_message(messages: list[dict[str, Any]], content: str) -> None:
    """Append user guidance without creating consecutive user turns."""
    if messages and messages[-1].get("role") == "user":
        previous = messages[-1].get("content")
        base = previous if isinstance(previous, str) else str(previous or "")
        messages[-1] = {**messages[-1], "content": f"{base}\n\n{content}"}
        return
    messages.append({"role": "user", "content": content})


def attach_state(messages: list[dict[str, Any]], ctx: Context, session: Any) -> None:
    """Attach one fresh state snapshot to the latest tool result.

    The tool result is immutable once appended, so this preserves the cached
    prefix.  The snapshot is intentionally not a separate user message: that
    would create consecutive user turns on some gateways.
    """
    if not messages or messages[-1].get("role") != "tool":
        return
    call_id = str(messages[-1].get("tool_call_id") or f"idx:{len(messages)}")
    tool_id = f"{ctx.turn}:{call_id}"
    if tool_id == ctx.state_tool_id:
        return
    block = _state_text(ctx, session)
    messages[-1]["content"] = f"{messages[-1].get('content', '')}\n\n{block}"
    ctx.state_tool_id = tool_id


async def _attach_state_safe(
    session: Any,
    messages: list[dict[str, Any]],
    ctx: Context,
) -> None:
    """Attach state without letting a bookkeeping bug fail the task."""
    try:
        attach_state(messages, ctx, session)
    except Exception as exc:  # noqa: BLE001 - state is advisory
        await session.log(f"state snapshot skipped ({type(exc).__name__})")


def note_progress(ctx: Context, session: Any, path: str | None = None) -> None:
    """Keep ``session.final_message`` an accurate summary of saved work.

    If a ``cancel`` frame arrives mid-task, taskbridge sends the last
    ``session.final_message`` as ``done``; graders read that text, so it must
    describe files that already exist rather than a stale earlier reply.
    """
    if path:
        for index, existing in enumerate(ctx.written):
            if existing == path:
                ctx.written[index] = path
                break
        else:
            ctx.written.append(path)
    if not ctx.written:
        return
    shown = ctx.written[:12]
    more = len(ctx.written) - len(shown)
    files = ", ".join(shown) + (f" (+{more} more)" if more > 0 else "")
    progress = (
        f"{len(ctx.written)} file(s) written so far: {files}. "
        f"Task reached turn {ctx.turn} before it stopped."
    )
    head = ctx.last_text.strip()
    session.final_message = f"{head}\n\nProgress: {progress}" if head else f"Progress: {progress}"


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
            exit_code = int(result.get("exit_code", 0))
            repeat, count = ctx.watchdog.note_bash(str(args["command"]), exit_code)
            if repeat and count == 2:
                ctx.telemetry.bump("repeat_bash_failures")
                if FLAGS["ENABLE_NOGOODS"]:
                    digest = hashlib.sha256(str(args["command"]).encode("utf-8")).hexdigest()[:16]
                    ctx.nogoods.record(
                        "command_failure",
                        f"identical shell command failed twice with exit code {exit_code}",
                        key=f"bash:{digest}",
                    )
                await session.log(f"watchdog: repeated bash failure (exit {exit_code})")
            return clip(f"exit code {exit_code}\n{result['output']}", ctx)
        if name == "read_file":
            path = _norm_path(session, args["path"])
            data = await session.read_file(args["path"])
            count = ctx.watchdog.note_read(path)
            if count == 3:
                ctx.telemetry.bump("repeated_reads")
            if FLAGS["ENABLE_BLACKBOARD"]:
                ctx.blackboard.touch_file(
                    path,
                    read=True,
                    size=len(data),
                    turn=ctx.turn,
                )
            return clip(data.decode("utf-8", "replace"), ctx)
        if name == "write_file":
            path = _norm_path(session, args["path"])
            size = await session.write_file(args["path"], args["content"])
            ctx.watchdog.note_write(path)
            if FLAGS["ENABLE_BLACKBOARD"]:
                ctx.blackboard.touch_file(
                    path,
                    write=True,
                    size=size,
                    turn=ctx.turn,
                )
            note_progress(ctx, session, path)
            return f"wrote {size} bytes to {path}"
        if name == "blackboard":
            result = _blackboard_tool(ctx, args, session)
            if str(args.get("action") or "").lower() == "deliverable":
                note_progress(ctx, session, _norm_path(session, args.get("key")))
            return clip(result, ctx)
        if name == "check_value":
            return _gate_tool(ctx, args)
        if name == "mcp_list":
            return await _mcp_list(session, ctx, args)
        if name == "mcp_call":
            result = await _mcp_call(session, ctx, args)
            tool_name = str(args.get("tool") or "")
            failed = result.startswith("error:") or bool(re.search(r'"isError"\s*:\s*true', result))
            if not failed and _looks_like_write(tool_name):
                ctx.watchdog.note_write(f"mcp:{tool_name}")
            return result
        return f"error: there is no tool named {name}"
    except (taskbridge.TaskError, taskbridge.MCPError, KeyError, ValueError) as exc:
        return f"error: {type(exc).__name__}: {exc}"


def _checkpoint_snapshot(ctx: Context) -> str:
    """Build the durable state snapshot used by a checkpoint message."""
    payload: dict[str, Any] = {
        "watchdog": {
            "turn": ctx.watchdog.turn,
            "writes": ctx.watchdog.writes,
            "last_write_turn": ctx.watchdog.last_write_turn,
        },
    }
    if FLAGS["ENABLE_BLACKBOARD"]:
        payload["blackboard"] = ctx.blackboard.slice()
    if FLAGS["ENABLE_NOGOODS"]:
        payload["nogoods"] = ctx.nogoods.entries[-20:]
    return json.dumps(payload, indent=2, default=str)


async def _record_usage(session: Any, ctx: Context, llm: LLMClient, reply: Any) -> None:
    """Record provider usage and advance the checkpoint turn counter."""
    usage = getattr(reply, "usage", None)
    if usage is not None:
        details = getattr(usage, "prompt_tokens_details", None)
        ctx.last_prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
        await session.usage(
            llm.model,
            ctx.last_prompt_tokens,
            int(getattr(usage, "completion_tokens", 0) or 0),
            getattr(details, "cached_tokens", 0) or 0,
        )
    ctx.turns_since_checkpoint += 1


async def _flush_checkpoint(
    session: Any,
    messages: list[dict[str, Any]],
    llm: LLMClient,
    ctx: Context,
    tools: list[dict[str, Any]],
) -> str:
    """Ask for a short state flush before compacting the transcript."""
    if messages and messages[-1].get("role") == "user":
        await session.log("checkpoint flush skipped: last message is user")
        return ""
    if FLAGS["ENABLE_BLACKBOARD"]:
        checkpoint_ask = "record any unrecorded verified facts and file findings in the blackboard"
    else:
        checkpoint_ask = "include any unrecorded verified facts in your summary"
    prompt = {
        "role": "user",
        "content": (
            "CHECKPOINT: before the harness compacts older raw tool output, "
            f"{checkpoint_ask}. Then reply with a short summary of current results, "
            "files inspected, deliverables, and open issues. Do not start new research."
        ),
    }
    prompt_index = len(messages)
    messages.append(prompt)
    summary = ""
    try:
        for _ in range(max(1, CHECKPOINT_FLUSH_CALLS)):
            left = session.time_left()
            if left is not None and left <= WRAP_UP_SEC + FINISH_BOUNCE_HEADROOM_SEC:
                break
            ctx.turn = ctx.watchdog.mark_turn()
            try:
                reply = await llm.ask(
                    messages,
                    tools,
                    timeout=None if left is None else max(30.0, left - WRAP_UP_SEC),
                    # Everything from the temporary checkpoint prompt onward is
                    # removed after the flush; keep it out of the cache prefix.
                    cacheable_count=prompt_index,
                )
            except TimeoutError:
                await session.log("checkpoint flush timed out; using state snapshot")
                break
            except openai.APIError as exc:
                await session.log(
                    f"checkpoint flush failed ({str(exc)[:160]}); using state snapshot"
                )
                break
            await _record_usage(session, ctx, llm, reply)
            message = reply.choices[0].message
            if message.content:
                summary = message.content
            turn = message.model_dump(exclude_none=True)
            if not message.tool_calls:
                break
            messages.append(turn)
            for call in turn["tool_calls"]:
                await session.log(call_log(call))
                content = await run_tool(session, call["function"], ctx)
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": content})
            await _attach_state_safe(session, messages, ctx)
    finally:
        for index, message in enumerate(messages):
            if message is prompt:
                messages.pop(index)
                break
    return summary


async def _compact_now(
    session: Any,
    messages: list[dict[str, Any]],
    ctx: Context,
    summary: str = "",
) -> bool:
    """Replace older raw turns with a checkpoint if it actually shrinks history."""
    if len(messages) <= 3:
        return False
    before = estimate_tokens(messages)
    checkpoint = checkpoint_message(ctx.turn, summary, _checkpoint_snapshot(ctx))
    compacted = compact_messages(messages, checkpoint, keep_turns=CHECKPOINT_KEEP_TURNS)
    after = estimate_tokens(compacted)
    if len(compacted) >= len(messages) and after >= before:
        return False
    messages[:] = compacted
    ctx.checkpoints += 1
    ctx.telemetry.bump("checkpoints")
    ctx.telemetry.data["checkpoint_tokens_saved"] = int(
        ctx.telemetry.data.get("checkpoint_tokens_saved", 0)
    ) + max(0, before - after)
    ctx.turns_since_checkpoint = 0
    ctx.last_prompt_tokens = after
    ctx.state_tool_id = ""
    note_progress(ctx, session)
    if ctx.blackboard_path and (
        FLAGS["ENABLE_BLACKBOARD"]
        or ctx.blackboard.params
        or ctx.blackboard.files
        or ctx.blackboard.deliverables
    ):
        with contextlib.suppress(Exception):
            ctx.blackboard.save(ctx.blackboard_path)
    await session.log(
        f"checkpoint: compacted history ({before} -> {after} estimated tokens, "
        f"{len(messages)} messages)"
    )
    return True


async def _maybe_checkpoint(
    session: Any,
    messages: list[dict[str, Any]],
    llm: LLMClient,
    ctx: Context,
    tools: list[dict[str, Any]],
) -> None:
    """Compact proactively at a soft token/turn budget."""
    if len(messages) <= 3:
        return
    if ctx.turns_since_checkpoint < min(CHECKPOINT_MIN_TURNS, CHECKPOINT_TURNS):
        return
    if (
        ctx.last_prompt_tokens < CHECKPOINT_INPUT_TOKENS
        and ctx.turns_since_checkpoint < CHECKPOINT_TURNS
    ):
        return
    left = session.time_left()
    if left is not None and left <= WRAP_UP_SEC + FINISH_BOUNCE_HEADROOM_SEC:
        return
    summary = await _flush_checkpoint(session, messages, llm, ctx, tools)
    if not await _compact_now(session, messages, ctx, summary):
        ctx.turns_since_checkpoint = 0
        await session.log("checkpoint deferred: history did not shrink")


async def _finish_deficits(session: Any, ctx: Context) -> list[str]:
    """Return deterministic reasons the task is not ready for ``done``."""
    if not FLAGS["ENABLE_BLACKBOARD"]:
        return []
    left = session.time_left()
    if left is not None and left <= WRAP_UP_SEC + FINISH_BOUNCE_HEADROOM_SEC:
        return []
    board = ctx.blackboard
    deficits: list[str] = []
    stale = sorted(key for key, param in board.params.items() if param.stale)
    if stale:
        deficits.append(
            "STALE parameters: "
            + ", ".join(stale)
            + ". Recompute and set them from the new source, or drop obsolete entries."
        )
    if board.open_clashes:
        clashes = " | ".join(text[:200] for text in board.open_clashes[:5])
        deficits.append(
            "OPEN clashes: " + clashes + ". Use blackboard action=resolve with the exact text."
        )
    paths = [path for path in board.deliverables if path]
    if paths:
        quoted = " ".join(shlex.quote(path) for path in paths)
        command = (
            f"for p in {quoted}; do "
            'if [ ! -e "$p" ]; then printf \'MISSING\\t%s\\n\' "$p"; '
            'elif [ ! -f "$p" ]; then printf \'NOTFILE\\t%s\\n\' "$p"; '
            'elif [ ! -s "$p" ]; then printf \'EMPTY\\t%s\\n\' "$p"; '
            "else printf 'OK\\t%s\\n' \"$p\"; fi; done"
        )
        try:
            result = await session.exec(command)
        except taskbridge.TaskError as exc:
            await session.log(f"finish gate could not inspect deliverables: {exc}")
        else:
            if result.get("timed_out"):
                await session.log("finish gate deliverable check timed out")
            for line in str(result.get("output") or "").splitlines():
                label, _, path = line.partition("\t")
                if not path:
                    continue
                if label == "MISSING":
                    deficits.append(f"MISSING deliverable: {path}")
                elif label == "NOTFILE":
                    deficits.append(f"NOT A REGULAR FILE: {path}")
                elif label == "EMPTY":
                    deficits.append(f"EMPTY deliverable: {path}")
    return deficits[:8]


def _finish_bounce(ctx: Context, deficits: list[str]) -> dict[str, Any]:
    """Build the corrective turn used when the finish gate blocks."""
    lines = [
        f"FINISH BLOCKED ({ctx.done_bounces}/{MAX_DONE_BOUNCES}).",
        "Fix these exact deterministic checks with tools, then reply again:",
    ]
    lines.extend(f"- {item}" for item in deficits)
    lines.append(
        "Do not just restate the answer. Modify the file or blackboard state, verify it, "
        "and only then finish."
    )
    return {"role": "user", "content": "\n".join(lines)}


async def recover(
    session: Any,
    messages: list[dict[str, Any]],
    exc: openai.APIError,
    waits: Any,
    until: float,
    ctx: Context,
) -> bool:
    """Handle a failed model call; return whether to retry it."""
    status = getattr(exc, "status_code", None)
    if status == 400 and CONTEXT_FULL.search(str(exc)):
        try:
            if await _compact_now(session, messages, ctx):
                return True
        except Exception as compact_exc:  # noqa: BLE001 - fall back to shortening
            await session.log(f"emergency checkpoint skipped ({type(compact_exc).__name__})")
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
    wrap_up_added = False
    while True:
        left = session.time_left()
        wrap_up = left is not None and left < WRAP_UP_SEC
        if wrap_up and not wrap_up_added:
            add_user_message(messages, WRAP_UP["content"])
            wrap_up_added = True
        ctx.turn = ctx.watchdog.mark_turn()
        if not wrap_up:
            try:
                await _maybe_checkpoint(session, messages, llm, ctx, tools)
            except Exception as exc:  # noqa: BLE001 - compaction must be best-effort
                ctx.turns_since_checkpoint = 0
                await session.log(f"checkpoint skipped ({type(exc).__name__})")
        left = session.time_left()
        wrap_up = left is not None and left < WRAP_UP_SEC
        if wrap_up and not wrap_up_added:
            add_user_message(messages, WRAP_UP["content"])
            wrap_up_added = True
        try:
            reply = await llm.ask(
                messages,
                tools,
                wrap_up=wrap_up,
                timeout=None if left is None or wrap_up else left - WRAP_UP_SEC,
            )
        except TimeoutError:
            continue
        except asyncio.CancelledError:
            # A cancel frame or shutdown: taskbridge gives the handler ~2 s to
            # return. The stream is already closed by LLMClient; hand back the
            # freshest progress summary instead of an exception.
            note_progress(ctx, session)
            raise
        except openai.APIError as exc:
            if await recover(session, messages, exc, waits, WRAP_UP_SEC, ctx):
                continue
            raise
        waits = iter(RETRY_WAITS)
        await _record_usage(session, ctx, llm, reply)
        message = reply.choices[0].message
        cut = reply.choices[0].finish_reason == "length"
        text = head + (message.content or "")
        if text:
            session.final_message = text
            ctx.last_text = text
        # Send the message back as the endpoint returned it: Gemini refuses a
        # tool call without its thought signature.
        turn = message.model_dump(exclude_none=True)
        if wrap_up or not message.tool_calls:
            if wrap_up:
                return session.final_message
            complete = bool(message.content and not cut)
            if complete:
                left_now = session.time_left()
                if left_now is not None and left_now <= WRAP_UP_SEC + FINISH_BOUNCE_HEADROOM_SEC:
                    return session.final_message
                try:
                    deficits = await _finish_deficits(session, ctx)
                except Exception as exc:  # noqa: BLE001 - a verifier bug must not fail a task
                    await session.log(f"finish gate error ({type(exc).__name__}); accepting")
                    return session.final_message
                if deficits and ctx.done_bounces < MAX_DONE_BOUNCES:
                    ctx.done_bounces += 1
                    ctx.telemetry.bump("done_gate_bounces")
                    messages.append(turn)
                    messages.append(_finish_bounce(ctx, deficits))
                    nudges, head = 0, ""
                    await session.log(
                        f"finish gate blocked ({len(deficits)} deficits, "
                        f"attempt {ctx.done_bounces}/{MAX_DONE_BOUNCES})"
                    )
                    continue
                if deficits:
                    await session.log(
                        f"finish gate accepted with {len(deficits)} unresolved deficit(s)"
                    )
                else:
                    ctx.telemetry.data["finish_verified"] = True
                return session.final_message
            if nudges == MAX_NUDGES:
                return session.final_message
            nudges, head = nudges + 1, text
            if message.content:
                messages.append(turn)
            add_user_message(
                messages,
                (
                    "Your reply was cut off; continue where it stopped."
                    if cut
                    else "Continue the task, and finish with your summary."
                ),
            )
            continue
        nudges, head = 0, ""
        messages.append(turn)
        for call in turn["tool_calls"]:
            await session.log(call_log(call))
            content = await run_tool(session, call["function"], ctx)
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": content})
        await _attach_state_safe(session, messages, ctx)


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
    blackboard_path = task_state_path("blackboard", task_id)
    nogoods = NogoodStore(task_state_path("nogoods", task_id))
    budget = session.limits.get("agent_timeout_sec")
    budget_sec = float(budget) if isinstance(budget, (int, float)) and budget > 0 else None
    ctx = Context(
        blackboard=blackboard,
        nogoods=nogoods,
        telemetry=telemetry,
        watchdog=Watchdog(budget_sec=budget_sec),
        blackboard_path=blackboard_path,
    )
    llm = LLMClient()
    messages = [
        {
            "role": "system",
            "content": build_system(session, discipline),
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
            cache_read_tokens=llm.usage.cache_read_tokens,
            est_cost_usd=round(llm.usage.est_cost_usd, 6),
            atms_stale_invalidations=ctx.stale_invalidations,
            nogood_blocks=nogoods.blocks if FLAGS["ENABLE_NOGOODS"] else 0,
            checkpoints=ctx.checkpoints,
            watchdog_nudges=ctx.watchdog.nudges,
            done_gate_bounces=ctx.done_bounces,
            files_tracked=len(blackboard.files),
            state_chars=ctx.state_chars,
        )
        if FLAGS["ENABLE_BLACKBOARD"]:
            with contextlib.suppress(Exception):
                blackboard.save(blackboard_path)
        telemetry.finish(failure)
        with contextlib.suppress(Exception):
            await session.log(telemetry.log_line())


if __name__ == "__main__":
    taskbridge.run(solve)
