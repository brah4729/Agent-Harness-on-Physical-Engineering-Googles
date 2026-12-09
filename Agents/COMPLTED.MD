# Completion log

## 2026-12-09 — bare-minimum scaffold

**Status: DONE.**

### What was completed

- Scaffolded the submission layout required by `Agents/AGENTS.md`:
  `submission.yaml`, `serve.py`, `harness.py`, `core/`, `playbooks/`,
  `requirements.txt`, `pyproject.toml`, `LICENSE`, `README.md`.
- Vendored the official PLE protocol implementation
  (`taskbridge.py`, Apache-2.0) and wired `serve.py` to `harness.solve`.
- Implemented a working baseline tool-calling loop with `bash`, `read_file`,
  and `write_file`; retries, context-full shortening, wrap-up, usage reporting,
  and final-message handling.
- Implemented the five symbolic layers as small deterministic modules:
  blackboard, ATMS stale walk, pint qualitative gate, nogoods store, and CBR
  playbooks. They are gated by the required ablation flags (all default off).
- Added per-task telemetry with every field listed in `AGENTS.md`.
- Added a fake-model + fake-evaluator end-to-end test and a dependency-free
  smoke test.
- Fixed the Python pin (3.12), pinned dependencies, and validated
  `submission.yaml` with the official `kit.spec` parser.

### Verification

| Check | Result |
|---|---|
| `uv sync` (Python 3.12) | Passed; 20 packages installed. |
| `ruff check` / `ruff format --check` (excluding vendored `taskbridge.py`) | Passed. |
| `uv run python -m compileall` | Passed. |
| `uv run python tests/smoke.py` | Passed: blackboard/ATMS, gate conversion + bounds, nogoods safety, telemetry, real WebSocket handshake. |
| `uv run python tests/e2e_fake_model.py` | Passed: 2 model calls, `write_file` request over the protocol, `done` with summary, usage frames, telemetry record. |
| Official `kit.spec` parse of `submission.yaml` | Valid: `symbolic-blackboard`, `gemini-3.8-flash`. |

### Not run (environment limits)

- `python -m kit check` — requires Linux + Docker; this machine is Windows with
  no Docker, and the kit imports Linux-only `fcntl`.
- `eval/run.py` on the 29 dev tasks and `kit artifacts` — requires Docker, the
  gated Hugging Face dataset, and a Google Cloud model proxy.
- `artifacts/` is therefore not generated yet.

### Next

See `Agents/CONTEXT.md` for the prioritized handoff: baseline dev-set run,
blackboard/nogood integration, ablations, artifacts, figures, and writeup.

## 2026-12-09 — PLE.md review + MCP app-server support

**Status: DONE.**

### What was completed

- Read the participant-provided `Agents/PLE.md` and reconciled it with the
  existing scaffold. It is now the authoritative build/check workflow in
  `Agents/CONTEXT.md` (current 8-model roster, kit stages, dev-artifact/commit
  rules, and high-scoring behavior).
- Added compact MCP support to `harness.py` for tasks that advertise
  `mcp_servers`:
  - `mcp_list` discovers tools, filters by keyword, returns at most 5 names by
    default (10 max), and includes `input_schema` only for matching tools. This
    avoids dumping catalogs that can exceed 500 KB.
  - `mcp_call(server?, tool, arguments)` invokes a tool with a JSON object;
    clients and the MCP handshake are cached per task.
  - The system prompt now names the available app servers and tells the model
    to discover tools instead of guessing.
- Changed tool-call logging to non-content metadata (paths, sizes, blackboard
  keys, MCP server/tool names) to honor PLE.md's "never log task content" rule.
- Improved `BASE_SYSTEM` with PLE.md's high-scoring behavior: inspect the
  workdir first, read the full instruction/files, write an initial deliverable
  early, refine it, match exact paths/formats, reopen files, and summarize.
- Added `tests/e2e_mcp.py`, which exercises the full path through
  `taskbridge.MCPClient` and the `http` protocol request against a fake MCP
  server (`initialize`, `notifications/initialized`, `tools/list`,
  `tools/call`).
- Excluded the vendored `taskbridge.py` from ruff formatting/linting so it
  stays verbatim; benchmarked against `ruff@0.17.6`.

### Verification

| Check | Result |
|---|---|
| `ruff@0.17.6 check .` | Passed. |
| `ruff@0.17.6 format --check .` | Passed; 22 files already formatted. |
| `python -m compileall` | Passed. |
| `python tests/smoke.py` | Passed; all unit tests and the real WebSocket handshake. |
| `python tests/e2e_fake_model.py` | Passed; 2 calls, 200 input / 40 output tokens. |
| `python tests/e2e_mcp.py` | Passed; 3 calls, 300 input / 60 output tokens, all four MCP methods observed. |

### Not run (environment limits)

- Real task-container MCP servers and a large (>500 KB) catalog.
- Official `kit check`, the 29-task dev run, and `artifacts/` generation still
  require Linux + Docker and the gated dataset/model proxy.

### Next

Run the baseline dev set, then test MCP against a real app-server task. See
`Agents/CONTEXT.md` Section 7.

## 2026-12-10 — six-hour hardening: checkpoint, ledger, watchdog, finish gate

**Status: DONE locally; changes are uncommitted and the official container
checks are blocked by the Windows/no-Docker environment.**

### What was completed

- Made the system prompt static. `build_system(session, discipline)` composes
  `BASE_SYSTEM`, MCP instructions, and the optional CBR playbook once; it no
  longer accepts or embeds blackboard/nogood state. Mutable state is appended as
  an immutable `<harness_state>` snapshot on the latest tool result, so old
  snapshots are not rewritten outside the emergency shortening path.
- Added proactive checkpoint compaction in `core/compaction.py`:
  - Trigger after a minimum of 6 turns at ~70k reported input tokens or 20
    turns.
  - Flush unrecorded facts first (up to 3 model calls).
  - Keep the last 4 tool turns, replace older raw output with one checkpoint,
    and fold it into the task user message to preserve role alternation.
  - Defer if history did not shrink; retain emergency context-full shortening.
- Added a file ledger to `core/blackboard.py`: path ->
  `{status, revision, note, reads, writes, size, last_turn}`. Native
  `read_file`/`write_file` update it automatically; `blackboard action=file`
  and `action=files` cover bash/MCP reads and filters.
- Added `core/watchdog.py` (zero model calls):
  - Same failing bash command twice -> alert and deterministic
    `command_failure` nogood when `ENABLE_NOGOODS=1` (hashed key; raw command
    is not persisted in the nogood or evaluator log).
  - Same file read 3x -> repeated-read alert.
  - No write at 15 min / 8 turns -> nudge; later write-gap nudge.
  - 25/50/75% elapsed-time milestone nudges.
  - Successful writes, registered deliverables, and write-like MCP calls count
    as progress.
- Added a pre-`done` finish gate: stale parameters, open clashes, and
  missing/empty/non-regular registered deliverables bounce the answer back with
  exact deficits. Capped at 2 bounces; bypassed in the last 6 minutes.
  `blackboard action=resolve` and `action=drop` prevent deadlock.
- Added task-scoped writable state paths in `core/paths.py`
  (`HARNESS_STATE_DIR` or `$HOME`). Blackboard and nogood saves are best-effort
  and never fail a task on a read-only bundle.
- Expanded telemetry with `cache_read_tokens`, `checkpoints`,
  `checkpoint_tokens_saved`, `watchdog_nudges`, `repeat_bash_failures`,
  `repeated_reads`, `done_gate_bounces`, `finish_verified`, `files_tracked`,
  and `state_chars`.
- Added `tests/e2e_safeguards.py` and `tests/e2e_checkpoint.py`; expanded
  `tests/smoke.py` to cover the ledger, watchdog/nogood integration, finish
  gate, compaction, static prompt, cache-marker limit, safe saves, and path
  sanitization.
- Updated `README.md` and `Agents/CONTEXT.md` with the new architecture,
  environment variables, state locations, verification results, and remaining
  environment blockers.

### Verification

| Check | Result |
|---|---|
| `uvx ruff@0.17.6 check .` | Passed. |
| `uvx ruff@0.17.6 format --check .` | Passed; 27 files already formatted. |
| `python -m compileall -q core harness.py serve.py tests` | Passed. |
| `python tests/smoke.py` | Passed; all unit checks and WebSocket handshake. |
| `python tests/e2e_fake_model.py` | Passed; 2 calls, 200 input / 40 output tokens. |
| `python tests/e2e_mcp.py` | Passed; 3 calls, 300 input / 60 output tokens, all four MCP methods. |
| `python tests/e2e_safeguards.py` | Passed; 4 calls, 1 gate bounce, `finish_verified=true`, `files_tracked=1`, `state_chars=392`. |
| `python tests/e2e_checkpoint.py` | Passed; 8 calls, `checkpoints=1`, `checkpoint_tokens_saved=335`, `finish_verified=true`. |
| Local tag `v0.1.0` | Verified: peeled commit `6f0e6f3`; `origin` has the same tag at that commit. |

### Not run (environment limits)

- Official `kit check`, the 29-task dev run, and `artifacts/` generation still
  require Linux + Docker and the gated dataset/model proxy. This Windows host
  has no Docker; WSL Kali also has no Docker.
- Real task-container MCP behavior and a >500 KB tool catalog.
- Real prompt-cache/cost improvement. Local fake runs report
  `cache_read_tokens=0`, and the checkpoint e2e test uses the turn trigger, not
  the 70k-token trigger.
- Multi-hour watchdog and finish-gate behavior under a real six-hour task.

### Release state and next

- The hardening is in the working tree only. `v0.1.0` still points at the
  pre-hardening scaffold commit `6f0e6f3`; do not move it. A new milestone tag
  must wait for a commit that contains the hardening and the user's commit/tag
  decision.
- Next: commit when the user asks, then run the baseline dev set and real MCP
  task on Linux + Docker; verify the 70k checkpoint path and cache savings;
  generate and validate `artifacts/`; then create the final release tag. See
  `Agents/CONTEXT.md` Section 7.
