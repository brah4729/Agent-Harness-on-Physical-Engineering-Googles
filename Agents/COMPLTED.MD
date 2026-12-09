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
