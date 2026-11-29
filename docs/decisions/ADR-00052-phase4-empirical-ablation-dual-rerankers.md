# ADR-00052: Phase 4 Empirical Form-Ablation Cohort, Snapshot Builder & Dual-Reranker Sweep

- **ADR ID**: ADR-00052
- **Filename**: `ADR-00052-phase4-empirical-ablation-dual-rerankers.md`
- **Date**: 2026-11-29 03:11 UTC
- **Status**: ACCEPTED
- **Target Subsystem**: `knowledge_graph` / `embedding` / `tools` / `tests` / `docs`
- **Linked Commits**: [`fa8c02a`](../../embedding/reranker.py), [`fa8c02a`](../../knowledge_graph/ablation.py), [`fa8c02a`](../../tools/eval_kg_form_ablation.py), [`fa8c02a`](../../tools/build_phase4_ablation_snapshot.py), [`fa8c02a`](../../tests/tools/test_phase4_ablation_cohort_adr00052.py)

---

## 1. Context & Problem Statement

With [`ADR-00045`](ADR-00045-canonical-sec-edgar-filing-registry-----.md)–[`ADR-00051`](ADR-00051-governance-raw-materials-distress-delist.md) all `ACCEPTED`, YarnBall's SEC EDGAR ingestion pipeline now supports all 33 canonical forms, 9 statutory exhibits (`Ex. 2`, `8`, `10`, `21`, `95`, `96`, `99.1`, US-GAAP/IFRS XBRL), and 4 graph layers (`DOMAIN1_OPERATIONAL`, `GOVERNANCE_INTERLOCK`, `CAPITAL_OWNERSHIP`, `FINANCING_OFFERING`). Meanwhile, [`ADR-00047`](ADR-00047-kg-form-ablation-embedder-reranker-study.md) delivered the 4-pillar offline evaluation engine ([`knowledge_graph/ablation.py`](../../knowledge_graph/ablation.py)) and CLI ([`tools/eval_kg_form_ablation.py`](../../tools/eval_kg_form_ablation.py)).

However, executing the live **Phase 4 Empirical Form-Ablation & Embedder/Reranker Benchmark Sweep** requires closing three concrete operational gaps before any SEC form or retrieval model may be promoted to production defaults (`ADR-00047` Invariant #5):

1. **No Reproducible Multi-Sector Cohort Snapshot Builder**:
   - [`tools/build_kg_snapshot.py`](../../tools/build_kg_snapshot.py) currently reads legacy `data/sec_filings/*` bundles (only 5 mega-cap tech issuers from earlier tests) and does not orchestrate single-pass harvesting/extraction across all 11 S&P 500 GICS sectors, Tier-1 foreign counterparties (`20-F`/`40-F`/`6-K`/`Ex. 8`), Phase 2b–2d opt-in forms (`Ex. 10`, XBRL DIO, corporate actions, `DEF 14A`, `SD`/`Ex. 95`/`Ex. 96`, `NT`/`25`), and `OPTIONAL_ABLATION` stress controls (`Form 4` / `13F-HR`) into a single unified, `(form_type, sec_graph_layer)`-tagged Parquet snapshot (`nodes.parquet`, `edges.parquet`, `chunks.parquet`).
2. **Incompatible Default Reranker Checkpoint & Single-Reranker Arm (`E3`)**:
   - [`embedding/reranker.py`](../../embedding/reranker.py) currently sets `DEFAULT_RERANKER_MODEL = "Qwen/Qwen3-Reranker-0.6B"` while loading through `sentence_transformers.CrossEncoder(...)`, which expects a sequence-classification head rather than a raw causal-LM `yes`/`no` logit checkpoint.
   - Local CPU smoke testing on the workstation hardware demonstrated that two verified `CrossEncoder`-compatible checkpoints load cleanly and rank accurately out of the box—**`BAAI/bge-reranker-v2-m3`** (~`7.35 s` warm / 40 passages, razor-sharp separation `0.9983` vs. `0.0000`) and **`tomaarsen/Qwen3-Reranker-0.6B-seq-cls`** (~`9.10 s` warm / 40 passages, `0.7083` vs. `0.3428`)—motivating a controlled head-to-head comparison of **both** cross-encoders (`E3a` vs. `E3b`) against `E1`, `E2`, and `E2b`.
3. **No Validated Gold Chunk-Cited Query Benchmark (`queries_gold.jsonl`)**:
   - Pillar 4 retrieval metrics (`Recall@5`, `Recall@10`, `MRR@10`, `nDCG@10` + paired bootstrap 95% CIs) require a fixed, auditable gold query set whose `relevant_chunk_ids` are mechanically verified against the built `chunks.parquet`.

---

## 2. Decision Drivers & Constraints

1. **Modest 8 GB Hardware Tractability**: Single-pass local extraction (`yarnball-qwen:7b` via Ollama) and multi-arm embedding (`qwen3-embedding:0.6b`/`4b`/`8b`) + CPU-pinned cross-encoder reranking must complete cleanly on an 8 GB VRAM laptop GPU with zero cloud spend, supporting per-ticker checkpoint/resume.
2. **All-11-Sector & Cross-Border Coverage ($\mathcal{C}_{15}$)**: The benchmark cohort must span all 11 S&P 500 GICS sectors (exercising both physical-inventory XBRL DIO sectors and excluded non-physical sectors) plus 4 Tier-1 foreign upstream suppliers (`TSM`, `ASML`, `NVO`, `ENB`), anchored at a single immutable `PiTContext(as_of=date(2025, 6, 30), mode="historical")` ([`ADR-00033`](ADR-00033-bitemporal-pit-contract-for-read-paths--.md)).
3. **Zero-Variance Single-Pass LOFO Discipline**: All form-ladder and Leave-One-Form-Out cells must slice the **same** persisted Parquet snapshot (`nodes.parquet`, `edges.parquet`, `chunks.parquet`) deterministically via `filter_snapshot_by_forms_and_layer`.
4. **Honest `CrossEncoder` Compatibility & Dual-Reranker Comparison**: Fix `DEFAULT_RERANKER_MODEL` to `"BAAI/bge-reranker-v2-m3"` and evaluate `E1`, `E2`, `E2b`, `E3a` (`BAAI/bge-reranker-v2-m3`), and `E3b` (`tomaarsen/Qwen3-Reranker-0.6B-seq-cls`) head-to-head under identical `1024`-d vector parity and CPU latency telemetry.
5. **Strict Promotion Gate Separation (`ADR-00047` Invariant #5)**: This ADR delivers the reproducible cohort builder, dual-reranker wiring, gold-query validator, and empirical sweep artifacts (`ablation_scorecard.json`, `ablation_report.md`, PNG charts). No production default (`default_batch_harvest` in [`ingestion/sec/canon.py`](../../ingestion/sec/canon.py) or `_DEFAULT_MODEL` in [`embedding/embedder.py`](../../embedding/embedder.py)) may be mutated until the committed scorecard verdicts are reviewed and explicitly approved.
6. **Zero New Cross-Package Import Cycles & Data-Source Rules**: No Finnhub calls (`.agents/rules/data_sources.md`); `embedding/` stays independent of `knowledge_graph/` and `ingestion/`; `contagion/` stays a pure leaf.

---

## 3. Considered Alternatives & Rejection Rationale

- **Alternative A: Run Phase 4 over the legacy 5-ticker `data/sec_filings/` tech-only directory (`AAPL`, `AMZN`, `GOOGL`, `MSFT`, `NVDA`).** Rejected. Excludes 8 of 11 GICS sectors, lacks foreign `20-F`/`40-F`/`6-K`, lacks `DEF 14A` `GOVERNANCE_INTERLOCK` isolation, lacks corporate actions and raw-materials/mine-safety filings, and cannot validate physical vs. non-physical XBRL DIO guards.
- **Alternative B: Start immediately with a 33–50 ticker multi-year cohort before validating the end-to-end sweep.** Rejected. Multiplies local 8 GB single-pass `yarnball-qwen:7b` extraction wall-clock time $2\text{–}3\times$ without adding new GICS sectors or form categories; a 15-issuer stratified cohort ($\mathcal{C}_{15}$) exercises every sector and form family cleanly and can be scaled up later via CLI flags if needed.
- **Alternative C: Keep raw `"Qwen/Qwen3-Reranker-0.6B"` as `DEFAULT_RERANKER_MODEL` in `embedding/reranker.py`.** Rejected. Passing a causal-LM checkpoint directly to `sentence_transformers.CrossEncoder` initializes a random classification head; `"BAAI/bge-reranker-v2-m3"` and `"tomaarsen/Qwen3-Reranker-0.6B-seq-cls"` are verified `CrossEncoder`-native checkpoints already cached and CPU-validated locally.

---

## 4. Decision Outcome

### 4.1 Dual-Reranker Arm Extension ([`embedding/reranker.py`](../../embedding/reranker.py) & [`knowledge_graph/ablation.py`](../../knowledge_graph/ablation.py))

1. **Fix Default Cross-Encoder Checkpoint ([`embedding/reranker.py`](../../embedding/reranker.py))**:
   - Update `DEFAULT_RERANKER_MODEL: str = "BAAI/bge-reranker-v2-m3"` and add `QWEN3_SEQ_CLS_RERANKER_MODEL: str = "tomaarsen/Qwen3-Reranker-0.6B-seq-cls"` (both verified locally on CPU through `LocalCrossEncoderReranker`).
2. **Extend `DEFAULT_EMBEDDER_ARMS` ([`knowledge_graph/ablation.py`](../../knowledge_graph/ablation.py))**:
   - Keep `E1` (`qwen3-embedding:0.6b`), `E2` (`qwen3-embedding:4b` MRL `1024`-d), `E2b` (`qwen3-embedding:8b` MRL `1024`-d offline ceiling), and `E3` (backward-compatible alias using `DEFAULT_RERANKER_MODEL`).
   - Add two explicit dual-reranker arms:
     - **`E3a`**: `qwen3-embedding:0.6b` + `BAAI/bge-reranker-v2-m3` (`live_deployable=True`)
     - **`E3b`**: `qwen3-embedding:0.6b` + `tomaarsen/Qwen3-Reranker-0.6B-seq-cls` (`live_deployable=True`)
   - Update [`tools/eval_kg_form_ablation.py`](../../tools/eval_kg_form_ablation.py) help text so `--arms E1,E2,E2b,E3a,E3b` is first-class and documented.

#### Embedder & Dual-Reranker Decision Process

```mermaid
%%{init: {"flowchart": {"htmlLabels": false, "wrappingWidth": 420, "padding": 20}}}%%
flowchart TD
    Corpus["Parquet Snapshot + queries_gold.jsonl"]

    Corpus --> E1["E1 Baseline: qwen3-embedding:0.6b (1024-d)"]
    Corpus --> E2["E2 Scale: qwen3-embedding:4b (MRL 1024-d)"]
    Corpus --> E2b["E2b Ceiling: qwen3-embedding:8b (Offline)"]
    Corpus --> E3_S1["Stage 1: RRF Top-M=40 (0.6b)"]

    E3_S1 --> E3a["E3a: BAAI/bge-reranker-v2-m3 (CPU)"]
    E3_S1 --> E3b["E3b: Qwen3-Reranker-0.6B-seq-cls (CPU)"]

    E1 --> Gate1{"Live Arm Beats E1 (>= +0.03, CI_low > 0)?"}
    E2 --> Gate1
    E3a --> Gate1
    E3b --> Gate1

    Gate1 -->|"Yes"| Gate2{"CPU P95 <= 250 ms & 0 MB VRAM Eviction?"}
    Gate2 -->|"Pass"| Promote["Promote Winning Arm (Human Review)"]
    Gate2 -->|"Fail"| KeepE1_Opt["Keep E1; Tune top_m or INT8 ONNX"]

    Gate1 -->|"No"| Diag{"Compare vs E2b (8B Ceiling)"}
    E2b --> Diag

    Diag -->|"Flat (E2b ~= E1)"| KeepE1_Forms["Keep E1; Focus on Forms & Chunking"]
    Diag -->|"Headroom (E2b >> E1)"| Distill["Keep E1; Future Distillation ADR"]
```

### 4.2 Stratified 15-Issuer Cohort & Single-Pass Snapshot Builder (`tools/build_phase4_ablation_snapshot.py`)

Create `tools/build_phase4_ablation_snapshot.py` providing a declarative, reproducible Phase 4 cohort registry and offline-capable Parquet snapshot builder:

1. **Fixed 15-Issuer Stratified Cohort (`PHASE4_STRATIFIED_COHORT_15`)** anchored at `fiscal_year = 2024`, `as_of = "2025-06-30"`:
   - **11 Domestic S&P 500 Issuers (1 per GICS sector)**:
     - Information Technology: `AAPL` (physical inventory, sole-source overseas foundry)
     - Health Care: `UNH` (physical/PBM contracts, `Ex. 10`)
     - Financials: `JPM` (non-physical XBRL DIO exclusion control + `DEF 14A`)
     - Energy: `XOM` (physical inventory, pipelines/refining, `Ex. 10` off-take)
     - Industrials: `GE` (spin-off corporate actions `Form 10` / TSA + aerospace supply)
     - Materials: `LIN` (physical inventory, industrial gases, `Form SD` / `Ex. 95` / `Ex. 96`)
     - Consumer Staples: `PG` (physical inventory, packaging/commodities)
     - Consumer Discretionary: `AMZN` (logistics/cloud infrastructure)
     - Communication Services: `VZ` (non-physical XBRL DIO exclusion control)
     - Utilities: `NEE` (non-physical XBRL DIO exclusion control, PPAs `Ex. 10`)
     - Real Estate: `PLD` (non-physical XBRL DIO exclusion control, `Item 2` sector gleaning)
   - **4 Tier-1 Foreign Upstream Suppliers (`ADR-00049`)**:
     - `TSM` (`20-F`, `6-K`, `Ex. 8`, `ifrs-full` TWD DIO)
     - `ASML` (`20-F`, `6-K`, `Ex. 8`, `ifrs-full` EUR DIO)
     - `NVO` (`20-F`, `6-K`, `Ex. 8`, European pharma)
     - `ENB` (`40-F`, `6-K`, Canadian MJDS pipeline)
2. **Single-Pass Multi-Form Harvesting & Tagged Parquet Export**:
   - Supports `--stage-only` (harvest SEC EDGAR filings via `HistoricalSECHarvester` into `data/eval/adr00052/raw_filings/` without running LLM extraction), `--extract-from-staged` (run checkpointed single-pass `yarnball-qwen:7b` extraction + XBRL DIO priors into `nodes.parquet`, `edges.parquet`, `chunks.parquet` under `data/eval/adr00052/snapshot/`), and `--mock-extract` (deterministic zero-LLM extraction mode for CI & dry-run verification).
   - Every persisted edge and chunk carries normalized `form_type`, canonical `sec_graph_layer` (`DOMAIN1_OPERATIONAL`, `GOVERNANCE_INTERLOCK`, `CAPITAL_OWNERSHIP`, `FINANCING_OFFERING`), `valid_from` (`actionable_session`), and `evidence_chunk_ids`.
   - Supports optional `--include-stress-controls` injecting `Form 4` / `13F-HR` ownership controls so `FLAT` vs. `LAYERED` hub-collapse protection is measured directly on the same snapshot.

### 4.3 Auditable Gold Query Set & Validator (`data/eval/adr00052/queries_gold.jsonl`)

1. **Gold Query Validation Utility** (in [`knowledge_graph/ablation.py`](../../knowledge_graph/ablation.py) + invoked by `tools/build_phase4_ablation_snapshot.py` and [`tools/eval_kg_form_ablation.py`](../../tools/eval_kg_form_ablation.py)):
   - Add `validate_gold_queries_against_chunks(gold_queries, chunks) -> Dict[str, Any]` verifying:
     - Every `query_id` is unique and non-empty.
     - Every `relevant_chunk_id` resolves cleanly in `chunks.parquet` (fail-fast error on dangling/hallucinated chunk IDs).
     - Stratification summary across `form_types` (target: `30–40` verified queries spanning domestic `10-K`/`10-Q`/`8-K`, `Ex. 10`, foreign `20-F`/`40-F`/`6-K`, corporate actions, and raw-materials/distress).
2. **Reproducible Sweep Execution & Artifact Layout**:
   - Once the snapshot and verified `queries_gold.jsonl` are built, run:
     ```bash
     MPLCONFIGDIR=/tmp/matplotlib .venv/bin/python tools/eval_kg_form_ablation.py \
       --snapshot-dir data/eval/adr00052/snapshot \
       --as-of 2025-06-30 \
       --queries-jsonl data/eval/adr00052/queries_gold.jsonl \
       --rejection-dir data/rejection_queue \
       --layers layered,flat \
       --arms E1,E2,E2b,E3a,E3b \
       --batch-gpu \
       --output-dir data/eval/adr00052/run_01
     ```
   - Emits `ablation_scorecard.json`, `ablation_report.md`, `lofo_delta_heatmap.png`, `embedder_recall_vs_latency.png`, and `modularity_vs_dropped_impact.png` for human review before any promotion commits.

---

## 5. Invariants & Guardrails

1. **`CrossEncoder` Compatibility Invariant**: `DEFAULT_RERANKER_MODEL` and every arm in `DEFAULT_EMBEDDER_ARMS` with `use_reranker=True` must reference a verified `CrossEncoder`-compatible checkpoint (`BAAI/bge-reranker-v2-m3` or `tomaarsen/Qwen3-Reranker-0.6B-seq-cls`).
2. **All-11-Sector Cohort Completeness**: `PHASE4_STRATIFIED_COHORT_15` must cover all 11 GICS sectors plus 4 Tier-1 foreign counterparties (`TSM`, `ASML`, `NVO`, `ENB`), verified by unit test.
3. **Zero Dangling Gold Chunk IDs**: `validate_gold_queries_against_chunks` must fail closed if any gold query references a `chunk_id` absent from `chunks.parquet`.
4. **Zero Unmeasured Production Mutations (`ADR-00047` Invariant #5)**: Implementing `ADR-00052` must **not** alter `get_default_harvest_forms()` in [`ingestion/sec/canon.py`](../../ingestion/sec/canon.py) or `_DEFAULT_MODEL` in [`embedding/embedder.py`](../../embedding/embedder.py) prior to reviewing the empirical `ablation_scorecard.json` verdicts.
5. **Strict PiT & Data-Source Discipline**: Every built snapshot row anchors `valid_from` via `actionable_session`, evaluates at fixed `as_of = 2025-06-30`, and uses zero Finnhub calls.

---

## 6. Verification Plan

1. **New Phase 4 Cohort, Dual-Reranker & Validator Test Suite** (`tests/tools/test_phase4_ablation_cohort_adr00052.py`):
   - Verify `PHASE4_STRATIFIED_COHORT_15` spans all 11 GICS sectors + 4 foreign counterparties (`TSM`, `ASML`, `NVO`, `ENB`) with unique tickers/CIKs.
   - Verify `DEFAULT_RERANKER_MODEL == "BAAI/bge-reranker-v2-m3"` and `DEFAULT_EMBEDDER_ARMS` contains `E1`, `E2`, `E2b`, `E3`, `E3a`, and `E3b` with exact model strings and `live_deployable` flags.
   - Verify `validate_gold_queries_against_chunks` passes on valid chunk-cited queries and raises `ValueError` on dangling `chunk_id`s or duplicate `query_id`s.
   - Run an end-to-end offline smoke test of `tools/build_phase4_ablation_snapshot.py --mock-extract` followed by `tools/eval_kg_form_ablation.py --mock --arms E1,E2,E2b,E3a,E3b` on a temporary directory, confirming all 5 arms, LOFO deltas, `layered` vs. `flat` isolation, and PNG/Markdown/JSON artifacts render cleanly.
   - Update [`tests/knowledge_graph/test_kg_form_ablation_adr00047.py`](../../tests/knowledge_graph/test_kg_form_ablation_adr00047.py) if any assertion checks `DEFAULT_RERANKER_MODEL` verbatim.
2. **Full-Corpus Static & Regression Gate**:
   - `.venv/bin/mypy` (0 errors across full corpus + new CLI/tests).
   - `MPLCONFIGDIR=/tmp/matplotlib .venv/bin/pytest --ignore=tests/knowledge_graph/test_embedding_store.py -q`, including [`tests/docs/test_adr_integrity.py`](../../tests/docs/test_adr_integrity.py) and [`tests/docs/test_docs_integrity.py`](../../tests/docs/test_docs_integrity.py) (updating `Table 0.4` `tools` `.py` count `11` $\rightarrow$ `12` in [`docs/technical-report/00-system-atlas.md`](../../docs/technical-report/00-system-atlas.md) and referencing the new CLI in `docs/reference/`).
   - `.venv/bin/graphify update .`.

---

## 7. Consequences & Downstream Impact

- **Positive / Guarantees**:
  - Turns Phase 4 from an ad-hoc experiment into a single-command, checkpointed, fully auditable scientific pipeline spanning all 11 GICS sectors, foreign upstream suppliers, all Phase 2a–2d SEC forms, and all 5 retrieval arms (`E1`, `E2`, `E2b`, `E3a`, `E3b`).
  - Fixes the `CrossEncoder` default model mismatch before live benchmarking begins.
- **Negative / Trade-offs**:
  - Adds one CLI script (`tools/build_phase4_ablation_snapshot.py`, incrementing `tools` `.py` count `11` $\rightarrow$ `12` in `00-system-atlas.md`).
  - Running the full live extraction + 5-arm sweep on real SEC filings for 15 issuers requires dedicated local runtime (~30–60 min offline GPU extraction + ~10–15 min 5-arm embedding/reranking), mitigated by per-ticker checkpoint/resume.
