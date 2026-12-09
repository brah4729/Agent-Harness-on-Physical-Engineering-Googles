"""Deterministic progress watchdog.

No model calls live here.  The watchdog only counts events the harness can
observe directly:

* identical shell commands that fail more than once,
* repeated reads of the same file,
* long periods with no ``write_file`` call,
* elapsed-time milestones.

Its output is a short list of alerts that the harness puts in the state block
attached to the latest tool result.  The block is advisory and is not part of
the static system prompt, so a fresh warning does not rewrite the stable prompt
prefix.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass
class Watchdog:
    """Counters and pacing rules for one task."""

    started: float = field(default_factory=time.monotonic)
    budget_sec: float | None = None
    turn: int = 0
    writes: int = 0
    last_write_turn: int = 0
    last_write_at: float = field(default_factory=time.monotonic)

    initial_write_sec: float = 900.0
    initial_write_turns: int = 8
    write_gap_sec: float = 1200.0
    write_gap_turns: int = 20

    bash_failures: dict[str, tuple[int, int]] = field(default_factory=dict)
    read_counts: dict[str, int] = field(default_factory=dict)
    milestones_seen: set[int] = field(default_factory=set)
    _seen_alerts: set[str] = field(default_factory=set, repr=False)
    nudges: int = 0

    def mark_turn(self) -> int:
        """Advance the model-turn counter and return the new value."""
        self.turn += 1
        return self.turn

    def elapsed(self, now: float | None = None) -> float:
        """Seconds since the task started."""
        return max(0.0, (time.monotonic() if now is None else now) - self.started)

    def note_bash(self, command: str, exit_code: int) -> tuple[bool, int]:
        """Record one shell result; return ``(repeat_failure, failure_count)``.

        A success clears the history for that exact command so a later clean
        run does not leave a permanent nogood behind.
        """
        key = command.strip()
        if not key:
            return False, 0
        if exit_code == 0:
            self.bash_failures.pop(key, None)
            return False, 0
        count, _ = self.bash_failures.get(key, (0, exit_code))
        count += 1
        self.bash_failures[key] = (count, exit_code)
        return count >= 2, count

    def note_read(self, path: str) -> int:
        """Record a successful read and return the new count for that path."""
        count = self.read_counts.get(path, 0) + 1
        self.read_counts[path] = count
        return count

    def note_write(self, path: str, now: float | None = None) -> None:
        """Record a successful write and clear that path's read counter."""
        self.writes += 1
        self.last_write_turn = self.turn
        self.last_write_at = time.monotonic() if now is None else now
        self.read_counts.pop(path, None)

    def _milestone_alerts(self, elapsed: float) -> list[tuple[int, str]]:
        if not self.budget_sec or self.budget_sec <= 0:
            return []
        percent = 100.0 * elapsed / self.budget_sec
        out: list[tuple[int, str]] = []
        for milestone in (25, 50, 75):
            if percent >= milestone and milestone not in self.milestones_seen:
                self.milestones_seen.add(milestone)
                out.append(
                    (
                        milestone,
                        (
                            f"MILESTONE {milestone}%: save the current work to the exact "
                            "deliverable path, reopen it, and verify it before doing more research."
                        ),
                    )
                )
        return out

    def alerts(
        self,
        *,
        time_left: float | None = None,
        now: float | None = None,
    ) -> list[str]:
        """Return the current deterministic alerts, newest priority first."""
        current = time.monotonic() if now is None else now
        elapsed = self.elapsed(current)
        pairs: list[tuple[str, str]] = []

        for command, (count, exit_code) in self.bash_failures.items():
            if count >= 2:
                short = " ".join(command.split())[:120]
                pairs.append(
                    (
                        f"bash:{command}",
                        (
                            f"REPEAT BASH FAILURE (exit {exit_code}, {count}x): {short} -- "
                            "do not run it unchanged; inspect the error and change approach."
                        ),
                    )
                )

        for path, count in self.read_counts.items():
            if count >= 3:
                pairs.append(
                    (
                        f"read:{path}",
                        (
                            f"REPEATED READ ({count}x): {path} -- read a specific section "
                            "instead of loading the whole file again."
                        ),
                    )
                )

        if self.writes == 0 and (
            elapsed >= self.initial_write_sec or self.turn >= self.initial_write_turns
        ):
            pairs.append(
                (
                    "write:initial",
                    (
                        "NO DELIVERABLE WRITTEN YET: write a minimal valid file to the exact "
                        "requested path now, then refine it. Do not spend the next hour "
                        "researching."
                    ),
                )
            )
        elif self.writes > 0:
            since_sec = current - self.last_write_at
            since_turns = self.turn - self.last_write_turn
            if (time_left is None or time_left > 300) and (
                since_sec >= self.write_gap_sec or since_turns >= self.write_gap_turns
            ):
                pairs.append(
                    (
                        "write:gap",
                        (
                            f"NO WRITE FOR {int(since_sec // 60)} min / {since_turns} turns: "
                            "save the current work to the deliverable path and verify it."
                        ),
                    )
                )

        for milestone, text in self._milestone_alerts(elapsed):
            pairs.append((f"milestone:{milestone}", text))

        keys = {key for key, _ in pairs}
        self.nudges += len(keys - self._seen_alerts)
        self._seen_alerts = keys
        return [text for _, text in pairs[:6]]
