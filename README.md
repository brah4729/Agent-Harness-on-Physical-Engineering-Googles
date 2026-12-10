# PLE symbolic blackboard harness

An autonomous engineering-agent harness for
[Physical-Engineering's Last Exam (PLE)](https://github.com/google-research/ple).
It is a WebSocket server (`serve.py`) that drives a sponsored `google-cloud/*`
model through engineering tasks in an isolated task container. Five small
deterministic symbolic layers are available as ablation flags. Proactive
compaction, state snapshots, and the progress watchdog are always-on core
behavior; the file ledger and finish gate activate with the blackboard layer.

## Layout

```
submission.yaml            model_api + install/serve commands
serve.py                   WebSocket endpoint; hands each task to harness.solve
harness.py                 Main tool-calling loop, safeguards, and ablation flags
taskbridge.py              Vendored Apache-2.0 PLE protocol implementation
core/
  llm.py                   Unified OpenAI-compatible client + token/cost accounting
  blackboard.py            Pydantic state: params, clashes, deliverables, file ledger
  atms.py                  Provenance dependency walk -> STALE flags
  qualitative_gate.py      Zero-token pint unit/plausibility checks
  nogoods.py               Append-only deterministic failure memory
  compaction.py            Checkpoint construction and history compaction
  watchdog.py              Zero-LLM-call progress counters and nudges
  paths.py                 Task-scoped writable state paths
  telemetry.py             Per-task trace_metrics.json
playbooks/                 Advisory CBR checklists per discipline
tests/smoke.py             Unit + WebSocket smoke tests (no API key)
tests/e2e_fake_model.py    Full loop against a fake model and evaluator
tests/e2e_mcp.py           MCP discovery/call loop against a fake MCP server
tests/e2e_safeguards.py    File ledger, state block, and finish-gate bounce
tests/e2e_checkpoint.py    Scheduled flush + history compaction
Agents/                    Competition rules, handoff context, completion log
```

## Long-run safeguards

### Static prompt + append-only state

`BASE_SYSTEM`, the optional CBR playbook, and the MCP instructions are
composed once per task by `build_system()`. Mutable blackboard, file-ledger,
nogood, and watchdog state is **not** put in that system prompt. Instead, after
each tool turn the harness appends a compact `<harness_state>` snapshot to the
latest tool result (max 3,000 chars by default). A snapshot is frozen into its
message when created; outside the emergency full-context shortening path it is
never rewritten, so the stable transcript prefix stays byte-identical. The
checkpoint is the only planned bulk prefix-cache break.

### Proactive checkpoint compaction

After a minimum of 6 model turns, the harness checkpoints when either the last
provider-reported prompt size reaches 70k input tokens or 20 turns have elapsed.
Before compacting it makes up to three short flush calls so the model can record
unrecorded facts in the blackboard (or in its summary when the blackboard is
disabled). Older raw tool turns are replaced by one checkpoint, while the last
four tool turns are kept. The checkpoint is folded into the existing task user
message to preserve user/assistant alternation. If history does not shrink, the
checkpoint is deferred; if the model reports a full context window, the old
reactive middle-cut path remains as a last resort.

### File ledger

The blackboard now has a `files` map: path -> status/revision/note plus read,
write, size, and last-turn counters. `read_file` and `write_file` update it
automatically; `blackboard action=file` records a path/status/revision/note
(use `status=inspected` for a bash or MCP read), and `action=files` returns the
ledger. Paths are normalized against the task workdir so relative and absolute
aliases share one row.

### Progress watchdog

The watchdog makes no model calls. It emits short deterministic alerts for:

- the same failing bash command run twice (and records a `command_failure`
  nogood when `ENABLE_NOGOODS=1`),
- the same file read three times,
- no write after 15 minutes or 8 turns (and a later write-gap alert),
- 25%, 50%, and 75% of the task-time budget.

Successful native writes, registered deliverables, and successful write-like
MCP calls count as progress. Alerts appear in the state block.

### Finish gate

When the blackboard is enabled, a final assistant answer is checked before the
harness sends `done`:

- no parameter may remain `STALE`,
- no clash may remain open,
- every registered deliverable must exist as a non-empty regular file.

A blocked finish is returned to the model with the exact deficits. The gate
allows two bounces by default, so a bug cannot trap the task forever; it is
bypassed during the last six minutes. `blackboard action=resolve` and
`action=drop` let the model clear obsolete gate conditions.

### State locations

The serve bundle is read-only. Task state is written to `HARNESS_STATE_DIR` when
set, otherwise to `$HOME` (or the system temp directory):

- `blackboard-<safe-task-id>.json`
- `nogoods-<safe-task-id>.json`
- `trace_metrics.json` (override with `TRACE_METRICS_PATH`)

Blackboard and nogood saves are best-effort: a read-only or unavailable path
never turns a working task into a failure.

## Task app servers (MCP)

When a task advertises `mcp_servers`, the harness exposes two compact meta-tools
rather than injecting a catalog that can exceed 500 KB:

- `mcp_list` discovers tools and can filter by keyword; matching tools include
  their input schemas.
- `mcp_call` invokes one tool with a JSON object of arguments.

Clients and the MCP handshake are cached for the task. MCP is always enabled for
tasks with app servers; it is not one of the ablation flags.

## Ablation flags

All default to the baseline (disabled):

| Flag | Layer |
|---|---|
| `ENABLE_BLACKBOARD` | Blackboard tool, file ledger, blackboard fields in state snapshots, finish gate |
| `ENABLE_QUAL_GATE` | `check_value` tool backed by pint |
| `ENABLE_ATMS` | Provenance dependency walk and STALE invalidation |
| `ENABLE_NOGOODS` | Deterministic failure memory (including repeated bash failures) |
| `ENABLE_CBR` | Discipline playbook in the static prompt |

## Configuration

The evaluator injects `MODEL_BASE_URL`, `MODEL_API_KEY`, and `MODEL_NAME`; local
runs can point them at any OpenAI-compatible endpoint. Safeguard knobs:

| Variable | Default | Meaning |
|---|---|---|
| `CHECKPOINT_INPUT_TOKENS` | `70000` | Prompt-size trigger |
| `CHECKPOINT_TURNS` | `20` | Turn trigger |
| `CHECKPOINT_MIN_TURNS` | `6` | Minimum turns between checkpoints |
| `CHECKPOINT_KEEP_TURNS` | `4` | Recent tool turns kept after compaction |
| `CHECKPOINT_FLUSH_CALLS` | `3` | Max flush calls before compaction |
| `MAX_DONE_BOUNCES` | `2` | Finish-gate bounces before accepting |
| `STATE_MAX_CHARS` | `3000` | Max characters per state snapshot |
| `HARNESS_STATE_DIR` | `$HOME` | Writable task-state directory |
| `TRACE_METRICS_PATH` | `$HOME/trace_metrics.json` | Telemetry output |

## Quick start (local dev)

The runtime needs Python 3.12:

```bash
uv venv --python 3.12 .venv312
uv pip install --python .venv312/bin/python -r requirements.txt
.venv312/bin/python tests/smoke.py
.venv312/bin/python tests/e2e_fake_model.py
.venv312/bin/python tests/e2e_mcp.py
.venv312/bin/python tests/e2e_safeguards.py
.venv312/bin/python tests/e2e_checkpoint.py
```

On NixOS, uv's generic Python build cannot start; pass a Nix store Python 3.12
to `uv venv --python` instead. On Windows, set
`$env:UV_PROJECT_ENVIRONMENT = ".venv312"` before `uv sync`.

Static checks:

```bash
uvx ruff@0.17.6 check .
uvx ruff@0.17.6 format --check .
```

Start the server locally with:

```bash
PORT=8765 MODEL_NAME=local-dev uv run python serve.py
```

## Submission checks

Run from a clone of `google-research/ple` (Linux + Docker required):

```bash
uv run python -m kit check ../harness --cancel-test
uv run python eval/run.py ../harness
uv run python -m kit artifacts ../harness
```

On 2026-12-10, `kit check --cancel-test` passed on Linux + Docker: the bundle
was 115 MiB, and the build, model, listen, smoke, MCP, and cancel stages all
passed. The model stage used a deterministic local OpenAI-compatible stand-in,
not Gemini, so sponsored-model compatibility, prompt caching, cost, and answer
quality still need a proxy-backed dev run. `eval/run.py` and `artifacts/`
generation also need the gated Hugging Face dev-set dataset. The local
fake-model/fake-evaluator suite passes on Linux with Python 3.12.
