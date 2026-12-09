"""Append-only nogood memory.

Inspired by Stallman & Sussman (1977): remember a bad state so the agent does
not oscillate back into it. The safety rule is strict -- only deterministic
verifier failures may be recorded. Fuzzy qualitative warnings or the model's
own self-reflection must never become a hard nogood.

The store is a JSON list of small records in ``nogoods.json``. Entries are
deduplicated by (kind, key, detail) so repeated identical failures do not
flood the prompt.
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any

# Deterministic, verifier-produced failures only.
DETERMINISTIC_FAILURES = frozenset(
    {
        "ifc_clash",
        "code_table_violation",
        "schema_failure",
        "solver_divergence",
        "verifier_rejection",
        "geometry_check_failure",
    }
)

# Fuzzy or model-asserted reasons that must never create a hard nogood.
FUZZY_FAILURES = frozenset(
    {
        "qualitative_warning",
        "self_reflection",
        "uncertainty",
        "model_opinion",
        "low_confidence",
    }
)


def _signature(kind: str, key: str | None, detail: str) -> str:
    """Stable short hash used to deduplicate entries."""
    payload = "\x1f".join((kind, key or "", detail))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


class NogoodStore:
    """Persistent, append-only set of deterministic failure states."""

    def __init__(self, path: str = "nogoods.json") -> None:
        self.path = path
        self.entries: list[dict[str, Any]] = self._load()
        self.blocks = 0

    def _load(self) -> list[dict[str, Any]]:
        try:
            with open(self.path, encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def _save(self) -> None:
        tmp = f"{self.path}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(self.entries, handle, indent=2)
        os.replace(tmp, self.path)

    def record(
        self,
        failure_kind: str,
        detail: str,
        *,
        key: str | None = None,
        evidence: str | None = None,
    ) -> dict[str, Any]:
        """Record one deterministic failure.

        Args:
            failure_kind: One of :data:`DETERMINISTIC_FAILURES`.
            detail: Short, reproducible description of the failure.
            key: Optional affected parameter or object.
            evidence: Optional verifier output path or hash.

        Returns:
            The stored record (an existing one when deduplicated).

        Raises:
            ValueError: If ``failure_kind`` is not a deterministic verifier
                failure. This is the safety rail, not a suggestion.
        """
        if failure_kind in FUZZY_FAILURES or failure_kind not in DETERMINISTIC_FAILURES:
            raise ValueError(
                f"{failure_kind!r} is not a deterministic verifier failure; "
                "qualitative warnings and self-reflection must not become hard nogoods"
            )
        signature = _signature(failure_kind, key, detail)
        for entry in self.entries:
            if entry.get("signature") == signature:
                return entry
        entry = {
            "signature": signature,
            "kind": failure_kind,
            "key": key,
            "detail": detail[:2000],
            "evidence": evidence,
        }
        self.entries.append(entry)
        self._save()
        return entry

    def render(self, limit: int = 20) -> str:
        """Render the newest nogoods as an advisory prompt block."""
        if not self.entries:
            return ""
        self.blocks += 1
        lines = [
            "Known deterministic failures from earlier attempts (do not repeat):"
        ]
        for entry in self.entries[-limit:]:
            where = f" [{entry['key']}]" if entry.get("key") else ""
            lines.append(f"- ({entry['kind']}){where} {entry['detail']}")
        return "\n".join(lines)
