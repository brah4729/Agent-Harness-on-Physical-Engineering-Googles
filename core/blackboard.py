"""Shared blackboard: verified parameters, constraints, clashes, deliverables.

The blackboard is the single structured state for one task. Raw tool output is
not stored here; callers keep a compact slice (``Blackboard.slice``) and prune
the raw dump from the conversation. Inspired by Nii (1986) and Sriram &
Fenves, but deliberately flat: one Pydantic-validated JSON document, no nested
workspaces and no bookkeeping trees.
"""

from __future__ import annotations

import json
import os
from typing import Any

from pydantic import BaseModel, Field


class Param(BaseModel):
    """One verified parameter with its provenance."""

    value: Any
    unit: str | None = None
    source_file: str | None = None
    revision: str | None = None
    depends_on: list[str] = Field(default_factory=list)
    stale: bool = False
    note: str | None = None


class Blackboard(BaseModel):
    """Pydantic-validated shared state for one task."""

    task_id: str = ""
    discipline: str = "generic"
    params: dict[str, Param] = Field(default_factory=dict)
    open_clashes: list[str] = Field(default_factory=list)
    deliverables: dict[str, str] = Field(default_factory=dict)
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
    ) -> Param:
        """Insert or replace a parameter and return the stored record."""
        param = Param(
            value=value,
            unit=unit,
            source_file=source_file,
            revision=revision,
            depends_on=list(depends_on or []),
            note=note,
        )
        self.params[key] = param
        return param

    def get_param(self, key: str) -> Param | None:
        """Return the parameter named ``key``, or ``None``."""
        return self.params.get(key)

    def note_clash(self, text: str) -> None:
        """Record an unresolved constraint clash."""
        self.open_clashes.append(text)

    def resolve_clash(self, text: str) -> bool:
        """Remove a clash; return whether it was present."""
        if text in self.open_clashes:
            self.open_clashes.remove(text)
            return True
        return False

    def set_deliverable(self, path: str, status: str) -> None:
        """Record the status (for example ``written``) of a deliverable path."""
        self.deliverables[path] = status

    def slice(self, max_params: int = 60) -> dict[str, Any]:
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
            params[key] = entry
        return {
            "params": params,
            "open_clashes": self.open_clashes,
            "deliverables": self.deliverables,
        }

    def save(self, path: str = "blackboard.json") -> None:
        """Atomically write the blackboard as JSON."""
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(self.model_dump(), handle, indent=2, default=str)
        os.replace(tmp, path)

    @classmethod
    def load(cls, path: str = "blackboard.json") -> "Blackboard":
        """Load a blackboard from JSON, or return an empty one if missing."""
        try:
            with open(path, encoding="utf-8") as handle:
                return cls.model_validate(json.load(handle))
        except (OSError, ValueError):
            return cls()
