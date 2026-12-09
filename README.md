# PLE symbolic blackboard harness

An autonomous engineering-agent harness for
[Physical-Engineering's Last Exam (PLE)](https://github.com/google-research/ple).
It is a WebSocket server (`serve.py`) that drives a sponsored `google-cloud/*`
model through engineering tasks in an isolated task container, with five small
deterministic symbolic layers available as ablation flags.

## Layout

```
submission.yaml            model_api + install/serve commands
serve.py                   WebSocket endpoint; hands each task to harness.solve
harness.py                 Main tool-calling loop + ablation flags
taskbridge.py              Vendored Apache-2.0 PLE protocol implementation
core/
  llm.py                   Unified OpenAI-compatible client + token/cost accounting
  blackboard.py            Pydantic-validated shared state + compact slice
  atms.py                  Provenance dependency walk -> STALE flags
  qualitative_gate.py      Zero-token pint unit/plausibility checks
  nogoods.py               Append-only deterministic failure memory
  telemetry.py             Per-task trace_metrics.json
playbooks/                 Advisory CBR checklists per discipline
tests/smoke.py             Dependency-free smoke tests (modules + server handshake)
Agents/                    Competition rules, architecture, context, completion log
```

## Quick start (local dev)

```bash
uv sync
uv run python tests/smoke.py
PORT=8765 MODEL_NAME=local-dev uv run python serve.py   # starts the WS server
```

The evaluator injects `MODEL_BASE_URL`, `MODEL_API_KEY`, and `MODEL_NAME`.
Local runs can point them at any OpenAI-compatible endpoint.

## Ablation flags

All default to the baseline (disabled):

| Flag | Layer |
|---|---|
| `ENABLE_BLACKBOARD` | Shared blackboard tool + result pruning counter |
| `ENABLE_QUAL_GATE` | `check_value` tool backed by pint |
| `ENABLE_ATMS` | Provenance dependency walk and STALE invalidation |
| `ENABLE_NOGOODS` | Inject deterministic failure memory into the prompt |
| `ENABLE_CBR` | Inject the discipline playbook at Step 0 |

Every task writes `trace_metrics.json` (in `$HOME`, override with
`TRACE_METRICS_PATH`) and logs a one-line `TRACE_METRICS {...}` record.

## Submission checks

Run from a clone of `google-research/ple` (Docker required):

```bash
uv run python -m kit check ../harness
uv run python eval/run.py ../harness
uv run python -m kit artifacts ../harness
```
