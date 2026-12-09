"""Shared blackboard: verified parameters, constraints, clashes, deliverables.

The blackboard is the single structured state for one task. Raw tool output is
not stored here; callers keep a compact slice (``Blackboard.slice``) and prune
the raw dump from the conversation. Inspired by Nii (1986) and Sriram &
Fenves, but deliberately flat: one Pydantic-validated JSON document, no nested
workspaces and no bookkeeping trees.

The ``files`` map is a lightweight spatial ledger.  It records which documents
were inspected, written, superseded, or registered as deliverables.  The
harness updates it automatically for the native ``read_file``/``write_file``
tools; other readers (bash, MCP) can be recorded explicitly with the
``blackboard action=file`` tool action.
"""

from __future__ import annotations

import json
import os
from typing import Any

from pydantic import BaseModel, Field

FILE_STATUSES = ("inspected", "written", "deliverable", "superseded")


class Param(BaseModel):
    """One verified parameter with its provenance."""

    value: Any
    unit: str | None = None
    source_file: str | None = None
    revision: str | None = None
    depends_on: list[str] = Field(default_factory=list)
    stale: bool = False
    note: str | None = None
    updated_turn: int = 0


class FileRecord(BaseModel):
    """One file touched during the task."""

    status: str = "inspected"
    revision: str | None = None
    note: str | None = None
    reads: int = 0
    writes: int = 0
    size: int | None = None
    last_turn: int = 0


class Blackboard(BaseModel):
    """Pydantic-validated shared state for one task."""

    task_id: str = ""
    discipline: str = "generic"
    params: dict[str, Param] = Field(default_factory=dict)
    open_clashes: list[str] = Field(default_factory=list)
    deliverables: dict[str, str] = Field(default_factory=dict)
    files: dict[str, FileRecord] = Field(default_factory=dict)
    prunes: int = 0

    def set_param(
        self,
        key: str,
        value: Any,
        *,
        unit: str | None = None,
        source_file: str | None = None,
        revision: str | None = None,
        depends_on: list[str] | None = None,
        note: str | None = None,
        turn: int = 0,
    ) -> Param:
        """Insert or replace a parameter and return the stored record."""
        param = Param(
            value=value,
            unit=unit,
            source_file=source_file,
            revision=revision,
            depends_on=list(depends_on or []),
            note=note,
            updated_turn=turn,
        )
        self.params[key] = param
        if source_file:
            self.touch_file(
                source_file,
                revision=revision,
                turn=turn,
            )
        return param

    def get_param(self, key: str) -> Param | None:
        """Return the parameter named ``key``, or ``None``."""
        return self.params.get(key)

    def drop_param(self, key: str) -> Param | None:
        """Remove a parameter and return it, if it existed."""
        return self.params.pop(key, None)

    def note_clash(self, text: str) -> None:
        """Record an unresolved constraint clash."""
        self.open_clashes.append(text)

    def resolve_clash(self, text: str) -> bool:
        """Remove a clash; return whether it was present."""
        if text in self.open_clashes:
            self.open_clashes.remove(text)
            return True
        return False

    def set_deliverable(self, path: str, status: str, turn: int = 0) -> None:
        """Record a deliverable and mark its file-ledger entry."""
        self.deliverables[path] = status
        self.touch_file(path, status="deliverable", turn=turn)

    def touch_file(
        self,
        path: str,
        *,
        read: bool = False,
        write: bool = False,
        status: str | None = None,
        revision: str | None = None,
        note: str | None = None,
        size: int | None = None,
        turn: int = 0,
    ) -> FileRecord:
        """Create or update the ledger entry for ``path``.

        Explicit ``status`` wins.  Otherwise writes mark a file ``written``
        (unless it is already a registered deliverable), reads mark it
        ``inspected`` (unless it is already a deliverable or superseded), and
        an existing status is preserved.
        """
        if status is not None and status not in FILE_STATUSES:
            raise ValueError(f"unknown file status {status!r}; choose {FILE_STATUSES}")
        current = self.files.get(path)
        reads = (current.reads if current else 0) + int(read)
        writes = (current.writes if current else 0) + int(write)
        if status is not None:
            new_status = status
        elif write:
            new_status = "deliverable" if current and current.status == "deliverable" else "written"
        elif read:
            new_status = (
                current.status
                if current and current.status in ("deliverable", "written", "superseded")
                else "inspected"
            )
        else:
            new_status = current.status if current else "inspected"
        record = FileRecord(
            status=new_status,
            revision=revision if revision is not None else (current.revision if current else None),
            note=note if note is not None else (current.note if current else None),
            reads=reads,
            writes=writes,
            size=size if size is not None else (current.size if current else None),
            last_turn=turn or (current.last_turn if current else 0),
        )
        self.files[path] = record
        return record

    def files_slice(
        self,
        *,
        max_files: int = 80,
        query: str | None = None,
        status: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Return a compact file ledger, optionally filtered."""
        needle = (query or "").lower()
        out: dict[str, dict[str, Any]] = {}
        for path, record in self.files.items():
            if needle and needle not in path.lower():
                continue
            if status and record.status != status:
                continue
            entry: dict[str, Any] = {"status": record.status}
            if record.revision:
                entry["revision"] = record.revision
            if record.note:
                entry["note"] = record.note[:200]
            if record.reads:
                entry["reads"] = record.reads
            if record.writes:
                entry["writes"] = record.writes
            if record.size is not None:
                entry["size"] = record.size
            if record.last_turn:
                entry["last_turn"] = record.last_turn
            out[path] = entry
            if len(out) >= max_files:
                break
        return out

    def recent_files(self, limit: int = 8) -> dict[str, dict[str, Any]]:
        """Return the most recently touched file entries."""
        ordered = sorted(self.files.items(), key=lambda item: item[1].last_turn, reverse=True)
        out: dict[str, dict[str, Any]] = {}
        for path, record in ordered[:limit]:
            entry: dict[str, Any] = {"status": record.status}
            if record.revision:
                entry["revision"] = record.revision
            if record.note:
                entry["note"] = record.note[:200]
            out[path] = entry
        return out

    def slice(self, max_params: int = 60, max_files: int = 80) -> dict[str, Any]:
        """Return a compact, prompt-sized view of the blackboard."""
        params = {}
        for key, param in list(self.params.items())[:max_params]:
            entry: dict[str, Any] = {"value": param.value}
            if param.unit:
                entry["unit"] = param.unit
            if param.source_file:
                entry["source_file"] = param.source_file
            if param.revision:
                entry["revision"] = param.revision
            if param.depends_on:
                entry["depends_on"] = param.depends_on
            if param.stale:
                entry["stale"] = True
            if param.note:
                entry["note"] = param.note
            if param.updated_turn:
                entry["updated_turn"] = param.updated_turn
            params[key] = entry
        return {
            "params": params,
            "open_clashes": self.open_clashes,
            "deliverables": self.deliverables,
            "files": self.files_slice(max_files=max_files),
        }

    def save(self, path: str | None = None) -> bool:
        """Atomically write the blackboard; never turn a task into a failure."""
        target = path or "blackboard.json"
        try:
            directory = os.path.dirname(os.path.abspath(target))
            os.makedirs(directory, exist_ok=True)
            tmp = f"{target}.tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(self.model_dump(), handle, indent=2, default=str)
            os.replace(tmp, target)
            return True
        except OSError:
            return False

    @classmethod
    def load(cls, path: str = "blackboard.json") -> Blackboard:
        """Load a blackboard from JSON, or return an empty one if missing."""
        try:
            with open(path, encoding="utf-8") as handle:
                return cls.model_validate(json.load(handle))
        except (OSError, ValueError):
            return cls()
