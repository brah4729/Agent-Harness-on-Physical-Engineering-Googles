"""History compaction helpers.

The transcript is append-only during normal operation.  At a scheduled
checkpoint we deliberately replace older raw tool turns with one durable
``[CHECKPOINT]`` message.  This is the only planned prefix-cache break.
"""

from __future__ import annotations

import json
from typing import Any

CHECKPOINT_MAX_CHARS = 12_000


def estimate_tokens(messages: list[dict[str, Any]]) -> int:
    """Cheap token estimate used before the first usage report arrives."""
    try:
        text = json.dumps(messages, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(messages)
    return max(0, len(text) // 4)


def checkpoint_message(
    turn: int,
    summary: str,
    snapshot: str,
    *,
    max_chars: int = CHECKPOINT_MAX_CHARS,
) -> dict[str, Any]:
    """Build the durable replacement for older raw tool turns."""
    summary = (summary or "").strip()
    snapshot = (snapshot or "").strip()
    content = (
        f"[CHECKPOINT turn={turn} -- older raw tool turns were compacted]\n"
        "This is an internal harness summary, not a new task.\n"
    )
    if summary:
        content += f"\nSummary from the agent:\n{summary[:4000]}\n"
    if snapshot:
        content += f"\nCurrent state snapshot:\n{snapshot}\n"
    content += "\nContinue the task from this checkpoint; use the tools for any detail you need."
    return {"role": "user", "content": content[:max_chars]}


def compact_messages(
    messages: list[dict[str, Any]],
    checkpoint: dict[str, Any],
    *,
    keep_turns: int = 4,
) -> list[dict[str, Any]]:
    """Replace old tool turns with ``checkpoint`` while keeping recent turns.

    The checkpoint is folded into the existing task user message instead of
    becoming a separate user turn.  That keeps user/assistant strict
    alternation intact for gateways that reject consecutive user messages.
    The resulting list always starts with the original system and task
    messages and never contains an orphan ``tool`` message.
    """
    if len(messages) <= 3:
        return list(messages)
    keep_turns = max(1, keep_turns)

    head: list[dict[str, Any]] = []
    if messages[0].get("role") == "system":
        head.append(messages[0])
        first_user = next(
            (
                index
                for index, message in enumerate(messages[1:], start=1)
                if message.get("role") == "user"
            ),
            None,
        )
        if first_user is not None:
            head.append(messages[first_user])
    else:
        first_user = next(
            (index for index, message in enumerate(messages) if message.get("role") == "user"),
            0,
        )
        head.extend(messages[: first_user + 1])
    head_start = 1 if messages[0].get("role") == "system" else 0
    head_end = max(head_start + 1, len(head))

    tool_turns = [
        index
        for index, message in enumerate(messages)
        if message.get("role") == "assistant" and message.get("tool_calls")
    ]
    if tool_turns:
        start = tool_turns[-keep_turns] if len(tool_turns) >= keep_turns else tool_turns[0]
    else:
        start = max(head_end, len(messages) - keep_turns * 2)

    tail = messages[start:]
    while tail and tail[0].get("role") == "tool":
        tail.pop(0)

    known_ids: set[str] = set()
    clean_tail: list[dict[str, Any]] = []
    for message in tail:
        if message.get("role") == "assistant":
            for call in message.get("tool_calls") or []:
                call_id = call.get("id")
                if call_id:
                    known_ids.add(call_id)
        if message.get("role") == "tool" and message.get("tool_call_id") not in known_ids:
            continue
        clean_tail.append(message)

    merged_head = list(head)
    checkpoint_text = str(checkpoint.get("content") or "")
    if merged_head and merged_head[-1].get("role") == "user":
        current = str(merged_head[-1].get("content") or "")
        # Replace an older checkpoint rather than stacking summaries forever.
        base = current.split("\n\n[CHECKPOINT ", 1)[0]
        merged_head[-1] = {
            **merged_head[-1],
            "content": base + "\n\n" + checkpoint_text,
        }
    elif checkpoint_text:
        merged_head.append(checkpoint)

    if (
        clean_tail
        and clean_tail[0].get("role") == "user"
        and merged_head
        and merged_head[-1].get("role") == "user"
    ):
        first = clean_tail.pop(0)
        merged_head[-1] = {
            **merged_head[-1],
            "content": str(merged_head[-1].get("content") or "")
            + "\n\n"
            + str(first.get("content") or ""),
        }
    return [*merged_head, *clean_tail]
