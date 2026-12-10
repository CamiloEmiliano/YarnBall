# ADR-00053: Air-Gapped Two-Zone Architecture, Standalone `collectors` Ingress & Encrypted Core Boundary

- **ADR ID**: ADR-00053
- **Filename**: `ADR-00053-airgapped-two-zone-collectors-diode-arch.md`
- **Date**: 2026-12-01 08:43 UTC
- **Status**: ACCEPTED
- **Target Subsystem**: `docker` / `ingestion` / `streaming` / `embedding` / `explorer` / `sft_pipeline` / `docs`
- **Linked Commits**: [`85acced`](../../ingestion/sec/canon.py), [`2b6e8f9`](../../ingestion/sec/diode_reader.py), [`2d3e604`](../../ingestion/sec/exhibit_filters.py), [`5108521`](../../tests/ingestion/sec/test_zone_b_sec_isolation.py), [`b2a831b`](../../ingestion/news/diode_reader.py), [`fb18462`](../../streaming/consumer.py), [`be1e835`](../../tools/scheduler.py), [`c1d0a34`](../../tests/ingestion/news/test_zone_b_news_isolation.py), [`504683f`](../../ingestion/market/diode_reader.py), [`830922a`](../../ingestion/market/harvester.py), [`929e635`](../../ingestion/market/__init__.py), [`3e936d4`](../../tests/ingestion/market/test_zone_b_market_isolation.py), [`617c45f`](../../embedding/reranker.py), [`c6ddb39`](../../docker-compose.yml), [`1fb90ee`](../../tests/test_zone_b_airgap_topology.py)

---

## 1. Context & Problem Statement

YarnBall is evolving from a local single-user research prototype into an architecture capable of supporting **external/multi-tenant client deployments**, a **private next-generation upgraded + RLAIF model (v2)**, and **shared multi-project public market data infrastructure** (including ~12 GB/day IEX TOPS historical PCAP feeds).

Inspecting the current deployment topology and package graph surfaces four concrete structural leaks that violate an **air-gapped sensitive core** security posture:

1. **Flat Network Topology & Over-Privileged Containers ([`docker-compose.yml`](../../docker-compose.yml))**:
   - No Docker `networks:` isolation exists; `postgres`, `memgraph`, `memgraph_lab`, `kafka`, `stream_consumer`, `memgraph_consumer`, `retriever`, and `finnhub_scheduler` all share one default bridge with unrestricted outbound internet egress.
   - Every container mounts the monolithic `env_file: .env`, exposing external vendor tokens (`FINNHUB_API_KEY`, remote GPU/Hub tokens) to internal serving services and exposing internal database credentials (`POSTGRES_PASSWORD`, `MEMGRAPH_PASSWORD`) to the internet-facing `finnhub_scheduler`.
   - `finnhub_scheduler` depends directly on `postgres` instead of publishing strictly to an ingress boundary.
   - Service ports (`postgres`, `memgraph`, `memgraph_lab`, `kafka`, `retriever`) bind `0.0.0.0` instead of `127.0.0.1` or internal-only sockets.
2. **Tangled Zone A (Internet Fetching) and Zone B (Core Processing) inside `ingestion/`**:
   - Pure public HTTP fetchers ([`ingestion/sec/client.py`](../../ingestion/sec/client.py), [`ingestion/sec/canon.py`](../../ingestion/sec/canon.py), [`ingestion/market/harvester.py`](../../ingestion/market/harvester.py), [`ingestion/news/client.py`](../../ingestion/news/client.py)) live alongside sensitive core processors: [`ingestion/sec/harvester.py`](../../ingestion/sec/harvester.py) imports 11 internal core modules (`contagion`, `embedding`, `knowledge_graph.*`, `ontology.*`, `retrieval.temporal`), while [`ingestion/sec/parser.py`](../../ingestion/sec/parser.py), [`ingestion/news/harvester.py`](../../ingestion/news/harvester.py), and [`ingestion/news/parser.py`](../../ingestion/news/parser.py) write directly to PostgreSQL, entity resolution, and the quarantine queue.
3. **Runtime ML Libraries Capable of Silent Outbound Egress**:
   - As verified during [`ADR-00052`](ADR-00052-phase4-empirical-ablation-dual-rerankers.md) testing, `sentence-transformers` / `huggingface_hub` will silently issue outbound HTTPS requests to `huggingface.co` unless `local_files_only=True` and `HF_HUB_OFFLINE=1` are enforced both in code and at the container boundary.
4. **No High-Throughput Strategy for ~12 GB/Day IEX TOPS HIST PCAP Feeds**:
   - Consuming IEX TOPS historical PCAP dumps (~12 GB/trading day raw, ~3 TB/year) in pure Python or retaining uncompressed PCAPs on disk is operationally intractable, yet structured IEX tick/quote/halt data is required both by YarnBall and by separate quantitative projects.

---

## 2. Decision Drivers, Threat Model & Crown-Jewel Classification

A security architecture requires classifying what must remain air-gapped vs. what is public or intentionally transparent:

1. **Tier 1 — Hard Secrets (Must Never Leave Zone B / Never Leak)**:
   - **Client queries, watchlists, alert thresholds, and private overlays**: In institutional finance, query patterns and custom supplier overlays constitute proprietary trading/risk intent.
   - **Infrastructure credentials & vendor keys**: Scoped strictly to the zone that requires them; zero literal defaults in tracked code ([`.agents/rules/env_policy.md`](../../.agents/rules/env_policy.md)).
   - **Private v2 model weights & RLAIF corpora**: While v1 (`yarnball-qwen:7b`) is already public and treated as an open reference baseline, the upcoming upgraded + RLAIF v2 weights, preference pairs, judge rubrics, and quarantine-mined hard negatives must remain strictly private from day one.
2. **Tier 2 — Commercial IP (Server-Side / Encrypted Repository)**:
   - The resolved cross-filing Knowledge Graph (`kg_nodes`, `kg_edges`, Parquet snapshots, XBRL DIO priors), extraction prompts, Tier-4 ontology guardrails, disruption gating rules, and calibrated contagion decay parameters ([`ADR-00038`](ADR-00038-event-study-backtest-and-signal-decay---.md)).
   - Source code, filenames, directory structure, and commit history of the core engine (observable as an existing remote repository, yet cryptographically useless without the decryption key).
3. **Tier 3 — Intentional Transparency (Enterprise Buyer Requirements)**:
   - **Evidence provenance to authorized clients**: Exact SEC accession numbers, filing dates, form types, verbatim chunk spans ([`ADR-00035`](ADR-00035-text-unit-chunk-layer-and-evidence-links.md)), and point-in-time `as_of` guarantees ([`ADR-00033`](ADR-00033-bitemporal-pit-contract-for-read-paths--.md)).
   - **Zero-egress privacy posture**: Zero third-party LLM API calls, zero outbound inference egress, and zero-CDN UI ([`ADR-00018`](ADR-00018-workbench-ui-shell-and-8k-audit-view----.md)).
4. **Broad-Universe Collection Invariant (Zero Query Leakage Across Zones)**:
   - Zone A subscribes to the **broad public universe** (S&P 500 + Tier-1 foreign counterparties + market/sector benchmark ETFs) so Zone A never learns which specific issuers or counterparties any Zone B client is monitoring.
5. **Data-Source Governance**:
   - Finnhub remains strictly reserved for live production streaming; historical grounding uses SEC EDGAR, IEX TOPS HIST, FNSPID/8-K archives, and `yfinance` / SIP reference bars ([`.agents/rules/data_sources.md`](../../.agents/rules/data_sources.md)).

---

## 3. Considered Alternatives & Rejection Rationale

- **Alternative A: Keep everything in one monolithic repository and one flat Docker network.** Rejected. Prevents sharing the public IEX/SEC/news ingestion engine cleanly across other projects, leaves internet-facing collectors co-located with core DB credentials and proprietary contagion/RLAIF code, and creates wide blast radius on any collector dependency compromise.
- **Alternative B: Use `git-crypt` per-file encryption on the existing repository.** Rejected. `git-crypt` leaves filenames, directory trees, file sizes, timestamps, and commit messages in plaintext on GitHub, and relies on error-prone `.gitattributes` matching where a single omitted path leaks permanently.
- **Alternative C: Retain raw ~12 GB/day IEX TOPS HIST PCAPs on disk or hard-wire bar aggregation to a single binary parser implementation.** Rejected. Multi-year raw PCAP retention consumes multi-terabyte storage for redundant wire-protocol overhead; instead, `collectors` enforces verify-then-delete raw cleanup and hides packet decoding behind a pluggable `IexTopsDecoder` protocol (shipping a zero-build stdlib streaming decoder with drop-in support for compiled native backends when throughput requires it).
- **Alternative D: Use IEX Cloud REST API (`cloud.iexapis.com`).** Rejected. IEX Cloud permanently shut down on August 31, 2024; IEX TOPS data is consumed directly from the IEX HIST PCAP archive (with optional provider-agnostic adapters for live feeds such as Alpaca `feed=iex` or Databento later).

---

## 4. Decision Outcome

### 4.1 Two-Zone + One-Way Data Diode Topology

Separate YarnBall cleanly into an internet-facing public collection zone (**Zone A: `collectors`**) and a strictly air-gapped reasoning/storage zone (**Zone B: `yarnball-core`**) joined only by a narrow, schema-validated one-way ingress boundary:

```mermaid
%%{init: {"flowchart": {"htmlLabels": false, "wrappingWidth": 520, "padding": 22, "rankSpacing": 44, "nodeSpacing": 28, "subGraphTitleMargin": {"top": 12, "bottom": 28}}}}%%
flowchart TD
    subgraph ZoneA["Zone A: collectors (net_egress)"]
        direction TB
        A_Fetch["SEC, News + Model Fetchers"]
        A_IEX["IEX TOPS & Ref OHLCV Collectors"]
        A_Buf["Ingress Buffer: Kafka + Staged Volumes"]
        A_Fetch --> A_Buf
        A_IEX --> A_Buf
    end

    subgraph ZoneB["Zone B: yarnball-core (internal)"]
        direction TB
        B_Text["Text Write: Chunk, Extract, Embed"]
        B_Gate["Tier-4 Ontology Gate"]
        B_Quar["Quarantine + v2 RLAIF Loop"]
        B_Num["Numeric Write: IEX Bars + XBRL"]
        B_Stores["Core Storage: Postgres, Memgraph, Parquet"]
        B_Over["Tenant Private Overlays"]
        B_Ret["Hybrid Retrieval + Local Reranker"]
        B_Synth["Contagion Engine + Ollama Synthesis"]
        B_API["Client API + Zero-CDN Workbench"]

        B_Text --> B_Gate
        B_Gate -->|"Pass"| B_Stores
        B_Gate -->|"Reject"| B_Quar
        B_Num --> B_Stores
        B_Stores --> B_Ret
        B_Over --> B_Ret
        B_Ret --> B_Synth
        B_Synth --> B_API
    end

    ZoneA -->|"One-Way Diode (Consume / Read-Only)"| ZoneB
```

### 4.2 Two-Repository & `git-remote-gcrypt` Strategy

1. **Standalone Public Repository — `collectors` (Zone A)**:
   - Named `collectors` (intentionally independent of YarnBall branding) to serve as reusable public regulatory, financial news, and market-microstructure collection infrastructure across YarnBall and other quantitative projects.
   - Contains **zero** LLM prompts, ontology guardrails, contagion algebra, PostgreSQL/Memgraph drivers, model weights, or tenant logic.
   - Hosted as a standard plaintext Git repository.
2. **Encrypted Core Repository — `yarnball-core` (Zone B)**:
   - Initialized as a fresh repository pushed exclusively through **`git-remote-gcrypt`** (`gcrypt::...`) from commit 1.
   - Publicly observable as an active repository on GitHub, while the entire Git object store (source code, filenames, directory structure, and commit messages) is stored remotely as opaque GPG-encrypted packfiles.
   - GPG private decryption keys must be backed up offline (hardware key + offline cold backup); remote history cannot be recovered if keys are lost.
3. **v1 Open Baseline Freeze (`graphrag_finance`)**:
   - The current `graphrag_finance` repository remains the visible v1 historical archive (`yarnball-qwen:7b` open baseline) frozen after completing in-repo Zone A/B decoupling and the [`ADR-00052`](ADR-00052-phase4-empirical-ablation-dual-rerankers.md) empirical sweep. Active v2 RLAIF and client-serving development proceeds strictly in `yarnball-core`.

### 4.3 Versioned Raw Staging Envelope Contracts (3 Public Streams)

Zone B (`yarnball-core`) consumes **only** versioned, SHA-256-verified contracts emitted by `collectors`:

1. **Stream 1 — Regulatory Disclosures (`sec`)**:
   - Extends [`ADR-00027`](ADR-00027-canonical-staged-8k-envelope-and-catalog.md) staged envelopes (`staging_drop/sec/` for batch 10-K/10-Q/20-F/40-F/DEF 14A/SD/exhibits and Kafka `sec_filings_raw` for live 8-K/6-K/Form 4) with mandatory fields: `schema_version`, `accession_number`, `cik`, `ticker`, `form_type`, `filing_date`, `accepted_at_utc`, `sha256`, `raw_sections`, and `exhibits`.
2. **Stream 2 — Financial News (`news`)**:
   - Kafka `financial_news_raw` (Finnhub live streaming in production; FNSPID/8-K batch archives for historical runs) emitting canonical JSON envelopes with `schema_version`, `source_provider`, `published_at_utc`, `ingested_at_utc`, `tickers`, `headline`, `body`, and `source_hash`.
3. **Stream 3 — Market Data & Microstructure (`market`, `collectors` `ADR-00006`)**:
   - **Pluggable Zero-Raw-Retention Streaming Pipeline**: `collectors.market.iex_tops` decouples libpcap/IEX-TP/TOPS 1.6 packet parsing behind an `IexTopsDecoder` protocol (shipping a zero-build stdlib streaming decoder `StdlibIexTopsDecoder` while keeping a drop-in seam for compiled native Rust/C++ parser backends), accepts an optional caller-supplied symbol allowlist (`--symbols` / `--symbols-file`) and configurable runtime `bar_intervals` (`1s`..`1d`, defaulting to `("1m",)`), verifies emitted Parquet row counts and SHA-256 checksums, and deletes raw `.pcap.gz` archives strictly after verification succeeds so temporary disk usage stays bounded.
   - **Single Canonical `market_bar.v1` Zstd Parquet Output (`staging_drop/market/` & Kafka `market_bars_raw`)**:
     - All market providers (`feed_venue="iex_tops"`, `feed_venue="yfinance"`, and future consolidated/live feeds) emit one uniform Zstd Parquet schema (`MARKET_BAR_PARQUET_COLUMNS`, physically sorted by `(symbol, ts_utc)`) organized as `bars_{interval}/{batch_id}_{feed_venue}.parquet` and committed last via `StagingManifest(stream="market")`, avoiding staging format sprawl or redundant raw tick lakes by default.
     - Canonical fields: `(schema_version, symbol, bar_interval, ts_utc, ts_close_utc, open, high, low, close, volume, vwap, trade_count, twap_bid, twap_ask, mean_spread_bps, halt_count, feed_venue, adjustment_basis, ingested_at_utc)`. Zero-trade quote/halt-only intervals preserve `open`/`high`/`low`/`close` as `None` (no synthetic trade prices), while trade bars enforce strictly positive OHLC bounds.
     - Bars are stored **unadjusted** (`adjustment_basis="unadjusted"`) and paired with [`ADR-00039`](ADR-00039-sp500-pit-stock-split-corporate-actions-.md) split factors inside Zone B to prevent look-ahead bias in [`ADR-00038`](ADR-00038-event-study-backtest-and-signal-decay---.md) CAR calculations.
     - Exchange-timestamped halts (`Trading Status` `0x48`) provide an objective market-microstructure cross-check against Form 8-K disruption timestamps.
   - **Shared Declarative Venue Calendars (`collectors.contracts.venues`)**: Effective-date-versioned market operating schedules (including IEX `08:00–17:00 ET` alongside the December 2026 `23/5` expansion on major US venues) ship in one git-tracked `venues.yaml` catalog + `PyYAML` Pydantic loader shared across Zone A and Zone B without configuration duplication.
   - **Database-Free Atomic JSON Backfill Ledger**: A crash-safe atomic JSON ledger (`iex_ingest_ledger.json`, `market_ledger.v1`, written via `atomic_write_bytes` — zero SQLite) tracks `(feed_venue, trading_date, bar_interval, status, artifact_relative_path, artifact_sha256, row_count, updated_at_utc)` for idempotent resumable multi-year backfills.
   - **Zone B Storage Placement**: Market bars are consumed offline from `staging_drop/market/` Zstd Parquet (and may optionally be persisted into PostgreSQL/TimescaleDB hypertables in Zone B) — **never** as raw time-series nodes in ephemeral Memgraph ([`ADR-00036`](ADR-00036-fail-fast-infra-and-deployable-topology-.md)). Only derived event-study anomalies attach to `:Event` nodes.

### 4.4 Environment Scoping, Docker Air-Gap & ML Offline Enforcement

1. **Zone-Scoped Environment Files (No Shared Monolithic `.env`)**:
   - **`.env.ingest` (Zone A only)**: `FINNHUB_API_KEY`, `FINNHUB_TICKERS`, `SEC_EDGAR_USER_AGENT`, `EDGAR_LOCAL_DATA_DIR`, `KAFKA_BOOTSTRAP_SERVERS`, `KAFKA_TOPIC`, `IEX_HIST_*`, and optional `HF_TOKEN` for offline model staging. Zero database passwords or internal model tags.
   - **`.env.core` (Zone B only)**: `POSTGRES_*`, `MEMGRAPH_*`, `MEMGRAPH_EVENT_TTL_DAYS`, `OLLAMA_API_BASE`, `YARNBALL_MODEL_TAG`, `EMBEDDER_MODEL`, `EMBEDDING_DIM`, `RERANKER_MODEL`, `SNAPSHOT_DIR`, `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, `HF_HUB_DISABLE_TELEMETRY=1`. Zero external data-vendor API keys.
2. **Docker Network & Port Hardening ([`docker-compose.yml`](../../docker-compose.yml))**:
   - Define explicit networks: `net_egress` (external/Zone A ingress bridge) and `net_core` (`internal: true`, zero default gateway / zero outbound internet for Zone B services).
   - Bridge only the narrow diode (`kafka` dual-homed on `net_egress` + `net_core` with segregated ingress/consumer listeners; `staging_drop` and `models_cache` mounted `ro` in Zone B).
   - Remove the legacy `finnhub_scheduler` service from YarnBall's `docker-compose.yml` altogether (Zone A live polling belongs strictly to standalone `collectors` / future external Zone A schedulers, keeping YarnBall's compose topology 100% Zone B with zero `POSTGRES_*` exposure to Zone A).
   - Bind host-exposed local dev/API ports strictly to `127.0.0.1:...` rather than wildcard `0.0.0.0`.
   - Provide an opt-in low-friction **`profiles: ["airgap-ollama"]`** `ollama` service inside `net_core` (`internal: true`, GPU passthrough + local `ollama_models` volume, reachable at `http://ollama:11434`): default `docker compose up` does not contend with host Ollama for VRAM during local development, while `docker compose --profile airgap-ollama up` runs true zero-egress containerized inference.
3. **Zero Outbound Hub Calls in Zone B Runtime**:
   - Enforce `local_files_only=True` in [`embedding/reranker.py`](../../embedding/reranker.py) and [`embedding/embedder.py`](../../embedding/embedder.py) whenever `HF_HUB_OFFLINE=1` is set.
   - **Synergy with [`ADR-00052`](ADR-00052-phase4-empirical-ablation-dual-rerankers.md)**: If `E1`/`E2` (`qwen3-embedding:0.6b`/`4b`) matches `E3a` empirically, Zone B stays 100% Ollama-native; if `E3a` (`BAAI/bge-reranker-v2-m3`) wins Gate 1, Zone A pre-exports an **INT8 ONNX** artifact into `models_cache/` so Zone B runs pure `onnxruntime` with zero `huggingface_hub` network code and lower CPU latency.

### 4.5 Multi-Tenant Isolation & Private v2 RLAIF Boundaries *(Deferred to Successor ADR in `yarnball-core`)*

*(Scope note: The v2 commercialization, multi-tenant overlay, client/admin API or MCP surface segregation, and private RLAIF items below are preserved here as target boundary context and formally deferred to a dedicated successor ADR once `yarnball-core` is branched from the frozen v1 `graphrag_finance` baseline.)*

1. **Shared Public KG vs. `TENANT_PRIVATE_OVERLAY`**:
   - Separate the immutable shared public SEC Knowledge Graph from per-tenant private overlays (client watchlists, private supplier contracts, custom inventory buffers, query audit logs), encrypted per tenant inside Zone B and never merged back into shared state.
2. **API Surface Segregation**:
   - Separate internal ops/dev endpoints (such as `/api/catalog` exposing local paths and embedder model identifiers in [`explorer/workbench_api.py`](../../explorer/workbench_api.py)) from client-facing API endpoints.
   - Client-facing routes return bounded subgraphs (`max_hops` / node caps to prevent bulk KG scraping) and full SEC provenance citations while stripping internal model names, hostnames, and filesystem paths.
3. **Zone B RLAIF Feedback Flywheel**:
   - Generate v2 preference pairs offline inside Zone B using verifiable deterministic signals (Tier-4 ontology gate, quarantine queue [`ADR-00029`](ADR-00029-structured-llm-extraction-and-quarantine.md), chunk-citation audits [`ADR-00035`](ADR-00035-text-unit-chunk-layer-and-evidence-links.md), and [`ADR-00038`](ADR-00038-event-study-backtest-and-signal-decay---.md) event-study outcomes).
   - If v2 training bursts to remote GPUs, only public-SEC-derived synthetic pairs leave Zone B (never client queries or private tenant overlays), and trained weights return through `models_cache/`.

---

## 5. Phased Migration & Verification Plan

Execution strictly follows single-phase human-gated progression ([`.agents/rules/workflow.md`](../../.agents/rules/workflow.md)) using a **Strangler Fig** cadence across the two repositories: each public stream is built, verified, and `ACCEPTED` in standalone `collectors` first, and then duplicated Zone A fetchers are rewired and deleted from `graphrag_finance` in bite-sized commits while `ADR-00053` remains `PROPOSED` until full two-zone separation is verified.

- **Phase 5a — Stream-by-Stream Zone A / Zone B Cutover (`graphrag_finance` onto `collectors` — Complete)**:
  - **Phase 5a-sec — SEC Zone-B Diode Cutover & Outbound EDGAR Removal** *(Complete; `collectors` `ADR-00003` & `ADR-00004` `ACCEPTED`)*:
    - **Stage `5a-sec-1`** ([`85acced`](../../ingestion/sec/canon.py)): Declared `collectors` in [`pyproject.toml`](../../pyproject.toml) and refactored [`ingestion/sec/canon.py`](../../ingestion/sec/canon.py) to delegate universal SEC taxonomy to `collectors.sec.canon` while retaining YarnBall's Zone B policy overlay locally.
    - **Stage `5a-sec-2`** ([`2b6e8f9`](../../ingestion/sec/diode_reader.py)): Added [`ingestion/sec/diode_reader.py`](../../ingestion/sec/diode_reader.py) (SHA-256 manifest + sidecar verification and Zone B `50_000`-char windowing) and converted [`ingestion/sec/xbrl.py`](../../ingestion/sec/xbrl.py) and [`ingestion/sec/parser.py`](../../ingestion/sec/parser.py) to offline staged loaders.
    - **Stage `5a-sec-3`** ([`2d3e604`](../../ingestion/sec/exhibit_filters.py)): Extracted YarnBall Exhibit 10 filters and `StagedSecDiodeClient` into [`ingestion/sec/exhibit_filters.py`](../../ingestion/sec/exhibit_filters.py), rewired [`ingestion/sec/harvester.py`](../../ingestion/sec/harvester.py), and deleted `ingestion/sec/client.py` (removing `edgartools` from Zone B).
    - **Stage `5a-sec-4`** ([`5108521`](../../tests/ingestion/sec/test_zone_b_sec_isolation.py)): Migrated `test_sec_phase2*.py` suites onto staged `SecFilingEnvelope` fixtures and added [`tests/ingestion/sec/test_zone_b_sec_isolation.py`](../../tests/ingestion/sec/test_zone_b_sec_isolation.py).
  - **Phase 5a-news — News & Finnhub Cutover** *(Complete; `collectors` `ADR-00005` `ACCEPTED`)*:
    - **Stage `5a-news-1`** ([`b2a831b`](../../ingestion/news/diode_reader.py)): Added [`ingestion/news/diode_reader.py`](../../ingestion/news/diode_reader.py) verifying `staging_drop/news/` manifests and Kafka `NewsEnvelope` (`news.v1`) payloads with YarnBall's editorial, paywall, clickbait, and PiT S&P 500 policies kept in Zone B.
    - **Stage `5a-news-2`** ([`fb18462`](../../streaming/consumer.py)): Rewired [`streaming/consumer.py`](../../streaming/consumer.py) and [`ingestion/news/harvester.py`](../../ingestion/news/harvester.py) onto offline `NewsEnvelope` ingestion, removing live `httpx` scraping and `yfinance.Ticker.news`.
    - **Stage `5a-news-3`** ([`be1e835`](../../tools/scheduler.py)): Deleted `ingestion/news/client.py`, decoupled [`tools/scheduler.py`](../../tools/scheduler.py) and [`ingestion/__init__.py`](../../ingestion/__init__.py), removed `feedparser`, and synced reference/report docs.
    - **Stage `5a-news-4`** ([`c1d0a34`](../../tests/ingestion/news/test_zone_b_news_isolation.py)): Added [`tests/ingestion/news/test_zone_b_news_isolation.py`](../../tests/ingestion/news/test_zone_b_news_isolation.py) enforcing zero outbound HTTP/Finnhub/`yfinance` imports and E2E diode parity.
  - **Phase 5a-market — Market Bar Diode Consumer & Outbound `yfinance` Removal** *(Complete; `collectors` `ADR-00006` `ACCEPTED`)*:
    - **Stage `5a-market-1`** ([`504683f`](../../ingestion/market/diode_reader.py)): Added [`ingestion/market/diode_reader.py`](../../ingestion/market/diode_reader.py) verifying `StagingManifest(stream="market")` and reading canonical `market_bar.v1` Zstd Parquet drops (`yfinance` + `iex_tops`, nullable quote/halt-only OHLC, `halt_count`/`feed_venue`/`adjustment_basis`).
    - **Stage `5a-market-2`** ([`830922a`](../../ingestion/market/harvester.py)): Replaced `YahooFinanceClient` inside [`ingestion/market/harvester.py`](../../ingestion/market/harvester.py) with offline `StagedMarketDiodeClient` and rewired callers ([`tools/dry_run_aapl_pipeline.py`](../../tools/dry_run_aapl_pipeline.py), [`tests/ingestion/market/test_market_context.py`](../../tests/ingestion/market/test_market_context.py)).
    - **Stage `5a-market-3`** ([`929e635`](../../ingestion/market/__init__.py)): Deleted `ingestion/market/client.py`, decoupled [`ingestion/__init__.py`](../../ingestion/__init__.py) and [`ingestion/market/__init__.py`](../../ingestion/market/__init__.py), removed `yfinance` from [`pyproject.toml`](../../pyproject.toml), registered decommissioned links in [`tests/docs/test_adr_integrity.py`](../../tests/docs/test_adr_integrity.py), and updated docs.
    - **Stage `5a-market-4`** ([`3e936d4`](../../tests/ingestion/market/test_zone_b_market_isolation.py)): Added [`tests/ingestion/market/test_zone_b_market_isolation.py`](../../tests/ingestion/market/test_zone_b_market_isolation.py) enforcing zero outbound `yfinance`/HTTP/`collectors.market` imports and end-to-end IEX PCAP + daily reference Parquet parity.
- **Phase 5b — Docker Air-Gap & Scoped Env Hardening** *(Complete)*:
  - **Stage `5b-1`** ([`617c45f`](../../embedding/reranker.py)): Enforced `local_files_only=True` in [`embedding/reranker.py`](../../embedding/reranker.py) and [`embedding/embedder.py`](../../embedding/embedder.py) under `HF_HUB_OFFLINE=1` / `TRANSFORMERS_OFFLINE=1` (preferring `.env.core` over `.env`), hardened [`.gitignore`](../../.gitignore) for `.env.*`, `staging_drop/`, and `models_cache/`, and added [`tests/embedding/test_ml_offline_enforcement_adr00053.py`](../../tests/embedding/test_ml_offline_enforcement_adr00053.py).
  - **Stage `5b-2`** ([`c6ddb39`](../../docker-compose.yml)): Hardened [`docker-compose.yml`](../../docker-compose.yml) to `net_egress` / `net_core (internal: true)` (only `kafka` dual-homed), removed legacy `finnhub_scheduler`, scoped Zone B services strictly to `.env.core` with `127.0.0.1` port bindings, `:ro` diode mounts, `HF_HUB_OFFLINE=1`, added opt-in `profiles: ["airgap-ollama"]` `ollama` service inside `net_core`, and synced `Table 0.6` in [`docs/technical-report/00-system-atlas.md`](../technical-report/00-system-atlas.md).
  - **Stage `5b-3`** ([`1fb90ee`](../../tests/test_zone_b_airgap_topology.py)): Added [`tests/test_zone_b_airgap_topology.py`](../../tests/test_zone_b_airgap_topology.py) enforcing all compose air-gap invariants and `docker compose config -q` validation.
- **Phase 5c — Standalone `collectors` Repository Streams (`ADR-00001`–`ADR-00006` — Complete & `ACCEPTED`)**:
  - All six founding ADRs in standalone `collectors` are implemented, verified, and `ACCEPTED`: governance (`ADR-00001`), packaging/config/CI (`ADR-00002`), versioned diode contracts (`ADR-00003`), SEC EDGAR (`ADR-00004`), Financial News (`ADR-00005`), and Market Data (`ADR-00006`: declarative `venues.yaml`, pluggable IEX TOPS 1.6 decoder, `yfinance` reference OHLCV, atomic JSON backfill ledger, and single canonical `market_bar.v1` Zstd Parquet/Kafka emitter).
- **Phase 5d — `yarnball-core` Encrypted Cutover & v2 Multi-Tenant / Client Hardening *(Deferred to Dedicated Successor ADR)***:
  - Formally scoped out of `ADR-00053` into a dedicated successor ADR to keep `ADR-00053` bounded cleanly to the v1 two-zone air-gap milestone in `graphrag_finance` + `collectors`.
  - Future successor ADR scope (in `yarnball-core` after v1 freeze): `git-remote-gcrypt` encrypted repository initialization, Client vs. Admin API / MCP surface segregation, per-client `TENANT_PRIVATE_OVERLAY` ABox isolation, and the private v2 RLAIF data pipeline.

---

## 6. Consequences & Risks

- **Operational overhead of `git-remote-gcrypt`**: Disables GitHub web code browsing, PR diff UI, and GitHub Actions on `yarnball-core`, and makes offline GPG key management mission-critical. Mitigated by keeping `collectors` as a plain public repo and maintaining redundant offline GPG key backups.
- **IEX volume representativeness (~3–5% of US equity volume)**: IEX TOPS prices track large-cap NBBO well, but raw IEX share volume understates consolidated market volume and thinner issuers may exhibit sparse minute bars. Mitigated by recording `feed_venue="iex_tops"` on every bar and keeping the `MarketBarEnvelope` provider-agnostic so consolidated SIP or `yfinance` historical bars remain drop-in compatible.
- **Schema drift across two repositories**: Splitting `collectors` and `yarnball-core` introduces a cross-repo contract boundary. Mitigated by explicit `schema_version` fields on every diode envelope and contract-compatibility tests in both repos.
- **Prompt injection via untrusted Zone A text**: External 8-Ks and news headlines still cross into Zone B's LLM. Mitigated by zero outbound egress and zero external tool execution inside Zone B (preventing exfiltration) combined with Tier-4 ontology guardrails and quarantine gating (preventing graph poisoning).
