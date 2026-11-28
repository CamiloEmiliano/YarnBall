# ADR-00051: Phase 2d Governance Interlocks, Raw Materials & Distress/Delisting Filings (DEF 14A, Form SD, Ex. 95/96, NT 10-K/Q & Form 25)

- **ADR ID**: ADR-00051
- **Filename**: `ADR-00051-governance-raw-materials-distress-delist.md`
- **Date**: 2026-11-28 22:57 UTC
- **Status**: ACCEPTED
- **Target Subsystem**: `ingestion` / `ontology` / `retrieval` / `tests` / `docs`
- **Linked Commits**: [`5c3f63c`](../../ingestion/sec/governance_distress.py), [`5c3f63c`](../../ingestion/sec/client.py), [`5c3f63c`](../../ingestion/sec/harvester.py), [`5c3f63c`](../../ingestion/sec/canon.py), [`5c3f63c`](../../ontology/validation.py), [`5c3f63c`](../../tests/ingestion/sec/test_sec_phase2d_governance_distress.py)

---

## 1. Context & Problem Statement

Following [`ADR-00045`](ADR-00045-canonical-sec-edgar-filing-registry-----.md)–[`ADR-00050`](ADR-00050-corporate-actions-spinoffs-ipos-exhibit2.md), YarnBall's SEC EDGAR ingestion pipeline covers domestic periodic/event filings (`10-K`/`10-Q`/`8-K`, `Ex. 10`/`Ex. 21`/`Ex. 99.1`), US-GAAP/IFRS XBRL priors, foreign upstream counterparties (`20-F`/`40-F`/`6-K`/`Ex. 8`), and corporate actions (`10`/`S-1`/`F-1`/`S-4`/`F-4`/`DEFM14A`/`SC TO-T`/`SC 14D-9`/`Ex. 2`).

Five planned SEC forms and two statutory exhibits remain at `PLANNED` in [`ingestion/sec/canon.py`](../../ingestion/sec/canon.py), representing the final three structural blind spots prior to Phase 4's empirical form-ablation study ([`ADR-00047`](ADR-00047-kg-form-ablation-embedder-reranker-study.md)):

1. **Board/Executive Governance Interlocks & Related-Party Contracts (`DEF 14A`)**:
   - Annual definitive proxy statements disclose shared board directorships and Reg S-K Item 404 related-party transactions omitted from `10-K` Item 1.
   - **Topology Pollution Hazard**: Board interlocks are *governance* links, not physical supply-chain flows. Injecting `DEF 14A` edges into `DOMAIN1_OPERATIONAL` would cause [`SparseNetworkCascadeEngine`](../../contagion/cascade.py) to propagate phantom physical shortages between firms that merely share a director.
2. **Tier-2/3 Raw Materials, Smelters & Mine Safety (`Form SD`, `Exhibit 95`, `Exhibit 96`)**:
   - **`Form SD`** (Dodd-Frank §1502) discloses 3TG conflict-mineral (tin, tantalum, tungsten, gold) sourcing countries and Tier-2/3 smelter/refiner exposure across Electronics, Aerospace, Industrials, and Materials.
   - **`Exhibit 95`** (Dodd-Frank §1503, attached to `10-K`/`10-Q`) reports structured mine-level safety violations, citations, and imminent-danger closure orders—directly pairing with Form `8-K Item 1.04` shutdown disclosures.
   - **`Exhibit 96`** (Reg S-K Subpart 1300, attached to `10-K`/`20-F`) provides mine-site, ore-reserve, processing-plant, and transport/power infrastructure summaries for Materials and Energy issuers.
   - **Volume & Micro-Node Hazard**: Unbounded `Form SD` Conflict Minerals Reports can list 300+ small smelters per filing, and raw `Exhibit 96` technical reports routinely span 200–400 pages of geological drill-hole logs.
3. **Accounting/Audit Distress & Statutory Exchange Delistings (`NT 10-K`, `NT 10-Q`, `Form 25`)**:
   - **`NT 10-K` / `NT 10-Q`** (Rule 12b-25 late-filing notices) provide the earliest statutory Part III explanation of accounting restatements, auditor disputes, cyber/ERP outages, or liquidity distress—often days or weeks before the delayed periodic report.
   - **`Form 25`** (Exchange Act Rule 12d2-2) is the official, machine-readable XML notice filed by NYSE/NASDAQ/Cboe upon formal delisting (bankruptcy, acquisition, or continued-listing failure), grounding historical S&P 500 removals with an authoritative statutory timestamp and delisting reason.

---

## 2. Decision Drivers & Constraints

1. **Strict `DEF 14A` Graph-Layer Firewall (`SECGraphLayer.GOVERNANCE_INTERLOCK`)**: Every chunk and extracted edge originating from `DEF 14A` must be stamped strictly with `sec_graph_layer = SECGraphLayer.GOVERNANCE_INTERLOCK.value`—never `DOMAIN1_OPERATIONAL`—so Domain-1 physical contagion cascades and layered ablation runs ([`knowledge_graph/ablation.py`](../../knowledge_graph/ablation.py)) exclude governance edges by default.
2. **Bounded Noise & Micro-Node Protection on `Form SD` and `Exhibit 96`**:
   - `Form SD` extraction must produce a bounded mineral/country-of-origin/smelter summary rollup (capped cleanly under `DEFAULT_MAX_FILING_CHARS = 50_000`, never spawning 300+ unlinked micro-nodes per filing).
   - `Exhibit 96` must pass a deterministic pre-fetch gate and operational clause windowing (`<= 50_000` chars), keeping mine sites, reserves, processing plants, and power/water/rail infrastructure while stripping geological drill-hole appendices.
3. **Zero-LLM Deterministic Parsing Where Structured (`Exhibit 95`, `Form 25`, `NT 10-K/Q`)**:
   - `Exhibit 95` mine-safety tables, `Form 25` delisting XML/text, and `NT 10-K`/`NT 10-Q` Part III root-cause classification must parse deterministically in $O(N)$ time without LLM calls.
4. **Strict Opt-In Harvesting & `ADR-00033` Invariant #8 Preservation**:
   - All 5 forms retain `default_batch_harvest = False` (`get_default_harvest_forms()` remains strictly the 6 core domestic forms) and `allow_contract_termination = False` (only domestic `8-K`/`8-K/A` may close edge `valid_to`).
   - Every Phase 2d filing is anchored to NYSE trading sessions via [`actionable_session`](../../retrieval/temporal.py), with `NT` distress categories and `Form 25` effective delisting dates stored strictly as PiT-anchored structured metadata.
5. **Zero New Cross-Package Import Cycles (`ADR-00045` Invariants #1 and #5)**: [`ingestion/sec/canon.py`](../../ingestion/sec/canon.py) remains stdlib-only, `ontology/` remains free of `ingestion` imports (confidence parity verified by unit tests), and `contagion/` stays a zero-dependency leaf.

---

## 3. Considered Alternatives & Rejection Rationale

- **Alternative A: Write `DEF 14A` board interlocks into `DOMAIN1_OPERATIONAL` alongside `10-K` supply edges.** Rejected. Violates domain separation and causes false physical contagion cascades across unrelated S&P 500 sectors sharing independent directors.
- **Alternative B: Instantiate every smelter row in a `Form SD` CMR table as an individual graph node and ingest full `Exhibit 96` geological reports verbatim.** Rejected. Inflates graph degree with hundreds of unresolvable Tier-3 entities per issuer and blows past the `50_000`-char filing budget with drill-hole tables.
- **Alternative C: Allow `Form 25` delisting notices or `NT 10-K` late-filing alerts to close active supply edges (`valid_to`).** Rejected. Violates [`ADR-00033`](ADR-00033-bitemporal-pit-contract-for-read-paths--.md) Invariant #8; a voluntary merger delisting or late filing does not terminate underlying physical supply contracts, which remain governed strictly by Form `8-K` (`Item 1.02` / `Item 2.01`).

---

## 4. Decision Outcome

### 4.1 Canon & Ontology Confidence Activation ([`ingestion/sec/canon.py`](../../ingestion/sec/canon.py) & [`ontology/validation.py`](../../ontology/validation.py))

1. **Promote Final 5 `PLANNED` Forms & 2 Exhibits to `ACTIVE`**:
   - `FORM_DEF14A` (`graph_layer = GOVERNANCE_INTERLOCK`, `default_batch_harvest = False`, `allow_contract_termination = False`) $\rightarrow$ `provenance_key = "SEC_DEF14A"`, `base_confidence = 0.95`
   - `FORM_SD` (`graph_layer = DOMAIN1_OPERATIONAL`, `default_batch_harvest = False`, `allow_contract_termination = False`) $\rightarrow$ `provenance_key = "SEC_FORM_SD"`, `base_confidence = 0.95`
   - `FORM_NT_10K`, `FORM_NT_10Q` (`graph_layer = DOMAIN1_OPERATIONAL`, `default_batch_harvest = False`, `allow_contract_termination = False`) $\rightarrow$ `provenance_key = "SEC_NT_FILING"`, `base_confidence = 0.95`
   - `FORM_25` (`graph_layer = DOMAIN1_OPERATIONAL`, `default_batch_harvest = False`, `allow_contract_termination = False`) $\rightarrow$ `provenance_key = "SEC_FORM_25"`, `base_confidence = 1.00`
   - `SEC_EXHIBIT_CANON["Exhibit 95"]` $\rightarrow$ `provenance_key = "SEC_EXHIBIT_95"`, `base_confidence = 0.98`
   - `SEC_EXHIBIT_CANON["Exhibit 96"]` $\rightarrow$ `provenance_key = "SEC_EXHIBIT_96"`, `base_confidence = 0.95`
   - Add exact matching entries (`SEC_DEF14A`, `SEC_FORM_SD`, `SEC_NT_FILING`, `SEC_FORM_25`, `SEC_EXHIBIT_95`, `SEC_EXHIBIT_96`) to `PROVENANCE_CONFIDENCE_MAP` in [`ontology/validation.py`](../../ontology/validation.py) with zero `ontology -> ingestion` imports.
   - Add `get_governance_distress_harvest_forms() -> Tuple[str, ...]` in [`ingestion/sec/canon.py`](../../ingestion/sec/canon.py) returning `("DEF 14A", "SD", "NT 10-K", "NT 10-Q", "25")`, while `get_default_harvest_forms()` remains strictly the 6 core domestic forms.
   - Extend `_FORM_ALIASES` with common EDGAR variants (`DEF 14A/A`, `DEFA14A`? — keep `DEFA14A` distinct or map `DEF 14A/A` $\rightarrow$ `"DEF 14A"`, `SD/A` $\rightarrow$ `"SD"`, `NT 10-K/A` $\rightarrow$ `"NT 10-K"`, `NT 10-Q/A` $\rightarrow$ `"NT 10-Q"`, `25-NSE`, `25/A` $\rightarrow$ `"25"`).
2. **Extend `SEC_SECTION_CANON` (`34` $\rightarrow$ `39` canonical sections)**:
   - `Governance - Board Interlocks & Item 404 Related-Party (DEF 14A)` (`applicable_forms=(FORM_DEF14A,)`, `high_signal_gleaning=True`)
   - `Conflict Minerals & 3TG Smelter Disclosure (Form SD)` (`applicable_forms=(FORM_SD,)`, `high_signal_gleaning=True`)
   - `Late Filing Narrative Explanation (NT 10-K/NT 10-Q)` (`applicable_forms=(FORM_NT_10K, FORM_NT_10Q)`, `high_signal_gleaning=True`)
   - `Exhibit 95 - Mine Safety Disclosures` (`applicable_forms=(FORM_10K, FORM_10Q)`, `high_signal_gleaning=False`, `sector_gleaning_only=("Materials", "Energy")`)
   - `Exhibit 96 - Mining Technical Report Summary` (`applicable_forms=(FORM_10K, FORM_20F)`, `high_signal_gleaning=False`, `sector_gleaning_only=("Materials", "Energy")`)

### 4.2 Dedicated Governance, Raw Materials & Distress Module ([`ingestion/sec/governance_distress.py`](../../ingestion/sec/governance_distress.py))

Create [`ingestion/sec/governance_distress.py`](../../ingestion/sec/governance_distress.py) containing five deterministic, bounded extractors:

1. **`DEF 14A` Targeted Governance Slicer (`extract_def14a_governance_sections`)**:
   - Slices proxy statements strictly to **Board / Director Biographies & Other Directorships** (`board_interlocks`) and **Reg S-K Item 404 Related-Party Transactions** (`related_party_transactions`), discarding executive compensation tables (`CD&A`, Summary Compensation Table, CEO Pay Ratio, Say-on-Pay), stock-ownership footnotes, and voting instructions.
   - Bounded strictly at `<= DEFAULT_MAX_FILING_CHARS` (`50_000` chars).
2. **`Form SD` 3TG Conflict-Minerals Summary (`FormSDSummary`, `extract_form_sd_summary`)**:
   - Detects declared 3TG minerals (`tin`, `tantalum`, `tungsten`, `gold`), extracts unique mentioned sourcing countries (e.g., DRC, Rwanda, China, Indonesia, Peru, Australia, Malaysia, Bolivia), counts unique smelter/refiner rows when a CMR table is present without emitting unbounded micro-nodes, and returns a concise bounded operational summary (`<= max_chars`).
3. **`Exhibit 95` Mine Safety Parser (`MineSafetyRecord`, `classify_exhibit_95_attachment`, `parse_exhibit_95_mine_safety`)**:
   - Pre-fetch gate matching `^EX[- \t]?95(?:\.\d+)?(?![0-9A-Za-z])` (or `"mine safety"` in description).
   - Deterministic parser extracting per-mine/facility counts of Section 104 S&S violations, Section 104(b) orders, Section 104(d) citations, Section 107(a) imminent-danger orders, fatalities, and total proposed MSHA assessments, plus a boolean `has_imminent_danger_or_closure` flag.
4. **`Exhibit 96` Mining Technical Summary Gate & Windowing (`classify_exhibit_96_attachment`, `extract_exhibit_96_operational_clauses`)**:
   - Pre-fetch gate matching `^EX[- \t]?96(?:\.\d+)?(?![0-9A-Za-z])` (skipping binaries/images).
   - Operational clause windowing preserving property/site preamble (~`4_000` chars) plus operational paragraphs covering mineral reserves/resources, mine life, annual production capacity, processing/smelting facilities, power/water/rail/port infrastructure, and permitting/environmental constraints—stripping geological drill-hole collar/assay tables and capping strictly at `<= 50_000` chars.
5. **`NT 10-K`/`NT 10-Q` Distress Classifier & `Form 25` Delisting Parser**:
   - `LateFilingDistressCategory(str, Enum)`: `ACCOUNTING_AUDIT`, `CYBER_IT_OUTAGE`, `LIQUIDITY_DISTRESS`, `RESTRUCTURING_MA`, `ADMINISTRATIVE_DELAY`.
   - `LateFilingAssessment` + `parse_nt_late_filing(raw_text, form_type, *, filing_date=None, acceptance_datetime=None)`: extracts Part III narrative, assigns deterministic root-cause category + `is_material_distress: bool` (`False` for benign `ADMINISTRATIVE_DELAY`), and anchors `valid_from` via `actionable_session`.
   - `Form25DelistingRecord` + `parse_form_25_delisting(raw_text, *, filing_date=None, acceptance_datetime=None)`: parses SEC Form 25 XML (`<exchangeName>`, `<issuerName>`, `<securityClass>`, `<ruleProvision>`, `<effectiveDate>`) with regex text fallback, classifying `is_involuntary_distress: bool` (distinguishing Rule `12d2-2(b)` exchange involuntary delistings from Rule `12d2-2(a)` voluntary merger/redemption removals), anchored via `actionable_session`.

### 4.3 Client, Opt-In Harvester & Layer-Aware Worker Integration ([`ingestion/sec/client.py`](../../ingestion/sec/client.py) & [`ingestion/sec/harvester.py`](../../ingestion/sec/harvester.py))

1. **`EdgarClient` Phase 2d Extractors ([`ingestion/sec/client.py`](../../ingestion/sec/client.py))**:
   - `extract_exhibit_95_mine_safety(filing) -> List[Dict[str, Any]]` and `extract_exhibit_96_mining_summaries(filing, *, max_reports=3, max_chars=DEFAULT_MAX_FILING_CHARS) -> List[Dict[str, Any]]`, plus optional `include_exhibit_95: bool = False` / `include_exhibit_96: bool = False` on `extract_10k_sections` (default `False`).
   - `fetch_governance_distress_filings(ticker_or_cik, *, forms=None, year=None, limit=5) -> List[Any]` fetching requested forms from `get_governance_distress_harvest_forms()` (also querying `"25-NSE"` when `"25"` is requested).
   - `extract_governance_distress_bundle(filing, *, max_chars=DEFAULT_MAX_FILING_CHARS) -> Dict[str, Any]` using `self._coerce_section_text(...)` defensively, dispatching to the appropriate extractor (`DEF 14A`, `SD`, `NT 10-K`/`NT 10-Q`, `25`) and recording canonical `sec_graph_layer` from `get_form_spec(canonical_form).graph_layer.value`.
2. **Opt-In Harvesting & Layer-Aware Persistence ([`ingestion/sec/harvester.py`](../../ingestion/sec/harvester.py))**:
   - Add `HistoricalSECHarvester.harvest_governance_distress_year(ticker_or_cik, year, *, forms=None)` staging under `{output_dir}/GOVERNANCE_DISTRESS/{TICKER}/{YEAR}/{FORM_PREFIX}_{ACCESSION}/` (`metadata.json`, section `.txt` files, `structured_record.json`, and `summary.json`).
   - Keep `harvest_company_year(...)` default behavior untouched (`include_governance_distress: bool = False`).
   - Add `EdgarWorker.process_governance_distress(ticker_or_cik, *, form_type, year=None, gics_sector=None)`:
     - Validates `canonical_form in get_governance_distress_harvest_forms()`.
     - Derives `target_layer = spec.graph_layer.value` dynamically (`GOVERNANCE_INTERLOCK` for `DEF 14A`, `DOMAIN1_OPERATIONAL` for `SD`/`NT 10-K`/`NT 10-Q`/`25`).
     - Stamps every `DocumentChunkRecord` (`sec_graph_layer=target_layer`) and every extracted edge (`eprops["sec_graph_layer"] = target_layer`) so `DEF 14A` is walled off from Domain-1 cascades by construction.
     - Persists `Form 25` / `NT` / `Form SD` structured metadata without ever calling `terminate_sec_relationship` or writing `valid_to`.

---

## 5. Invariants & Guardrails

1. **Strict `DEF 14A` Layer Isolation**: Every chunk and graph edge produced from `DEF 14A` must carry `sec_graph_layer == "GOVERNANCE_INTERLOCK"` and must never appear in `DOMAIN1_OPERATIONAL` layered slices.
2. **Default Harvest Isolation**: `get_default_harvest_forms()` remains strictly `("10-K", "10-K/A", "10-Q", "10-Q/A", "8-K", "8-K/A")`, and `harvest_company_year(...)` never fetches Phase 2d forms unless `include_governance_distress=True`.
3. **Strict Termination Eligibility (`ADR-00033` Invariant #8)**: `is_termination_eligible_form(ft)` remains strictly `False` for `DEF 14A`, `SD`, `NT 10-K`, `NT 10-Q`, and `25`; `Form 25` effective delisting dates never write to edge `valid_to`.
4. **Noise & Budget Bounds**: `extract_def14a_governance_sections`, `extract_form_sd_summary`, and `extract_exhibit_96_operational_clauses` must bound text strictly to `<= DEFAULT_MAX_FILING_CHARS` (`50_000` chars) and reject executive pay / drill-hole boilerplate.
5. **Defensive `edgartools` Text Coercion**: All new `EdgarClient` methods coerce filing/attachment text via `EdgarClient._coerce_section_text(...)`.
6. **Zero New Cross-Package Import Cycles & Confidence Parity (`ADR-00045` Invariants #1 and #5)**: All 6 new provenance keys (`SEC_DEF14A`, `SEC_FORM_SD`, `SEC_NT_FILING`, `SEC_FORM_25`, `SEC_EXHIBIT_95`, `SEC_EXHIBIT_96`) match `ontology/validation.py:PROVENANCE_CONFIDENCE_MAP` exactly with zero `ontology -> ingestion` imports; `ingestion/sec/canon.py` remains stdlib-only and `contagion/` stays a zero-dependency leaf.

---

## 6. Verification Plan

1. **New Phase 2d Unit & Integration Suite** ([`tests/ingestion/sec/test_sec_phase2d_governance_distress.py`](../../tests/ingestion/sec/test_sec_phase2d_governance_distress.py)):
   - **Canon, Layering & Parity**: Verify all 5 forms (`DEF 14A`, `SD`, `NT 10-K`, `NT 10-Q`, `25`) and 2 exhibits (`Exhibit 95`, `Exhibit 96`) are `ACTIVE`, `get_forms_by_status(SECFormStatus.PLANNED)` is now empty (all planned ingestion forms complete), `get_default_harvest_forms()` is unchanged, `is_termination_eligible_form(...)` is `False` for all 5 forms, and all 6 new provenance keys match `PROVENANCE_CONFIDENCE_MAP`.
   - **`DEF 14A` Layer Firewall**: Verify executive compensation / say-on-pay tables are stripped while board biographies and Item 404 contracts survive, and verify `EdgarWorker.process_governance_distress(..., form_type="DEF 14A")` stamps `sec_graph_layer == "GOVERNANCE_INTERLOCK"` on every chunk and edge (and `knowledge_graph/ablation.py` layered slicing excludes them from `DOMAIN1_OPERATIONAL`).
   - **Raw Materials (`Form SD`, `Exhibit 95`, `Exhibit 96`)**: Verify 3TG mineral/country/smelter rollup summary on `Form SD`, deterministic mine-safety violation & Section 107(a) closure parsing on `Exhibit 95`, and operational clause windowing (`<= 50_000` chars, dropping drill-hole tables) on `Exhibit 96`.
   - **Distress & Delisting (`NT 10-K`/`NT 10-Q`, `Form 25`)**: Verify accounting/audit, cyber/IT, liquidity, and benign administrative classification on `NT 10-K`/`NT 10-Q`, XML + text parsing of `Form 25` (voluntary merger vs. involuntary exchange delisting), PiT `actionable_session` anchoring, opt-in staging under `GOVERNANCE_DISTRESS/{TICKER}/{YEAR}/`, and zero `valid_to` / `terminate_sec_relationship` calls.
   - **Canon Integrity Update**: Update [`tests/ingestion/sec/test_sec_canon_integrity.py`](../../tests/ingestion/sec/test_sec_canon_integrity.py) for `39` canonical sections, zero remaining `PLANNED` forms, `Exhibit 95`/`96` `ACTIVE`, and expanded provenance parity set.
2. **Full-Corpus Static & Regression Gate**:
   - `.venv/bin/mypy` (0 errors across full corpus + new tests).
   - `MPLCONFIGDIR=/tmp/matplotlib .venv/bin/pytest --ignore=tests/knowledge_graph/test_embedding_store.py -q`, including [`tests/docs/test_adr_integrity.py`](../../tests/docs/test_adr_integrity.py) and [`tests/docs/test_docs_integrity.py`](../../tests/docs/test_docs_integrity.py) (updating `Table 0.4` `ingestion` `.py` count `25` $\rightarrow$ `26` for `ingestion/sec/governance_distress.py` in [`docs/technical-report/00-system-atlas.md`](../../docs/technical-report/00-system-atlas.md), [`docs/technical-report/01-pit-universe-and-ingestion.md`](../../docs/technical-report/01-pit-universe-and-ingestion.md), and [`docs/reference/ingestion-and-universe.md`](../../docs/reference/ingestion-and-universe.md)).
   - `.venv/bin/graphify update .`.

---

## 7. Consequences & Downstream Impact

- **Positive / Guarantees**:
  - Completes 100% of YarnBall's planned SEC EDGAR ingestion roadmap (`0` remaining `PLANNED` forms/exhibits), unlocking Phase 4's full multi-sector LOFO form-ablation and embedder/reranker benchmark sweep (`F0`–`F6`, `E1`–`E3`).
  - Activates YarnBall's first non-Domain-1 graph partition (`GOVERNANCE_INTERLOCK`) with end-to-end enforcement across chunks, edges, and layered ablation slices.
- **Negative / Trade-offs**:
  - Adds one new module ([`ingestion/sec/governance_distress.py`](../../ingestion/sec/governance_distress.py), incrementing `ingestion` `.py` count `25` $\rightarrow$ `26` in `00-system-atlas.md`) and 5 new canonical sections (`34` $\rightarrow$ `39`) in [`ingestion/sec/canon.py`](../../ingestion/sec/canon.py).
  - Heuristic table parsing on heterogeneous `Exhibit 95` HTML/text layouts may miss non-standard footnotes (mitigated by preserving cleaned section text alongside structured counts).
