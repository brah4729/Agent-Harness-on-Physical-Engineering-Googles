# CONTEXT.md — handoff for the next agent

Last updated: 2026-12-09
Status: **scaffold complete; MCP discovery/call is implemented and tested against
a fake server.** The baseline dev-set run, real task-container MCP test, and
competition artifacts have not started.

Read `Agents/AGENTS.md`, `Agents/PLE.md`, and `Agents/COMPTETION.md` first.
`Agents/PLE.md` is the current, authoritative competition workflow (it is newer
than parts of `AGENTS.md`; see Section 6 below).

## 1. What this repo is

An autonomous engineering-agent harness for
[Physical-Engineering's Last Exam](https://github.com/google-research/ple). The
harness is a WebSocket server (`serve.py`) that receives one `task` frame from
the evaluator, drives a sponsored `google-cloud/*` model through a tool-calling
loop, and sends `done` or `error`. All workspace actions happen in the
evaluator's task container over the protocol bridge.

## 2. Current implementation

| Piece | State |
|---|---|
| `taskbridge.py` | **Vendored verbatim** from `google-research/ple/sample_submissions/taskbridge.py` (Apache-2.0). Implements the WebSocket server, request/result correlation, cancellation, file transfer chunks, the local relay, and the MCP client. Keep it in sync with upstream; do not edit casually. |
| `serve.py` | Thin entrypoint: `taskbridge.run(harness.solve)`. |
| `harness.py` | Working baseline loop (`bash`, `read_file`, `write_file`), context-full shortening, retries, wrap-up, usage reporting, telemetry, and MCP meta-tools when the task advertises app servers. |
| `core/llm.py` | `LLMClient` over `openai.AsyncOpenAI`; reads `MODEL_*`/`OPENAI_*`, tenacity retries, token/cost accounting, Claude prompt-cache markers. |
| `core/blackboard.py` | Pydantic `Blackboard` with params, provenance fields, clashes, deliverables, compact slice, save/load. |
| `core/atms.py` | Deterministic transitive dependency walk -> mark dependents `STALE`. |
| `core/qualitative_gate.py` | `pint` unit/dimensional check + generous SI order-of-magnitude bounds. Zero model tokens. |
| `core/nogoods.py` | Append-only, deduplicated `nogoods.json`; refuses fuzzy reasons. |
| `core/telemetry.py` | Writes `trace_metrics.json` with the AGENTS.md fields; logs a one-line `TRACE_METRICS {...}` record. |
| `playbooks/*.md` | Advisory checklists for mechanical, electrical, civil, structural, generic. Loaded at Step 0 by keyword discipline detection when `ENABLE_CBR=1`. |
| `tests/smoke.py` | Unit tests for blackboard/ATMS, gate, nogoods, telemetry + real WebSocket handshake against `serve.py`. |
| `tests/e2e_fake_model.py` | Full fake-model + fake-evaluator run: model calls `write_file`, harness emits the request, evaluator replies, harness sends `done`, usage reported, telemetry checked. |
| `tests/e2e_mcp.py` | Full fake-model + fake-evaluator + fake-MCP run: model calls `mcp_list`, then `mcp_call`; evaluator answers `initialize`, `notifications/initialized`, `tools/list`, and `tools/call`. |

### Ablation flags (default all off = baseline)

`ENABLE_BLACKBOARD`, `ENABLE_QUAL_GATE`, `ENABLE_ATMS`, `ENABLE_NOGOODS`,
`ENABLE_CBR` — parsed as `1/true/yes/on` by `harness.env_flag`.

What each currently does:

- **BLACKBOARD**: adds a `blackboard` tool (`set/get/list/clash/deliverable/invalidate`) and includes the compact slice in the system prompt. Long tool results are middle-clipped at 20k chars and counted in `blackboard_prunes`.
- **ATMS**: when `blackboard set` replaces a key with a different `source_file` or `revision`, marks transitive dependents stale; `blackboard invalidate` does it explicitly.
- **QUAL_GATE**: adds a `check_value` tool; failures increment `qualitative_gate_catches`.
- **NOGOODS**: injects stored deterministic failures into the prompt. Nothing currently populates the store automatically.
- **CBR**: loads `playbooks/<discipline>.md` into the system prompt.

MCP is **not** an ablation flag. It is always exposed when the task's
`mcp_servers` list is non-empty, because app servers are often the only way to
touch documents, spreadsheets, email, and CAD files.

## 3. MCP exposure

`harness.py` deliberately exposes only two compact meta-tools instead of
injecting the full tool catalog (which can exceed 500 KB):

- `mcp_list(server?, query?, limit?)`: initializes that server once per task,
  lists tools, and filters by a case-insensitive query. Without a query it
  returns only names and short descriptions (default 5, max 10) plus a hint;
  with a query it also returns each matching tool's `input_schema`. This keeps
  discovery cheap for huge catalogs.
- `mcp_call(server?, tool, arguments)`: calls one tool. `arguments` is a JSON
  object string. The client, handshake, and `Mcp-Session-Id` are cached in
  `Context.mcp_clients` / `Context.mcp_ready` for the task.

If the task has one server, `server` may be omitted; with multiple servers the
model must name one. Failures are returned as tool-result text, not crashes.
The system prompt tells the model that the app servers are the only way to
access those file types and that it must not guess tool names or arguments.

The fake e2e test proves the full path through `taskbridge.MCPClient` and the
`http` protocol request. It has **not** been tested against a real task MCP
server or a catalog with hundreds of tools yet.

## 4. Protocol facts you must not break

Source of truth: `docs/protocol.md` in `google-research/ple` (read it before
changing `serve.py` or `taskbridge.py`).

- One WebSocket connection per task. First frame is always
  `{"type": "task", "protocol": 1, ...}` with `instruction`, `workdir`,
  `limits`, `mcp_servers`.
- Harness -> evaluator requests: `exec`, `read_file`, `write_file`, `http`;
  each carries a unique `id`, gets one `result` frame. Up to **8 concurrent**
  requests; a one-way `done`/`error`/`log`/`usage` behind 8 pending requests
  waits.
- One-way: `log`, `usage`, `done`, `error`. Rubric graders read
  `final_message` and deliverable files, so finish with a clear summary.
- Frames are UTF-8 JSON, max **16 MiB**. `exec` output head+tail capped at
  `limits.max_output_bytes` (100 KB default).
- On timeout the evaluator sends `cancel`; taskbridge then gives the handler a
  short grace period to return and sends `done` with the last
  `session.final_message`. Always keep a summary in `session.final_message`.
- `taskbridge.run(solve)` listens on `$PORT` with `ping_interval=None` and
  `max_size=16 MiB`. Startup must be within 120 s.

## 5. How to run and verify

```powershell
# On this machine, the existing .venv is locked by VS Code's Black formatter.
$env:UV_PROJECT_ENVIRONMENT=".venv312"
uv sync
uv run python tests/smoke.py
uv run python tests/e2e_fake_model.py
uv run python tests/e2e_mcp.py

# taskbridge.py is excluded in pyproject.toml because it is vendored verbatim.
uvx ruff@0.17.6 check .
uvx ruff@0.17.6 format --check .
```

Current results (2026-12-09):

- `smoke.py`: all checks passed.
- `e2e_fake_model.py`: 2 model calls, `write_file` round trip, `done`,
  `200` input / `40` output tokens.
- `e2e_mcp.py`: 3 model calls, four MCP methods exercised, `done` with the
  secret word; `300` input / `60` output tokens.
- `ruff check` and `ruff format --check`: pass.

Submission validation (from a clone of `google-research/ple`):

```bash
uv run python -m kit check ../harness     # needs Linux + Docker
uv run python eval/run.py ../harness      # writes artifacts/
uv run python -m kit artifacts ../harness
```

**Not yet run:** `kit check`, `eval/run.py`, and artifact validation. This dev
machine is Windows with no Docker, and the kit imports Linux-only `fcntl`.
`submission.yaml` itself was parsed successfully with the official
`kit.spec` validator.

## 6. What `Agents/PLE.md` adds

- The competition finishes with a checked entry **and** committed `artifacts/`;
  code and artifacts must share one commit (`git add -A`). `kit check` warns
  about uncommitted changes, and `kit artifacts` verifies the harness has not
  changed since the dev run.
- The current model roster in `PLE.md` has **8** entries: Gemini 4 Argon,
  Gemini 3.8 Flash, Gemini 3.1 Pro preview, Claude Opus 5.5, gpt-oss-120b,
  glm-5.2, gemma-4-26b, and llama-4-maverick. (`AGENTS.md` says 11, and the
  official repo's `kit/model_proxy/config.yaml` still lists the extra Gemini
  carbon/neon/hydrogen entries.) The chosen
  `google-cloud/gemini-3.8-flash` appears in both lists, so the placeholder is
  safe; confirm the final roster before submitting.
- The evaluator injects the same `MODEL_*` / `OPENAI_*` variables for every
  provider, plus provider-specific Claude/Gemini variables. Our client uses the
  OpenAI-compatible set, which PLE.md says works for every model.
- `kit check` stages: `submission.yaml`, `files` (committed files + leaked
  keys), `build`, `model`, `listen`, `smoke` (`/app/hello.txt`), optional
  `cancel`, and `artifacts`.
- Dev-set details and troubleshooting are in `PLE.md` Sections 7–8; use
  `eval/run.py --tasks <id>` for one task and `--regrade` to avoid rerunning
  trials.
- High-scoring behavior is now in `BASE_SYSTEM`: list the workdir, read the full
  instruction/files, work in small verified steps, write an initial deliverable
  early, refine it, match exact paths/formats, reopen files, and finish with a
  concise summary.
- PLE.md says never log or retain copies of task content. The harness logs only
  tool names and non-content metadata (paths, sizes, blackboard keys, MCP
  server/tool names), not file contents or argument bodies; review that if a
  stricter interpretation is needed before submitting.

## 7. Prioritized next steps

1. **Baseline first.** Run the unmodified baseline (all flags off) on the 29
   dev tasks in a Linux + Docker environment. Record scores, tokens, cost,
   runtime, and a failure taxonomy. `eval/run.py` exports deliverables and
   `final_message.md` into `artifacts/`; `trace_metrics.json` lives in the
   serve container's `$HOME` and is ephemeral, but the `TRACE_METRICS` log line
   is in the kit logs. Decide how to collect metrics across tasks for Figures 2
   and 3.
2. **Test MCP against a real task.** Pick a dev task with a document,
   spreadsheet, email, or CAD app server. Verify discovery with a keyword,
   schemas, `tools/call` arguments, session reuse, error text, and behavior on a
   catalog with hundreds of tools.
3. **Wire the blackboard into the loop.** Today the model must choose to use
   the tool. A stronger version extracts facts from raw tool/MCP output and
   prunes the raw dump once recorded. Keep the slice compact; do not let
   bookkeeping inflate context.
4. **Populate nogoods only from deterministic failures.** Hook IFC clashes,
   code-table violations, schema failures, and solver divergence. Never record
   fuzzy warnings or self-reflection (`core/nogoods.py` enforces this).
5. **Integrate the qualitative gate.** Consider running `check_value` before a
   `blackboard set` commits a numeric value, rather than relying on the model
   to call the tool. Preserve the rule that gate failures are soft warnings.
6. **Ablations + cross-model + scaling sweep.** Follow `Agents/COMPTETION.md`
   Section 4. At least two model families are required for Stage 1. Keep a
   negative-results log.
7. **Artifacts, figures, writeup.** Run the dev set, validate and commit
   `artifacts/` with the harness, then generate Figure 1 (architecture), Figure
   2 (score vs. cost), Figure 3 (failure breakdown), and the ≤ 2,000-word
   writeup with the commit SHA.

## 8. Decisions and open questions

- `submission.yaml` name is `symbolic-blackboard`; `model_api` is
  `google-cloud/gemini-3.8-flash`. Both are valid per `PLE.md`, but change the
  model before the final submission if another model performs better.
- `requirements.txt` pins direct deps only: openai 3.26.1, websockets 15.0.1,
  pydantic 2.14.4, pint 0.26.2, tenacity 9.2.1. The build resolves transitives.
- `WRAP_UP_SEC = 240` means any task with under four minutes left goes straight
  to "answer now". PLE tasks are six hours, so this is fine; the fake e2e tests
  set `agent_timeout_sec` to 3600 for that reason.
- Telemetry `score` is `null` at runtime; graders fill it. `failure_tag` is
  `ok`, `timeout`, `cancelled`, or an exception class name.
- The serve container's `/opt/harness` is read-only. Default telemetry path is
  `$HOME/trace_metrics.json`; `TRACE_METRICS_PATH` overrides it.
- No `.env`, no hardcoded keys or external endpoints were added.

## 9. Git state

At handoff: branch `prod`, commit `ed6bb26` ("inital commit making the base")
contains the scaffold. The working tree also contains the scaffold's formatting,
docs, MCP support, and tests; these are **uncommitted**. The user controls
commits/pushes. Do not commit or push without being asked.

`Agents/COMPLTED.MD` is the completion log (the filename is as provided).
`Agents/COMPTETION.md` is the competition brief (also as provided).
`Agents/PLE.md` is the newer build/check guide provided by the participant.
