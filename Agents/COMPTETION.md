# COMPETITION_AGENT.md — PLE Strategy, Research Thesis & Writeup Spec

Use this document as ground truth for competition rules, research hypotheses, experiment design, and drafting the Kaggle Writeup.

## 1. Competition Overview & Scoring Mechanics
* **Benchmark:** Physical-Engineering's Last Exam (PLE) — 85 expert-reviewed, long-horizon tasks across **Structural, Civil, Electrical, and Mechanical** engineering (`29` public dev tasks, `56` hidden test tasks).
* **Hidden Test Discipline Skew:**
  * Mechanical: **23 tasks (41%)**
  * Electrical: **18 tasks (32%)**
  * Civil: **9 tasks (16%)**
  * Structural: **6 tasks (11%)**
  * *Strategic priority:* Mechanical + Electrical account for **73%** of Stage 2. Prioritize MEP/HVAC, piping, electrical schedules, load calcs, and IFC4/CAD verification.

### Two-Stage Evaluation
1. **Stage 1 (Qualification Gate — Top 100 advance):**
   * Must pass automated `kit check` and `kit artifacts` verification.
   * Judged on a **100-point Kaggle Writeup (≤ 2,000 words)** + 3 required figures + Media Gallery cover image + 40-char commit SHA.
   * Local dev runs may use any personal API or self-hosted open-weight model/judge, provided the setup is documented and `submission.yaml` is set to one of the 11 sponsored `google-cloud/<id>` models before committing.
2. **Stage 2 (Prize Ranking — $400,000 Pool: $250k / $100k / $50k):**
   * Each finalist runs **3 independent times × 56 hidden tasks = 168 runs** (6-hour limit per task).
   * Graded by executable verifiers (physics, CAD/IFC4 geometry, constraints) + LLM judge (`Claude Opus 5.5`) on a `0.0–1.0` scale.
   * **Pareto Frontier Rule:** Finalists must achieve mean score **≥ 0.138** and lie on the **performance-cost Pareto frontier**. Top 3 by mean score *on the frontier* win prizes.
   * *Implication:* High accuracy with runaway token spend can be dominated and knocked off the frontier. Cost efficiency and low run-to-run variance are first-class engineering objectives.

### Sponsored Stage 2 Models (11 Total)
`google-cloud/gemini-4-carbon`, `google-cloud/gemini-4-neon`, `google-cloud/gemini-4-hydrogen`, `google-cloud/gemini-4-argon`, `google-cloud/gemini-3.8-flash`, `google-cloud/gemini-3.1-pro-preview`, `google-cloud/gemma-4-26b`, `google-cloud/claude-opus-5-5`, `google-cloud/gpt-oss-120b`, `google-cloud/glm-5.2`, `google-cloud/llama-4-maverick`.

## 2. Problem Statement
Frontier coding agents peak near **50.6%–50.7%** on PLE while burning an average of **~27M tokens and 63 minutes per task**. The core bottleneck is multi-file engineering coordination across ~61 interdependent files per project (CAD/BIM drawings, calculation workbooks, schedules, specs, emails, and superseded revisions).

Observed baseline failure modes to target and categorize:
1. **Context rot & token bloat** from dumping raw file/tool outputs into linear ReAct logs.
2. **Superseded revision blindness** (using stale numbers after a later email or drawing revision overrides them).
3. **Silent unit & physical-scale errors** (`kPa` vs. `psi`, `mm` vs. `in`, impossible loads/flows).
4. **Retry oscillation & high variance** (repeating broken geometric/code fixes across turns).
5. **Ad-hoc workflows** (skipping code tables, schedule footnotes, or quitting early).

## 3. Our Solution: Reviving 5 Pre-2000 Symbolic Engineering Paradigms
Classical pre-2000 engineering AI architectures failed during the AI Winter because humans could not hand-code rules or parse unstructured project folders. Pairing an LLM (as perception & synthesis layer) with **five lightweight Python symbolic modules** resolves both eras' weaknesses:

| Layer | Pre-2000 Inspiration | Modern Lightweight Implementation | Conflict Guardrail |
| :--- | :--- | :--- | :--- |
| **Blackboard** | Nii (1986); Sriram & Fenves | Shared `blackboard.json` + aggressive pruning of raw tool logs | Keep schema flat; prevent bookkeeping bloat |
| **CBR Playbooks** | Kolodner (1993); Maher | Short discipline Markdown checklists injected at Step 0 | Strictly advisory so opportunistic clues override rigid plans |
| **ATMS Provenance** | Doyle (1979); de Kleer (1986) | 3 fields (`source_file`, `revision`, `depends_on`) + stale flagger | No multi-world branching explosion |
| **Qualitative Physics** | de Kleer & Brown (1984); Forbus (1984) | Zero-token `pint` dimensional checks + physical bounds | Soft warning/reject only; never triggers hard pruning |
| **Nogood Learning** | Stallman & Sussman (1977) | Append-only `nogoods.json` | Populated *only* by deterministic verifier failures |

### Real-World Benefit for Physical Engineers
This harness shifts engineers from manual multi-file wrangling to supervisory engineering:
* **Stampable audit trails (ATMS):** Every output links to its exact source file and revision for fast PE sign-off.
* **No more revision-driven rework:** Automatic stale-calc flagging catches late RFIs/emails before construction.
* **Zero-fatigue unit/sanity checking:** Catches silent unit bugs before senior review.
* **Executable institutional memory:** Playbooks + Nogoods help junior engineers avoid repeating past design clashes.

## 4. Testable Hypotheses & Controlled Ablation Plan
Build and benchmark incrementally on the 29 dev tasks—never jump straight to a 5-layer monolith without baseline data:
* **H1 (Efficiency):** Blackboard compaction cuts average token spend by ≥ 40% at equal or higher accuracy.
* **H2 (Accuracy):** Deterministic Qualitative Gate + ATMS provenance eliminates silent unit and superseded-revision failures.
* **H3 (Stability):** Deterministic Nogood logging + CBR playbooks reduces run-to-run variance across repeated runs.
* **H4 (Generalizability):** Deterministic guardrails improve scores across **at least two distinct model families** (required for Stage 1 rubric).

### Required Experiment Matrix
1. **Baseline:** Unmodified starter harness on 29 dev tasks → establishes baseline score, cost, and real failure taxonomy.
2. **Ablations (Primary Model):**
   * Baseline
   * `+ Blackboard`
   * `+ Qualitative Gate`
   * `+ ATMS Provenance`
   * `+ Nogoods & CBR Playbooks`
3. **Negative Results Log:** Explicitly document at least 1–2 ideas that degraded score or inflated cost (e.g., verbose symbolic bookkeeping or over-aggressive pruning) for the rubric.
4. **Cross-Model Generalizability:** Run full harness on all 29 dev tasks with **≥ 2 models from different families** (e.g., a Gemini 4 model + Claude or an open-weight model).
5. **Scaling Sweep:** Measure score vs. compute budget (token/step caps or verification rounds) to mark the accuracy plateau.

## 5. Stage 1 Writeup Rubric & Hard Constraints (≤ 2,000 Words)
Write for an ML researcher with no civil/mechanical/electrical background. Put the headline finding and 40-char Commit SHA at the very top.

| Rubric Criterion | Points | Word Budget | Mandatory Deliverable |
| :--- | :---: | :---: | :--- |
| **Insight & Failure Analysis** | 25 | ~500 | **Figure 3** (29-task failure breakdown), controlled ablation table, and negative results |
| **Engineering Reasoning** | 25 | ~450 | Concrete dev-task walkthrough comparing Licensed Engineer vs. Agent trajectory |
| **Efficiency & Scaling** | 20 | ~300 | **Figure 2** (score-vs-cost plot marking plateau & remaining headroom) |
| **Cross-Model Generalizability** | 15 | ~300 | Multi-model comparison table (≥ 2 models/families) + universal vs. model-specific gains |
| **Clarity & Visuals** | 15 | ~400 | **Figure 1** (architecture diagram), Media Gallery cover image, ≤ 2,000 words total |

## 6. Execution Sequence
1. **Baseline first:** Clone `google-research/ple`, pass `kit check`, run 29 dev tasks on starter harness, log failure modes.
2. **Build & ablate layer by layer:** Implement `blackboard.py` → `qualitative_gate.py` → `atms.py` → `nogoods.py` + `playbooks/`, logging `trace_metrics.json` at each step.
3. **Cross-model & scaling runs:** Benchmark ≥ 2 model families and compute-budget points; generate Figures 1–3 from real logs.
4. **Lock & submit:** Set `submission.yaml` to chosen `google-cloud/<id>` model, verify `kit check` & `kit artifacts`, push single commit with unpacked `artifacts/`, and submit the Kaggle Writeup with the 40-char commit SHA.