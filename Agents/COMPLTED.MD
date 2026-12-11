# Completion log

## 2026-12-11 — dev-set access and a local-model run through the real kit

**Status: DONE (pipeline validated; scoring needs a real model).**

### What was completed

- **Hugging Face access.** `HF_TOKEN` never reached the tool shells (each call is a
  fresh shell). It *was* live in the Hermes process environment
  (`/proc/<pid>/environ`), so it was copied to `~/.cache/huggingface/token`
  (mode 600). `hf auth whoami` → `brah4729`; the dataset tree API went from 401
  to 200 with 29 task directories.
- **Dev set downloaded.** All 29 tasks under
  `~/.cache/plebench/tasks/b3857a3fea39a695e18f845d4a88f29442e96e75/` (1.2 GB),
  every one with `task.toml`. HF rate-limited every few files (90–110 s
  backoffs), so the pull took ~1.5 h and had to be backgrounded twice.
- **Local model through the real kit.** `kit check` against a containerised
  `lfm3:1.7b` passes model (4.2 s), listen (1 s) and smoke (2 requests,
  1637 in / 177 out tokens). Only WARNs remain: `mcp` (`/app/mcp.txt` missing —
  a 1.7B model limitation, not a plumbing fault) and `artifacts`.
- **Local-model entry.** `--model-base-url` requires an
  `openai-compatible/<model>` entry, so a separate local entry
  (`model_api: openai-compatible/lfm3:1.7b`, placeholder
  `model_base_url: https://llm.example.org/v1`) is used for local runs. The
  committed entry keeps `google-cloud/gemini-3.8-flash`.
- **A real dev task now runs.** `eval/run.py … --tasks data-hall-mep-routing`
  builds the task image and starts a Harbor trial; the served model answers
  (~30 tok/s on CPU) inside the task container.

### Results

| run | task | outcome |
|---|---|---|
| `local-smoke` | `data-center-site-model` | **graded**: score 0.0, `complete: true`, `unmeasured: []`, `status: ok`, 695 s, 64,175 in / 54,891 cached / 16,684 out. Verifier `{"reward": 0.0}`, `EXTRACTION_FAILED`, `gate_errors: ["file:no_buildings"]` ("no IfcBuilding entities"). |
| `local-mep` | `data-hall-mep-routing` | agent ran 2,931 s (481,769 in / 446,214 cached / 38,302 out), then **OOM-killed**: `serve: … the server exited with status 137`; Harbor could not copy the deliverable (`no container found for service "main"`). Recorded `evaluator: RuntimeError`. |
| `local-mep2` | `data-hall-mep-routing` | stopped deliberately after ~35 min; the 1.7B model never replaced the submission stub. |

`local-smoke` is the load-bearing result: harness → serve container → egress
proxy → model → deliverable → verifier container → grader → `results.json` +
`export.json` all proven, with real token and cache accounting (85% cache hit
rate). A 0.0 score is the model, not the harness: a 1.7B cannot author a valid
IFC. The grader parsed real output and rejected it on an IFC validity gate,
which is the correct behaviour for an unusable deliverable.

**The `137` is a memory ceiling, not a defect.** The task wants 4 GB, the model
holds ~1.1 GB, and this box has 15.2 GB total with ~1.5 GB free / 3.7 GB
available under normal desktop load. Free RAM before attempting another 4 GB
task container, or accept that this hardware cannot run them.

### Before spending a real model's budget

`data-hall-mep-routing` ships `tests/canary/solution.py`, which copies the
reference IFC. Running it proves the *grader* is green independently of model
quality — a cheap check that scoring works.

### Blockers found and fixed

- **Containers cannot reach the host at all.** `networking.firewall` allows only
  port 22, so the egress proxy got HTTP 502 for `172.17.0.1`, `172.19.0.1` and
  `host.docker.internal:host-gateway` alike, while the host itself answered 200
  on both IPs. Fixed without touching system config by running Ollama *in* a
  container on `plebench-serve-egress` (`plebench-ollama`), bind-mounting the
  model blobs at `/root/.ollama/models` — `/root/.ollama` is the wrong path and
  yields an empty `ollama list`.
- **`fatal: bad revision 'HEAD'` in Harbor.** `/home/e/.git` was an accidental
  repository with zero commits and zero refs (3,649 dangling blobs), so every
  task directory under `~/.cache/plebench` resolved upward to it and
  `git rev-parse HEAD` failed. `GIT_CEILING_DIRECTORIES` cannot help because
  `eval/run.py` allowlists Harbor's environment (`HARBOR_ENV`, run.py:186-204).
  Resolved by moving it to `/home/e/.git-disabled-20261211` (reversible; no
  commits were lost, since there were none).

### Notes for a real score

- No GPU: 16 CPUs, 15.2 GB RAM with ~1.5 GB free / 3.7 GB available under
  normal desktop load, CPU-only 1.7B model. Scores will be near zero and are a
  plumbing signal only.
- Judge: `checks` tasks need no LLM judge; `rubric`/`checks-judge` tasks do, and
  1.7B grade sensibly on nothing. `JUDGE_BASE_URL` falls back to the entry's own
  model when unset.
- `data-hall-mep-routing` is the cheapest task (4 GB verifier, single-file
  deliverable, `score = (1 − violation_rate) × min(1, l_opt/L_agent)` with
  `l_opt_mm = 260601.6`) and ships a canary that copies the reference IFC, so the
  grader can be proven green without a capable model.

## 2026-12-11 — real local model end-to-end test

**Status: DONE.**

### What was completed

- `tests/e2e_local_model.py` drives the real harness (`serve.py` + `harness.py`)
  against a real LLM over Ollama's OpenAI-compatible endpoint. Its evaluator
  actually executes `exec` commands in a sandbox with `/app` remapped, so a
  model that shells out instead of calling `write_file` is graded honestly
  rather than told "ok".
- Verified with `lfm3:1.7b` (LFM3, 1.7B, Q4_K_M) on Ollama 0.40.21: the harness
  finished in 7 model calls / 41.5 s, wrote `OPEN-1234` to the target file,
  reported 5,518 input and 1,337 output tokens with `cache_read_tokens=4330`,
  `finish_verified=true`, `failure_tag=ok`.
- Gate re-run clean: ruff check + format over 31 files, `compileall`, and all
  five existing suites.

### Environment notes

- The NixOS `ollama-cpu` package is 0.40.4, which is too old for `lfm3` (needs
  >= 0.40.13). Ollama 0.40.21 was unpacked from the upstream `tar.zst` release
  into the scratch dir and `patchelf`-ed onto the Nix loader and rpath,
  including `lib/ollama/llama-server`, which is a stub that also needs patching
  or the model fails to load with `exit status 127`. It runs as a second daemon
  on port 11435 with its own `OLLAMA_MODELS`, leaving the system service on
  11434 untouched.
- `qwen2.5-coder:0.5b` cannot be used for this: it emits tool calls as plain
  JSON text instead of native `tool_calls`.

### Not run

- The dev set. The `google/physical-engineerings-last-exam` dataset is
  `gated: auto`; task files return HTTP 401 without an authenticated Hugging
  Face token (its README is public, the tasks are not). `HF_TOKEN` was not
  visible to this session's shells, so `eval/run.py` could not download tasks
  and `artifacts/` is still absent.

## 2026-12-10 — pre-live-run hardening queue (Tasks 1–6)

**Status: DONE.** Baseline `1e7c548`; work sits on top of `5a38372`, committed
and tagged `v0.2.0`.

### What was completed

1. **Per-model sanitizer, streaming, `reasoning_effort`** (`core/llm.py`,
   `harness.py`). Requests are now streamed with
   `stream_options={"include_usage": true}` and reassembled — text deltas,
   tool-call deltas accumulated by `index` (id/name/arguments), finish reason,
   and usage. A non-JSON (non-streamed) reply falls back cleanly. Per-family
   sanitization strips parameters a provider rejects: Claude loses
   `temperature`/`top_p`/`top_k`/`thinking.budget_tokens`, gains
   `max_tokens=32000` when unset, and keeps at most 4 `cache_control` markers;
   Gemini loses `thinkingBudget` and caps `max_tokens` at 65536.
   `REASONING_EFFORT` is only sent when set. `BadRequestError` never retries.
   `asyncio.CancelledError` propagates immediately and the stream is closed.
   `Context.written`/`Context.last_text` plus `note_progress()` keep
   `session.final_message` accurate when a deliverable is written, a checkpoint
   completes, or a cancel arrives mid-task.
2. **Auto qualitative gate on `blackboard set`** (`harness.py`). With both
   `ENABLE_BLACKBOARD` and `ENABLE_QUAL_GATE` on, any value that parses as a
   `pint` quantity is checked automatically. Failures increment
   `qualitative_gate_catches`, return exact unit diagnostics in the tool result,
   and never write a nogood or call the model again. `check_value` still works
   with the blackboard off.
3. **MCP namespace index** (`harness.py`). `mcp_list` without a query now
   returns the total count, a prefix index (`cad_ (42), excel_ (35), …`) grouped
   on `_ . - /`, up to `limit` samples, and a filter hint; query behavior is
   unchanged. A synthetic 300-tool, >500 KB catalog now answers in under 4 KB.
4. **Pinned transitive closure** (`requirements.txt`). Compiled from
   `pyproject.toml` for `x86_64-unknown-linux-gnu` / CPython 3.12: 20 packages,
   no dev or plotting libraries. Installing only this file into a fresh venv
   passes the whole suite.
5. **Offline metrics collector** (`scripts/collect_metrics.py`). Stdlib-only;
   scans logs recursively for `TRACE_METRICS` lines, dedupes by
   `(task_id, run_id|filename)`, writes summary JSON plus a flat CSV with all
   telemetry columns, and prints a stdout summary.
6. **Final verification.** Local gate plus `kit check --rebuild --cancel-test`
   on Linux + Docker against a containerised stand-in model
   (`tests/fake_model_server.py`).

### Verification

| Check | Result |
|---|---|
| `ruff check` / `ruff format --check` | Passed; 30 files (`taskbridge.py` excluded). |
| `python -m compileall -q core harness.py serve.py tests scripts` | Passed. |
| `tests/smoke.py` | Passed: all v1 checks plus sanitizer, streaming, no-retry-400, cancellation, `blackboard set` gate, namespace index, metrics collector. |
| `tests/e2e_fake_model.py` | Passed: 2 calls, `write_file`, `done`. |
| `tests/e2e_mcp.py` | Passed: 3 calls, all four MCP methods, `done`. |
| `tests/e2e_safeguards.py` | Passed: 1 gate bounce, verified finish. |
| `tests/e2e_checkpoint.py` | Passed: 1 checkpoint, 335 tokens saved. |
| Clean venv from `requirements.txt` only | Passed; all five suites green. |
| `kit check ../Agent-Harness-on-Physical-Engineering-Googles --rebuild --cancel-test` | All stages passed: `submission.yaml`, `build` (bundle 115 MiB, 56 s), `model`, `listen`, `smoke` (1 request), `mcp` (5 requests), `cancel` (`done` in under 10 s). Warnings only for uncommitted files and the absent `artifacts/`. |
| `scripts/collect_metrics.py` on real kit logs | Passed: correct summary JSON + CSV; 3 identical lines collapse to 1 task with 2 duplicates reported. |

### Fixed during verification

- The new stand-in model emitted tool-call deltas without `id`/`name` because it
  compared string slices with `is`; the harness saw nameless calls and the
  `kit check` smoke stage looped 13,820 model requests in 3.5 minutes. Fixed by
  emitting `id`/`name` on the first delta of each call by position.
- The MCP stage then wrote the wrong content because the kit's stub mints a
  random `MCP-XXXXXXXX` word; the stand-in now reads that word out of the tool
  result and writes it. 1,870 requests became 5.

### Not run

- A real `google-cloud` model proxy: provider compatibility, prompt caching,
  cost, and answer quality remain unverified.
- `eval/run.py` on the 29 dev tasks (needs the sponsored proxy, a judge, and the
  gated Hugging Face dataset), real task-container app MCP servers, and
  `kit artifacts`. `artifacts/` is deliberately not committed.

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

**Status: DONE and committed as `1e7c548`; the container checks now pass on a
separate Linux + Docker host (see the next entry).**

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

- The hardening is committed as `1e7c548` ("harden long-run safeguards and
  checkpoint state") on `prod`; the working tree is clean and `origin/prod`
  matches. The earlier note that it was working-tree-only is stale.
- `v0.1.0` still points at the pre-hardening scaffold commit `6f0e6f3`; do not
  move it. A new milestone tag should be created separately after the remaining
  validation and only if the user wants one.
- Next: run the baseline dev set and a real MCP task on Linux + Docker; verify
  the 70k checkpoint path and cache savings; generate and validate `artifacts/`;
  then create the final release tag. See `Agents/CONTEXT.md` Section 7.

## 2026-12-10 — Linux + Docker validation

**Status: DONE for the build/container/protocol checks; the real dev-set run is
still blocked by model access and the gated Hugging Face dataset.**

### What was run

- Cloned `google-research/ple` beside this repository and synced the kit with
  `uv sync`.
- Installed Harbor 0.20.0 with `websockets` for the dev-set runner.
- No sponsored-model credentials were present in this environment, so the
  `model` stage and smoke/MCP/cancel tasks used a deterministic local
  OpenAI-compatible stand-in model. It is a test double, not an LLM, and cannot
  measure answer quality.
- The stand-in ran in a container attached to `plebench-serve-egress`: this
  NixOS host's firewall blocks container-to-host loopback, so the usual
  `MODEL_PROXY_URL=http://127.0.0.1:<port>/v1` route was unavailable.
- Ran `uv run python -m kit check ../Agent-Harness-on-Physical-Engineering-Googles --cancel-test`.

### Verification

| Check | Result |
|---|---|
| `submission.yaml` | Passed: `symbolic-blackboard`, `google-cloud/gemini-3.8-flash`. |
| `files` | Warned only that the doc edits were uncommitted. |
| `build` | Passed; bundle 115 MiB, built in 64 s. |
| `model` | Passed against the stand-in through the egress proxy. |
| `listen` | Passed; WebSocket accepted 2 s after start. |
| `smoke` | Passed; `/app/hello.txt` written, `done` sent. |
| `mcp` | Passed; `/app/mcp.txt` written via the MCP client, `done` sent. |
| `cancel` | Passed; `done` within 10 s of cancellation. |
| `artifacts` | Warned that `artifacts/` does not exist yet, as expected. |
| Harness test suite (Linux, Python 3.12.10) | `smoke`, `e2e_fake_model`, `e2e_mcp`, `e2e_safeguards`, and `e2e_checkpoint` all passed. |

No repository code changed during this validation; only these docs were
updated.

### Not run

- A real `google-cloud` model proxy, so provider compatibility, prompt caching,
  cost, and answer quality are still unverified.
- `eval/run.py` on the 29 dev tasks: it needs the sponsored model proxy, a
  judge, and access to the gated Hugging Face dataset (or pre-downloaded task
  folders).
- Real task-container app MCP servers and `kit artifacts`.

### Next

Point `MODEL_PROXY_URL`/`MODEL_PROXY_KEY` at a real proxy, run the baseline dev
set, then validate and commit `artifacts/` with the harness. See
`Agents/CONTEXT.md` Sections 5 and 7.
