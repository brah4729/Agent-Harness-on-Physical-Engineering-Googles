# CONTEXT.md — handoff for the next agent

Last updated: 2026-12-10
Status: **scaffold + MCP + long-run safeguards implemented and committed
(`1e7c548`); the local fake-model suite and Linux/Docker `kit check` pass
(using a local stand-in model).** The real dev-set run, real task-container MCP
test, and competition artifacts still have not started.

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
| `harness.py` | Baseline loop (`bash`, `read_file`, `write_file`), static system prompt, append-only state snapshots, proactive checkpoints, watchdog wiring, finish gate, retries, wrap-up, usage reporting, and MCP meta-tools. |
| `core/llm.py` | `LLMClient` over `openai.AsyncOpenAI`; reads `MODEL_*`/`OPENAI_*`, tenacity retries, token/cost accounting, Claude prompt-cache markers (with optional cacheable-prefix limit for temporary prompts). Streams (`stream=True`, `stream_options={"include_usage": true}`) and reassembles text, tool-call deltas by `index`, finish reason, and usage; falls back to a non-streamed call if a proxy answers with `application/json`. A per-message-prefix sanitizer strips parameters a family rejects (Claude: `temperature`/`top_p`/`top_k`/`thinking.budget_tokens`, `max_tokens` defaulted to 32000; Gemini: `thinkingBudget`, `max_tokens` capped at 65536) and passes `reasoning_effort` only when `REASONING_EFFORT` is set. `BadRequestError` never retries. |
| `core/blackboard.py` | Pydantic `Blackboard`: params, provenance, clashes, deliverables, and a file ledger (`status/revision/note/reads/writes/size/turn`). |
| `core/atms.py` | Deterministic transitive dependency walk -> mark dependents `STALE`. |
| `core/qualitative_gate.py` | `pint` unit/dimensional check + generous SI order-of-magnitude bounds. Zero model tokens. |
| `core/nogoods.py` | Append-only, deduplicated deterministic failure store; repeated failing bash commands are recorded without persisting raw command text. |
| `core/compaction.py` | Token estimator, checkpoint message builder, and role-alternation-safe history compaction. |
| `core/watchdog.py` | Zero-LLM-call counters for repeated bash failures, repeated reads, no-write gaps, and time milestones. |
| `core/paths.py` | Task-scoped writable state paths under `HARNESS_STATE_DIR` or `$HOME`. |
| `core/telemetry.py` | Writes `trace_metrics.json` with the AGENTS.md fields plus checkpoint/watchdog/gate counters. |
| `playbooks/*.md` | Advisory checklists for mechanical, electrical, civil, structural, generic. Loaded into the static prompt when `ENABLE_CBR=1`. |
| `tests/smoke.py` | Unit coverage for blackboard/ledger/ATMS, gate, nogoods, watchdog, compaction, cache markers, state saves, telemetry + real WebSocket handshake, plus per-model payload sanitization, streaming reassembly, no-retry-on-400, cancellation cleanup, the `blackboard set` gate hook, large-catalog MCP namespace indexing, and `scripts/collect_metrics.py`. |
| `tests/e2e_fake_model.py` | Fake model + evaluator: `write_file`, `done`, usage, telemetry. |
| `tests/e2e_mcp.py` | Fake model + evaluator + MCP server: discovery and `tools/call`. |
| `tests/e2e_safeguards.py` | Fake model/evaluator: ledger, state block, premature finish -> gate bounce -> write -> verified finish. |
| `tests/e2e_checkpoint.py` | Fake model/evaluator: scheduled flush and compaction, then final answer from compacted history. |
| `tests/fake_model_server.py` | Deterministic OpenAI-compatible stand-in model (streaming SSE + usage + scripted tool calls) served as a container for `kit check` when no sponsored proxy is available. Not an LLM: it cannot measure quality, cache, or cost. |
| `tests/e2e_local_model.py` | Drives the real harness against a real local LLM through Ollama's OpenAI-compatible endpoint, with a sandboxed evaluator that actually executes `exec` commands under `/app`. Proves streaming, tool-call reassembly and the finish path against genuine model output. |
| `scripts/collect_metrics.py` | Offline stdlib-only collector: scans kit/eval logs recursively for `TRACE_METRICS` lines, dedupes by `(task_id, run_id|file)`, writes summary JSON + flat CSV, prints a stdout summary. |

### Long-run safeguards

These are core behavior, not separate ablation flags; the file ledger and finish
gate activate with the blackboard layer:

- **Static prompt:** `build_system()` composes `BASE_SYSTEM`, MCP instructions,
  and the optional CBR playbook once. It never embeds blackboard, ledger, nogood,
  or watchdog state. `BASE_SYSTEM` and the playbook bytes stay unchanged.
- **State snapshots:** after each tool turn the harness appends a compact
  `<harness_state>` block to the latest tool result. A snapshot is frozen when
  created and is not rewritten outside the emergency full-context shortening
  path; the latest snapshot is authoritative. The default max is 3,000
  characters (`STATE_MAX_CHARS`).
- **Proactive checkpoint:** after at least 6 turns, trigger at ~70k reported
  input tokens (`CHECKPOINT_INPUT_TOKENS`) or 20 turns (`CHECKPOINT_TURNS`).
  Flush unrecorded facts first (up to 3 calls), replace older raw tool turns with
  one checkpoint, keep the last 4 tool turns, and fold the checkpoint into the
  original task user message to preserve role alternation. If history does not
  shrink, defer. Emergency context-full shortening remains as a fallback.
- **File ledger:** `read_file`/`write_file` auto-update the ledger; normalized
  paths share one row. `blackboard action=file` records
  `path/status/revision/note` (use `status=inspected` for a bash/MCP read);
  `action=files` filters the ledger.
- **Watchdog:** identical failing bash command twice -> deterministic
  `command_failure` nogood when `ENABLE_NOGOODS=1`; repeated reads at 3x;
  no-write nudges at 15 min/8 turns and after write gaps; 25/50/75% milestones.
  Successful writes, registered deliverables, and write-like MCP calls count as
  progress.
- **Finish gate:** with the blackboard enabled, `done` is blocked on stale
  parameters, open clashes, or missing/empty/non-regular registered
  deliverables. Up to 2 bounces (`MAX_DONE_BOUNCES`); bypassed in the last 6
  minutes. `blackboard action=resolve` and `action=drop` clear gate conditions.
- **Best-effort state:** the serve bundle is read-only. `Blackboard.save()` and
  `NogoodStore._save()` swallow `OSError` and write under `HARNESS_STATE_DIR` or
  `$HOME` when possible.

### Ablation flags (default all off = baseline)

`ENABLE_BLACKBOARD`, `ENABLE_QUAL_GATE`, `ENABLE_ATMS`, `ENABLE_NOGOODS`,
`ENABLE_CBR` — parsed as `1/true/yes/on` by `harness.env_flag`.

What each does now:

- **BLACKBOARD**: adds the blackboard tool (`set/get/list/files/file/clash/
  resolve/deliverable/drop/invalidate`), file ledger, blackboard fields in the
  always-on state snapshots, and the finish gate.
- **ATMS**: when `blackboard set` replaces a key with a different `source_file`
  or `revision`, marks transitive dependents stale; `invalidate` does it
  explicitly.
- **QUAL_GATE**: adds a `check_value` tool, and — when `ENABLE_BLACKBOARD` is
  also on — runs the same `pint` check inside `blackboard set` for any value that
  parses as a quantity. Failures increment `qualitative_gate_catches`, return the
  exact unit diagnostic in the tool result, and never write a nogood or trigger
  an extra model call. `check_value` stays available with
  `ENABLE_BLACKBOARD=0` for ablations.
- **NOGOODS**: records repeated failing bash commands (hashed key, no raw
  command) and renders stored deterministic failures in the state snapshot.
- **CBR**: loads `playbooks/<discipline>.md` into the static system prompt.

MCP is **not** an ablation flag. It is always exposed when the task's
`mcp_servers` list is non-empty, because app servers are often the only way to
touch documents, spreadsheets, email, and CAD files.

## 3. MCP exposure

`harness.py` deliberately exposes only two compact meta-tools instead of
injecting the full tool catalog (which can exceed 500 KB):

- `mcp_list(server?, query?, limit?)`: initializes that server once per task,
  lists tools, and filters by a case-insensitive query. Without a query and with
  more tools than `limit`, it returns the total count, a compact prefix/namespace
  index (`cad_ (42), excel_ (35), email_ (18)` — grouped on the first segment
  before `_`, `.`, `-`, or `/`), up to `limit` sample names with short
  descriptions, and a hint to filter with `mcp_list(query="<prefix>")`. With a
  query it also returns each matching tool's `input_schema`. This keeps a
  300-tool / >500 KB catalog under 4 KB per queryless call.
- `mcp_call(server?, tool, arguments)`: calls one tool. `arguments` is a JSON
  object string. The client, handshake, and `Mcp-Session-Id` are cached in
  `Context.mcp_clients` / `Context.mcp_ready` for the task.

If the task has one server, `server` may be omitted; with multiple servers the
model must name one. Failures are returned as tool-result text, not crashes.
The system prompt tells the model that the app servers are the only way to
access those file types and that it must not guess tool names or arguments.

- The fake e2e test and the `kit check` MCP stage prove the full path through
  `taskbridge.MCPClient` and the `http` protocol request. `tests/smoke.py` proves
  the namespace index keeps a 300-tool (>500 KB) catalog queryless response under
  4 KB. Neither exercises a real task app server.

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

```bash
# Linux/macOS: the harness needs Python 3.12.
uv venv --python 3.12 .venv312
uv pip install --python .venv312/bin/python -r requirements.txt
.venv312/bin/python tests/smoke.py
.venv312/bin/python tests/e2e_fake_model.py
.venv312/bin/python tests/e2e_mcp.py
.venv312/bin/python tests/e2e_safeguards.py
.venv312/bin/python tests/e2e_checkpoint.py

# On NixOS, uv's generic 3.12 build cannot start; point uv at a Nix store
# Python instead:
# uv venv --python /nix/store/...-python3-3.12.*/bin/python3.12 .venv312

# taskbridge.py is excluded in pyproject.toml because it is vendored verbatim.
uvx ruff@0.17.6 check .
uvx ruff@0.17.6 format --check .

# Roll up a dev-set run's per-task metrics into JSON + CSV.
python scripts/collect_metrics.py ~/.cache/plebench/symbolic-blackboard \
  --json-out metrics.json --csv-out metrics.csv

# Drive the real harness against a real local LLM (Ollama, tool-capable model).
OLLAMA_BASE_URL=http://127.0.0.1:11434/v1 OLLAMA_MODEL=lfm3:1.7b \
  python tests/e2e_local_model.py
```

Current results (2026-12-10, Linux + Docker, Python 3.12.10):

- `ruff check` and `ruff format --check`: pass (30 files; `taskbridge.py` excluded).
- `compileall` over `core harness.py serve.py tests scripts`: pass.
- `smoke.py`: all checks passed, including ledger, watchdog/nogood integration,
  finish gate, compaction, static prompt, cache-marker limit, safe saves,
  WebSocket handshake, Claude/Gemini sanitization, `max_tokens` capping,
  `REASONING_EFFORT` passthrough, no-retry-on-HTTP-400, stream reassembly,
  cancellation cleanup, the `blackboard set` gate hook, MCP namespace indexing,
  and the metrics collector.
- `e2e_fake_model.py`: 2 model calls; `write_file` round trip; `done`; 200 input
  / 40 output tokens.
- `e2e_mcp.py`: 3 model calls; all four MCP methods exercised; `done` with the
  secret word; 300 input / 60 output tokens.
- `e2e_safeguards.py`: 4 calls; one finish-gate bounce; final file verified;
  trace `done_gate_bounces=1`, `finish_verified=true`, `files_tracked=1`,
  `state_chars=392`.
- `e2e_checkpoint.py`: 8 calls; one checkpoint; trace `checkpoints=1`,
  `checkpoint_tokens_saved=335`, `finish_verified=true`. The fake prompts are
  tiny, so this exercises the turn trigger, not the 70k-token trigger.
- Clean-room install: a fresh `uv venv --python 3.12` with only
  `requirements.txt` installs and passes all five suites. `requirements.txt` is
  now a fully pinned 20-package transitive closure for
  `x86_64-unknown-linux-gnu` / CPython 3.12; no `ruff`, `pytest`, `matplotlib`,
  `pandas`, `numpy`, or `scipy` leaked in.
- `cache_read_tokens=0` locally; fake e2e runs cannot prove real cache or cost
  improvement.
- Real local model (`tests/e2e_local_model.py`, 2026-12-11): Ollama 0.40.21
  serving `lfm3:1.7b` (Q4_K_M, 1.7B, declares `completion`/`tools`/`thinking`)
  over its OpenAI-compatible endpoint. The harness completed a write-one-file
  task in 7 calls / 41.5 s: 5,518 input and 1,337 output tokens,
  `cache_read_tokens=4330`, `finish_verified=true`, correct file content,
  `failure_tag=ok`. This proves streaming and tool-call reassembly against a
  real model; a 1.7B model is far below leaderboard quality and cannot measure
  PLE scores.

Submission validation (from a clone of `google-research/ple`):

```bash
uv run python -m kit check ../harness --cancel-test
uv run python eval/run.py ../harness      # writes artifacts/
uv run python -m kit artifacts ../harness
```

`kit check --cancel-test` result on 2026-12-10 (Linux + Docker):

- `submission.yaml`, `build`, `model`, `listen`, `smoke`, `mcp`, and `cancel`
  all pass. The bundle is 115 MiB. `mcp` finished in 5 model requests;
  `cancel` sent `done` within 10 s.
- Warnings only: the working tree had uncommitted edits, and `artifacts/` does
  not exist yet. No stage failed.
- **Model caveat:** this run used `tests/fake_model_server.py`, a deterministic
  local OpenAI-compatible stand-in, not Gemini. It proves the build, egress
  proxy, WebSocket, streaming reassembly, tool loop, MCP client, and
  cancellation plumbing; it does **not** prove sponsored-model compatibility,
  answer quality, prompt caching, or cost.
- The stand-in ran in a container attached to `plebench-serve-egress` because
  this NixOS host's firewall blocks container-to-host loopback connections.
  A normal Linux host can instead use `MODEL_PROXY_URL=http://127.0.0.1:<port>/v1`.

**Still not run:** the 29-task baseline, and submission `artifacts/`. A
`google-cloud` model proxy (`MODEL_PROXY_URL`/`MODEL_PROXY_KEY`) is needed for a
leaderboard-comparable score. The gated dataset itself is now accessible (below).

## 5b. Dev set: access, and what actually runs (2026-12-11)

### Getting the tasks

The dataset is `gated: "auto"`; unauthenticated task files return 401 while the
README returns 200. A `HF_TOKEN` exported in a terminal does **not** reach an
agent shell, because each tool call runs a fresh shell. Two working options:

```bash
hf auth login                                  # persists it
# or: write the token where every shell sees it
printf '%s' "$HF_TOKEN" > ~/.cache/huggingface/token && chmod 600 ~/.cache/huggingface/token
```

All 29 dev tasks are cached under
`~/.cache/plebench/tasks/b3857a3fea39a695e18f845d4a88f29442e96e75/` (1.2 GB,
each with `task.toml`). Hugging Face rate-limits aggressively (90–110 s
backoffs every few files), so `hf download` must be backgrounded.

### Running a local model through the real kit

`--model-base-url` **requires** an `openai-compatible/<model>` entry; it refuses
a `google-cloud` one. Keep the committed entry on
`google-cloud/gemini-3.8-flash` and use a separate local entry
(`model_api: openai-compatible/lfm3:1.7b`, placeholder
`model_base_url: https://llm.example.org/v1`) for local runs. `model_base_url`
in the manifest must be a public HTTPS DNS name; the CLI flag may be plain
`http://` on an IP.

On this NixOS host two environment facts govern every local run:

1. **Containers cannot reach the host at all.** `networking.firewall` allows
   only port 22, so the egress proxy gets HTTP 502 for `172.17.0.1`,
   `172.19.0.1`, and `host.docker.internal:host-gateway` alike, even though the
   host answers 200 to itself. Run the model server *in a container* on
   `plebench-serve-egress` instead, and mount blobs at
   `/root/.ollama/models` (`/root/.ollama` yields an empty `ollama list`).
2. **Beware an accidental `~/.git`.** Any git tool operating under `$HOME`
   resolves upward to it; with zero commits, `git rev-parse HEAD` fails and
   Harbor dies with `fatal: bad revision 'HEAD'`. `GIT_CEILING_DIRECTORIES`
   does *not* help, because `eval/run.py` allowlists Harbor's environment
   (`HARBOR_ENV`, run.py:186-204). Remove or commit that repo.

### Results

| run | task | outcome |
|---|---|---|
| `local-smoke` | `data-center-site-model` | **graded**: score 0.0, `complete: true`, `unmeasured: []`, 695 s, 64,175 in / 54,891 cached / 16,684 out. Verifier `{"reward": 0.0}` with `EXTRACTION_FAILED` / `gate_errors: ["file:no_buildings"]` ("no IfcBuilding entities"). |
| `local-mep` | `data-hall-mep-routing` | agent ran 2,931 s, 481,769 in / 446,214 cached / 38,302 out, then **OOM-killed**: `serve: … the server exited with status 137`, and Harbor could not copy the deliverable (`no container found for service "main"`). Recorded `evaluator: RuntimeError`. |
| `local-mep2` | `data-hall-mep-routing` | stopped deliberately after ~35 min; the 1.7B model never replaced the submission stub. |

`local-smoke` is the load-bearing result: it proves the whole chain —
harness → serve container → egress proxy → model → deliverable → verifier
container → grader → `results.json` + `export.json`. Token and cache
accounting are real (85% cache hit rate). A 0.0 score is the model, not the
harness: a 1.7B cannot author a valid IFC.

**The `137` is a memory ceiling, not a defect.** The task wants 4 GB, the model
holds ~1.1 GB, and this box has 15.2 GB total with ~1.5 GB free / 3.7 GB
available once the desktop is running. Free RAM before attempting another
4 GB task container, or accept that this hardware cannot run them.

### Before spending a real model's budget

`data-hall-mep-routing` ships `tests/canary/solution.py`, which copies the
reference IFC. Running it proves the *grader* is green independently of model
quality — a cheap check that scoring works.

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
- High-scoring behavior is in `BASE_SYSTEM`: list the workdir, read the full
  instruction/files, work in small verified steps, write an initial deliverable
  early, refine it, match exact paths/formats, reopen files, and finish with a
  concise summary.
- PLE.md says never log or retain copies of task content. The harness logs only
  tool names and non-content metadata (paths, sizes, blackboard keys, MCP
  server/tool names), not file contents or argument bodies. Repeated-bash
  nogoods use a hash, and watchdog alerts show the command only to the model in
  the state block, not in evaluator logs.

## 7. Prioritized next steps

The container/protocol path is validated end to end (see 5b): a real dev task
was built, run, graded, and exported. What remains is a model capable of
solving the tasks. Steps 1–4 below are now blocked on **model access**, not on
harness work.

1. **Get a real model.** Either the sponsored `google-cloud/<id>` proxy
   (`MODEL_PROXY_URL`/`MODEL_PROXY_KEY`) or a judge plus a strong
   self-served model. Until then every dev score is 0.0 and says nothing.
2. **Prove the grader with the canary.** Before a paid run, run
   `data-hall-mep-routing`'s `tests/canary/solution.py` (it copies the
   reference IFC) to confirm scoring passes independent of model quality.
3. **Baseline first.** Run the unmodified baseline (all flags off) on the 29
   dev tasks. Record scores, tokens, cost, runtime, and a failure taxonomy.
   `eval/run.py` exports deliverables and `final_message.md` into `artifacts/`;
   `trace_metrics.json` lives in the serve container's `$HOME` and is
   ephemeral, but the `TRACE_METRICS` log line is in the kit logs. Roll up with
   `scripts/collect_metrics.py`.
4. **Test MCP against a real task.** The local MCP stage already warns
   (`/app/mcp.txt` missing) on a 1.7B model; verify discovery, schemas,
   `tools/call` arguments, session reuse, error text, and a catalog with
   hundreds of tools once a capable model is available.
5. **Measure the checkpoint/cache claim.** `local-smoke` already shows real
   cache accounting (54,891 of 64,175 input tokens cached), but on a local
   model with zero cost. Confirm provider `cache_read_tokens` and cost on the
   sponsored proxy.
6. **Exercise watchdog/gate over hours.** Verify no-write and milestone nudges
   on a six-hour task, and confirm the finish gate does not deadlock on stale
   parameters or unresolved clashes.
7. **Ablations + cross-model + scaling sweep.** Follow `Agents/COMPTETION.md`
   Section 4. At least two model families are required for Stage 1. Keep a
   negative-results log.
8. **Artifacts, figures, writeup.** Run the dev set, validate and commit
   `artifacts/` with the harness, then generate Figure 1 (architecture), Figure
   2 (score vs. cost), Figure 3 (failure breakdown), and the ≤ 2,000-word
   writeup with the commit SHA.

### Hardware limits on this machine

No GPU; 16 CPUs; 15.2 GB RAM with ~1.5 GB free under normal desktop load. A
4 GB task container plus a local model OOM-kills the serve container (exit
137, observed). Do not schedule another local 4 GB task without freeing memory
first.

## 8. Decisions and open questions

- `submission.yaml` name is `symbolic-blackboard`; `model_api` is
  `google-cloud/gemini-3.8-flash`. Both are valid per `PLE.md`, but change the
  model before the final submission if another model performs better.
- `requirements.txt` is now the fully pinned transitive closure for
  `x86_64-unknown-linux-gnu` / CPython 3.12 (20 packages: openai 3.26.1,
  websockets 15.0.1, pydantic 2.14.4, pint 0.26.2, tenacity 9.2.1, httpx2
  2.18.1, and their deps). Regenerate with
  `uv pip compile pyproject.toml --python-version 3.12 --python-platform x86_64-unknown-linux-gnu -o requirements.txt`.
  The build no longer resolves anything at install time.
- `WRAP_UP_SEC = 240` means any task with under four minutes left goes straight
  to "answer now". The finish gate adds 120 s of headroom before that, so it is
  bypassed in the last six minutes. PLE tasks are six hours; the fake e2e tests
  set `agent_timeout_sec` to 3600.
- Telemetry `score` is `null` at runtime; graders fill it. `failure_tag` is
  `ok`, `timeout`, `cancelled`, or an exception class name.
- The serve container's `/opt/harness` is read-only. Default telemetry path is
  `$HOME/trace_metrics.json`; `TRACE_METRICS_PATH` overrides it. Blackboard and
  nogood files use task-scoped names under `HARNESS_STATE_DIR` or `$HOME`.
- State snapshots are attached to the latest tool result rather than being a
  separate user message. They are frozen once created; old snapshots are never
  rewritten, so they do not invalidate the stable prompt prefix.
- The checkpoint is merged into the original task user message rather than
  stacked; this preserves role alternation and prevents old summaries from
  accumulating.
- The finish gate is gated by `ENABLE_BLACKBOARD` because deliverables and
  stale/clash checks live on the blackboard. Baseline runs do not pay for it.
- No `.env`, no hardcoded keys or external endpoints were added.

## 9. Git and release state

- Branch `prod`. `5a38372` ("document linux docker validation") was the base
  for the hardening work; `1e7c548` ("harden long-run safeguards and checkpoint
  state") was the hardening baseline named in `Agents/TASK.md`.
- The pre-live-run hardening queue (`Agents/TASK.md`, Tasks 1–6) is committed and
  tagged `v0.2.0`: streaming/sanitizer LLM client, `blackboard set` gate hook,
  MCP namespace index, fully pinned `requirements.txt`, the offline metrics
  collector, and a container-ready stand-in model.
- Since then, on `prod`: `67bc4fc` (real local Ollama e2e, `tests/e2e_local_model.py`),
  `a1912e4` (dev-set access and the local-model kit run), `3db64cc` (first
  end-to-end graded dev task).
- Local annotated tag `v0.1.0` is still at the pre-hardening scaffold commit
  `6f0e6f3` ("base build is done and memory optimize"); do not move it.
  `v0.2.0` marks the hardening queue.
- **Pushes are currently blocked.** `origin` is HTTPS and its
  `ksshaskpass` helper cannot run non-interactively; the SSH path fails because
  `~/.ssh/id_ed25519` is passphrase-encrypted (`aes256-ctr`/`bcrypt`) and the
  agent holds no identities. From an interactive terminal:
  `ssh-add ~/.ssh/id_ed25519`, then push over
  `git@github.com:brah4729/Agent-Harness-on-Physical-Engineering-Googles.git`.
  Local `prod` was ahead of `origin/prod` (`5a38372`) at the time of writing.
- An accidental repository existed at `/home/e/.git` (zero commits, zero refs,
  3,649 dangling blobs) and broke Harbor with `fatal: bad revision 'HEAD'`
  because task dirs under `~/.cache/plebench` resolved upward to it. It was
  moved to `/home/e/.git-disabled-20261211` (reversible; nothing was committed).
- `artifacts/` is intentionally absent: it is generated by `eval/run.py` after
  the dev-set run and must be committed together with the code.
- `Agents/COMPLTED.MD` is the completion log (the filename is as provided).
  `Agents/COMPTETION.md` is the competition brief (also as provided).
  `Agents/PLE.md` is the newer build/check guide provided by the participant.
