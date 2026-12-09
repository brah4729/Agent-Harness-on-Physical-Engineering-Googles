"""Per-task telemetry for the Stage 1 ablation matrix.

Every task run writes ``trace_metrics.json`` with the fields the competition
writeup needs (score is filled in offline by the grader). In the serve
container ``/opt/harness`` is read-only, so the default location is ``$HOME``
(or the system temp directory); ``TRACE_METRICS_PATH`` overrides it.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from typing import Any


def default_path() -> str:
    """Return a writable default path for ``trace_metrics.json``."""
    explicit = os.environ.get("TRACE_METRICS_PATH")
    if explicit:
        return explicit
    home = os.environ.get("HOME") or os.environ.get("USERPROFILE")
    return os.path.join(home or tempfile.gettempdir(), "trace_metrics.json")


class Telemetry:
    """Mutable counters for one task, serialized at the end of the run."""

    def __init__(
        self,
        task_id: str,
        discipline: str = "generic",
        model_api: str = "",
        path: str | None = None,
    ) -> None:
        self.path = path or default_path()
        self.started = time.monotonic()
        self.data: dict[str, Any] = {
            "task_id": task_id,
            "discipline": discipline,
            "model_api": model_api,
            "score": None,
            "runtime_sec": 0.0,
            "tokens_in": 0,
            "tokens_out": 0,
            "cache_read_tokens": 0,
            "est_cost_usd": 0.0,
            "blackboard_prunes": 0,
            "atms_stale_invalidations": 0,
            "qualitative_gate_catches": 0,
            "nogood_blocks": 0,
            "checkpoints": 0,
            "checkpoint_tokens_saved": 0,
            "watchdog_nudges": 0,
            "repeat_bash_failures": 0,
            "repeated_reads": 0,
            "done_gate_bounces": 0,
            "finish_verified": False,
            "files_tracked": 0,
            "state_chars": 0,
            "failure_tag": "unknown",
        }

    def bump(self, field: str, amount: int = 1) -> None:
        """Increment one numeric counter."""
        self.data[field] = int(self.data.get(field) or 0) + amount

    def fill(self, **values: Any) -> None:
        """Set several telemetry fields at once."""
        for key, value in values.items():
            if key in self.data:
                self.data[key] = value

    def finish(self, failure_tag: str = "ok") -> dict[str, Any]:
        """Finalize runtime/tag, write the JSON file, and return the record."""
        self.data["runtime_sec"] = round(time.monotonic() - self.started, 3)
        self.data["failure_tag"] = failure_tag
        try:
            directory = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(directory, exist_ok=True)
            tmp = f"{self.path}.tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(self.data, handle, indent=2, default=str)
            os.replace(tmp, self.path)
        except OSError:
            # Telemetry must never turn a working task into a failed one.
            pass
        return self.data

    def log_line(self) -> str:
        """Return a single-line JSON record for the evaluator log."""
        return "TRACE_METRICS " + json.dumps(self.data, sort_keys=True)
