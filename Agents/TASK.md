# task.md — Pre-Live-Run Hardening Queue

**Baseline commit:** `1e7c548` (`prod`)  
**Goal:** Close all remaining code and reproducibility gaps before running the 29-task dev baseline against a live `google-cloud/*` model proxy.

**Status: ALL SIX TASKS DONE** on 2026-12-10. See `Agents/COMPLTED.MD` for the
verification table and `Agents/CONTEXT.md` for the current implementation state.

---

## Hard Constraints (Do Not Violate)

- **Do not edit `taskbridge.py`** (vendored verbatim from `google-research/ple`, excluded from `ruff`).
- **Keep `build_system()` static.** Never inject blackboard, file ledger, nogood, or watchdog state into the system prompt; mutable state must stay in append-only `<harness_state>` blocks on tool results.
- **Never log task content.** Only log non-content metadata (paths, sizes, blackboard keys, MCP server/tool names, hashed nogood keys).
- **Never retry HTTP 400 errors** in `core/llm.py`.
- **Keep runtime dependencies lean.** Do not add `matplotlib`, `pandas`, or plotting libraries to `pyproject.toml` or `requirements.txt` (target bundle < 250 MB, runtime RAM < 300 MB).
- **No secrets or `.env` files.** Always read model config from `MODEL_*` / `OPENAI_*` environment variables.
- **Work sequentially.** Complete one task, run its unit/e2e tests and `ruff`, then move to the next task.

---

## Task 1: Per-Model Sanitizer, Streaming & `reasoning_effort` (`core/llm.py`, `harness.py`)

### Changes
1. **Per-model request sanitizer in `core/llm.py`:**
   - Detect model family from `MODEL_NAME` / `MODEL_API` (case-insensitive).
   - For `claude-opus-5-5` (and Claude models): strip `temperature`, `top_p`, `top_k`, and any `thinking` block containing `budget_tokens`. Default `max_tokens` to `32000` if unset. Preserve `"cache_control": {"type": "ephemeral"}` markers (max 4).
   - For `gemini-4-argon` (and Gemini models): strip `thinkingBudget` (top-level or nested in `extra_body`). Cap `max_tokens` at `<= 65536`.
   - Expose optional `REASONING_EFFORT` env var (e.g., `low`, `medium`, `high`, `max`); only include `reasoning_effort` in the request payload when explicitly configured.
   - Ensure HTTP 400 (`openai.BadRequestError`) is never retried by `tenacity`.
2. **Streaming & cancellation in `core/llm.py`:**
   - Enable `stream=True` with `stream_options={"include_usage": True}` (gracefully handling OpenAI-compatible proxies/stand-ins that omit or ignore `stream_options`, or falling back cleanly if a non-streaming response is returned by a test double).
   - Reassemble streamed text deltas, tool call deltas (by `index`, accumulating `id`, `function.name`, and `function.arguments`), finish reason, and token usage (`prompt_tokens`, `completion_tokens`, `cache_read_tokens`).
   - Use generous read timeouts so multi-minute reasoning turns do not time out prematurely.
   - Propagate `asyncio.CancelledError` immediately when a `cancel` frame arrives so the in-flight HTTP stream closes cleanly within the 10 s grace window.
3. **Fresh `session.final_message` in `harness.py`:**
   - Update `session.final_message` whenever a deliverable is written/registered or a checkpoint completes, so if a `cancel` frame arrives mid-task, `done` still includes an accurate summary of saved file paths and progress.

### Acceptance Criteria
- [x] Unit tests in `tests/smoke.py` verify Claude and Gemini payload sanitization, `max_tokens` capping, `REASONING_EFFORT` passthrough, and no-retry behavior on HTTP 400.
- [x] Unit/e2e test verifies streamed tool-call reassembly and immediate cancellation cleanup.
- [x] Existing `tests/e2e_fake_model.py`, `tests/e2e_mcp.py`, `tests/e2e_safeguards.py`, and `tests/e2e_checkpoint.py` all pass without regression.

---

## Task 2: Auto-Run Qualitative Physics Gate on `blackboard set` (`harness.py`, `core/blackboard.py`, `core/qualitative_gate.py`)

### Changes
1. When both `ENABLE_BLACKBOARD` and `ENABLE_QUAL_GATE` are enabled, automatically invoke `qualitative_gate` inside `blackboard action=set` whenever the parameter includes a numeric value and unit (or quantity string parseable by `pint`).
2. On a unit/dimensional or order-of-magnitude bound failure:
   - Increment `qualitative_gate_catches` in telemetry.
   - Return exact `pint` diagnostic text in the tool result (soft warning/rejection per `AGENTS.md` — never write a hard nogood from qualitative gate warnings and never trigger an extra LLM call).
3. Keep the standalone `check_value` tool intact when `ENABLE_QUAL_GATE=1` (including when `ENABLE_BLACKBOARD=0` for controlled ablations).

### Acceptance Criteria
- [x] Setting a physically bogus or dimensionally inconsistent value via `blackboard set` triggers the gate automatically, increments `qualitative_gate_catches`, and does not write a nogood.
- [x] Valid values with units pass cleanly with zero extra LLM calls.
- [x] Covered by unit tests in `tests/smoke.py`.

---

## Task 3: Namespace/Prefix Indexing for Large MCP Catalogs (`harness.py`)

### Changes
1. Upgrade `mcp_list(server?, query?, limit?)` for large tool catalogs (hundreds of tools, > 500 KB):
   - When `query` is omitted and `len(tools) > limit`, compute a compact prefix/namespace index (grouping tool names by prefix before `_`, `.`, `-`, or `/` with counts, e.g., `cad_ (42), excel_ (35), email_ (18)`).
   - Return the total tool count, the top namespace groups with counts, up to `limit` sample tool names + short descriptions, and a hint telling the model to filter with `mcp_list(query="<prefix>")`.
   - When `query` is provided, preserve existing behavior: case-insensitive match on name/description, capped at `limit` (max 10), returning `input_schema` only for matched tools.
2. Never dump the full catalog or unredacted argument bodies into logs.

### Acceptance Criteria
- [x] Add a test (in `tests/smoke.py` or `tests/e2e_mcp.py`) with a synthetic 300-tool (> 500 KB) MCP catalog confirming:
  - Queryless `mcp_list` stays compact (< 4 KB) and includes the namespace summary.
  - Filtered `mcp_list(query=...)` returns exact matching tools with `input_schema`.

---

## Task 4: Lock Transitive Dependencies (`requirements.txt`)

### Changes
1. Compile exact transitive pins from `pyproject.toml` for Linux/Python 3.12 compatibility:
   ```bash
   uv pip compile pyproject.toml --python-version 3.12 \
     --python-platform x86_64-unknown-linux-gnu -o requirements.txt
   ```
   Verify no dev/plotting packages (ruff, matplotlib, pandas, etc.) leaked into
   `requirements.txt`. Verify `submission.yaml` still parses cleanly and
   installs from `{src}/requirements.txt`.

### Acceptance Criteria
- [x] `requirements.txt` contains fully pinned transitive dependencies for `x86_64-unknown-linux-gnu` / Python 3.12.
- [x] Clean install into `.venv312` succeeds and passes the full test suite.

---

## Task 5: Offline `TRACE_METRICS` Log Collector (`scripts/collect_metrics.py`)

### Changes
- Create `scripts/collect_metrics.py` using Python stdlib only (`argparse`, `csv`, `json`, `pathlib`, `re`).
- Scan one or more kit/eval log files or directories recursively for `TRACE_METRICS` JSON lines.
- Deduplicate/aggregate by `(task_id, run_id or filename)` and write:
  - Summary JSON (`--json-out`)
  - Flat CSV (`--csv-out`) containing all telemetry columns (`task_id`, `discipline`, `model_api`, `score`, `runtime_sec`, `tokens_in`, `tokens_out`, `cache_read_tokens`, `est_cost_usd`, `blackboard_prunes`, `atms_stale_invalidations`, `qualitative_gate_catches`, `nogood_blocks`, `checkpoints`, `checkpoint_tokens_saved`, `done_gate_bounces`, `finish_verified`, `failure_tag`).
- Print a concise stdout summary (task count, mean runtime, total tokens, cache hit ratio, total est cost).

### Acceptance Criteria
- [x] `scripts/collect_metrics.py` passes `ruff check` and `ruff format --check`.
- [x] Tested against sample `TRACE_METRICS` log output in `tests/smoke.py` (or a dedicated test).

---

## Task 6: Final Verification & Docs Update

### Local Verification Gate (All Must Pass)
```bash
uvx ruff@0.17.6 check .
uvx ruff@0.17.6 format --check .
.venv312/bin/python -m compileall -q core harness.py serve.py tests scripts
.venv312/bin/python tests/smoke.py
.venv312/bin/python tests/e2e_fake_model.py
.venv312/bin/python tests/e2e_mcp.py
.venv312/bin/python tests/e2e_safeguards.py
.venv312/bin/python tests/e2e_checkpoint.py
```

### Container Verification Gate (Run from google-research/ple on Linux + Docker)
```bash
uv run python -m kit check ../Agent-Harness-on-Physical-Engineering-Googles --cancel-test --rebuild
```

### Documentation Sync
- Update `Agents/COMPLTED.MD` and `Agents/CONTEXT.md` with what changed, bundle size after locking `requirements.txt`, and verification results.
- Do not commit `artifacts/` yet (generated later by `eval/run.py`).