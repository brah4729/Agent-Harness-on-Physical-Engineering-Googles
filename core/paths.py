"""Writable, task-scoped paths for harness state files.

The serve bundle is mounted read-only, so state must go under a writable
directory.  ``HARNESS_STATE_DIR`` is available for tests and for operators who
want the JSON artifacts in a known place.
"""

from __future__ import annotations

import os
import re
import tempfile

_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")


def state_dir() -> str:
    """Return the directory used for per-task harness state."""
    explicit = os.environ.get("HARNESS_STATE_DIR")
    if explicit:
        return explicit
    home = os.environ.get("HOME") or os.environ.get("USERPROFILE")
    return home or tempfile.gettempdir()


def safe_task_id(task_id: str) -> str:
    """Return a filesystem-safe short form of ``task_id``."""
    cleaned = _SAFE.sub("_", task_id).strip("._")
    return (cleaned or "task")[:80]


def task_state_path(kind: str, task_id: str) -> str:
    """Return ``<state_dir>/<kind>-<task>.json``.

    Args:
        kind: Short file kind, for example ``blackboard`` or ``nogoods``.
        task_id: Evaluator task/session identifier.
    """
    return os.path.join(state_dir(), f"{kind}-{safe_task_id(task_id)}.json")
