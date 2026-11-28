# ADR-00050: Phase 2c-ii Corporate Actions, Spin-Offs, IPOs, M&A & Exhibit 2 Plans

- **ADR ID**: ADR-00050
- **Filename**: `ADR-00050-corporate-actions-spinoffs-ipos-exhibit2.md`
- **Date**: 2026-11-28 22:25 UTC
- **Status**: ACCEPTED
- **Target Subsystem**: `ingestion` / `ontology` / `retrieval` / `tests` / `docs`
- **Linked Commits**: [`7da1803`](../../ingestion/sec/corporate_actions.py), [`7da1803`](../../ingestion/sec/client.py), [`7da1803`](../../ingestion/sec/harvester.py), [`7da1803`](../../ingestion/sec/canon.py), [`7da1803`](../../ontology/validation.py), [`7da1803`](../../tests/ingestion/sec/test_sec_phase2c_corporate_actions.py)

---

## 1. Context & Problem Statement

YarnBall's SEC ingestion pipeline ([`ADR-00045`](ADR-00045-canonical-sec-edgar-filing-registry-----.md), [`ADR-00046`](ADR-00046-sec-core-sections-amendments-exhibit-991.md), [`ADR-00048`](ADR-00048-exhibit-10-contracts-and-xbrl-dio-priors.md), [`ADR-00049`](ADR-00049-foreign-sec-filings-20f-40f-6k-exhibit-8.md)) covers domestic periodic/event filings (`10-K`/`10-K/A`, `10-Q`/`10-Q/A`, `8-K`/`8-K/A`, `Exhibit 10`, `Exhibit 21`, `Exhibit 99.1`), US-GAAP/IFRS XBRL priors, and foreign upstream counterparties (`20-F`/`20-F/A`, `40-F`, `6-K`, `Exhibit 8`).

However, three high-consequence structural transitions routinely rewire S&P 500 supply chains **outside** standard periodic `10-K`/`10-Q` cadences:

1. **Pre-First-`10-K` IPO Visibility Gap (`Form S-1`, `Form F-1`)**:
   - A newly listed domestic (`S-1`) or foreign (`F-1`) issuer can trade for up to 12 months before filing its first `10-K` or `20-F`. During that window, its registration statement—plus attached subsidiary schedules (`Exhibit 21` / `Exhibit 8`) and material supply contracts (`Exhibit 10`)—is the only statutory disclosure of its suppliers, customers, and facilities.
2. **Spin-Off Transition Dependencies (`Form 10` + `Exhibit 99.1` & `Exhibit 10`)**:
   - Following major S&P 500 corporate separations (e.g., Industrials, Health Care, Consumer Staples, Materials, Energy spin-offs), parent and spun-off entities frequently remain operationally coupled for 12–36 months through shared plants, ERP/IT platforms, and **Transition Services Agreements (TSAs)**. `Form 10` (EDGAR `10-12B` / `10-12G`) and its attached `Exhibit 99.1` Information Statement disclose those shared assets, TSAs, and separation timelines well before the spin-off's first `10-K`.
3. **Mergers, Acquisitions & Forced Antitrust Divestitures (`Form S-4`, `Form F-4`, `DEFM14A`, `SC TO-T`, `SC 14D-9`, `Exhibit 2`)**:
   - Stock mergers (`S-4`/`F-4`), definitive merger vote proxies (`DEFM14A`), cash tender offers (`SC TO-T`, `SC 14D-9`), and the underlying legal plan (`Exhibit 2` Plan of Acquisition, Reorganization, Merger, or Divestiture) disclose combined manufacturing footprints, FTC/DOJ antitrust divestiture remedies, outside closing dates, and breakup triggers.

Ingesting these 8 corporate-action forms and `Exhibit 2` introduces two specific operational hazards that must be neutralized deterministically:
- **Prospectus / Legal-Agreement Boilerplate Bloat**: Raw `S-1`, `S-4`, `DEFM14A`, and `Exhibit 2` filings routinely span 150–400 pages of representations and warranties, underwriting mechanics, tax opinions, and pro-forma accounting tables. Unfiltered ingestion would saturate `DEFAULT_MAX_FILING_CHARS = 50_000` and degrade LLM extraction precision.
- **Pre-Close Temporal Leakage (`ADR-00033` Invariant #8)**: Corporate-action filings describe *proposed* or *pending* restructurings that may be modified, blocked by regulators, or terminated prior to completion. Allowing a proposed merger proxy or `Exhibit 2` plan to close `valid_to` on active supply edges would leak uncertain future outcomes backward into historical backtests.

---

## 2. Decision Drivers & Constraints

1. **Strict Opt-In Harvesting Until Phase 4 Ablation**: All 8 corporate-action forms retain `default_batch_harvest = False` in [`ingestion/sec/canon.py`](../../ingestion/sec/canon.py) so `get_default_harvest_forms()` remains strictly the 6 domestic core forms (`10-K`, `10-K/A`, `10-Q`, `10-Q/A`, `8-K`, `8-K/A`). Corporate-action harvesting is invoked explicitly (opt-in or event-triggered) until [`ADR-00047`](ADR-00047-kg-form-ablation-embedder-reranker-study.md) LOFO ablation validates net lift.
2. **Deterministic `Exhibit 2` Pre-Fetch Filtering & Clause Windowing**: Mirroring [`ADR-00048`](ADR-00048-exhibit-10-contracts-and-xbrl-dio-priors.md)'s `Exhibit 10` pipeline, `Exhibit 2` attachments must pass a deterministic attachment filter before text extraction and undergo operational clause windowing strictly bounded at `DEFAULT_MAX_FILING_CHARS = 50_000`.
3. **Targeted Section Slicing for Massive Registration & Proxy Books**: Prospectuses (`S-1`, `F-1`, `S-4`, `F-4`), spin-off Information Statements (`Form 10`), merger proxies (`DEFM14A`), and tender-offer statements (`SC TO-T`, `SC 14D-9`) must be sliced to high-signal operational/structural sections (Business, Risk Factors, Properties/Facilities, Spin-Off/TSA Overview, Merger Summary, Regulatory Approvals & Divestitures) rather than ingested verbatim.
4. **Strict `ADR-00033` Invariant #8 Preservation**: `allow_contract_termination` remains strictly `False` on all 8 corporate-action forms. Only domestic Form `8-K` / `8-K/A` may close edge `valid_to`. Every corporate-action filing is anchored to NYSE regular sessions via [`actionable_session`](../../retrieval/temporal.py), and any stated target closing or separation date is stored strictly as non-leaking informational metadata.
5. **Cross-Border Reuse (`ADR-00049`)**: Foreign corporate-action forms (`F-1`, `F-4`) reuse [`filter_english_operational_text`](../../ingestion/sec/foreign.py) (SEC Rule 306 guard) and `extract_exhibit_8_subsidiaries`, while domestic `S-1` and `Form 10` reuse `extract_exhibit_21_subsidiaries`, `extract_exhibit_99_attachments`, and `extract_exhibit_10_contracts`.
6. **Zero New Cross-Package Import Cycles (`ADR-00045` Invariants #1 and #5)**: [`ingestion/sec/canon.py`](../../ingestion/sec/canon.py) remains stdlib-only, `ontology/` remains free of `ingestion` imports (confidence parity enforced via unit tests), and `contagion/` stays a zero-dependency leaf.

---

## 3. Considered Alternatives & Rejection Rationale

- **Alternative A: Add all 8 corporate-action forms to `get_default_harvest_forms()` and scan every S&P 500 constituent annually.** Rejected. Corporate actions are sparse, event-driven disclosures; scanning all 500 constituents across 8 extra forms by default inflates EDGAR API latency and introduces uncalibrated noise prior to Phase 4 LOFO ablation.
- **Alternative B: Ingest full raw `S-4`, `DEFM14A`, and `Exhibit 2` documents without section slicing or clause windowing.** Rejected. Standard 200+ page merger agreements and proxies are dominated by legal representations, tax disclosures, and pro-forma financial footnotes that blow past the `50_000`-char filing budget and crowd out operational supply-chain evidence.
- **Alternative C: Close active graph edges (`valid_to`) using the expected closing date stated in `DEFM14A`, `S-4`, or `Exhibit 2`.** Rejected. Violates [`ADR-00033`](ADR-00033-bitemporal-pit-contract-for-read-paths--.md) Invariant #8; deals are frequently delayed, restructured, or blocked by antitrust authorities, and legal completion/termination is authoritatively disclosed on Form `8-K` (`Item 2.01` / `Item 1.02`).

---

## 4. Decision Outcome

### 4.1 Canon & Ontology Confidence Activation ([`ingestion/sec/canon.py`](../../ingestion/sec/canon.py) & [`ontology/validation.py`](../../ontology/validation.py))

1. **Promote Phase 2c-ii Forms & `Exhibit 2` to `ACTIVE`**:
   - Promote all 8 `CORPORATE_ACTION_MA_SPINOFF` forms and `SEC_EXHIBIT_CANON["Exhibit 2"]` from `PLANNED` to `ACTIVE` (all remaining in `SECGraphLayer.DOMAIN1_OPERATIONAL`, `default_batch_harvest = False`, `allow_contract_termination = False`):
     - `FORM_10` $\rightarrow$ `provenance_key = "SEC_FORM_10"`, `base_confidence = 0.98`
     - `FORM_S1` $\rightarrow$ `provenance_key = "SEC_S1"`, `base_confidence = 0.98`
     - `FORM_F1` $\rightarrow$ `provenance_key = "SEC_F1"`, `base_confidence = 0.98`
     - `FORM_S4`, `FORM_F4` $\rightarrow$ `provenance_key = "SEC_S4_F4"`, `base_confidence = 0.95`
     - `FORM_DEFM14A` $\rightarrow$ `provenance_key = "SEC_DEFM14A"`, `base_confidence = 0.95`
     - `FORM_SC_TO_T`, `FORM_SC_14D9` $\rightarrow$ `provenance_key = "SEC_TENDER_OFFER"`, `base_confidence = 0.95`
     - `SEC_EXHIBIT_CANON["Exhibit 2"]` $\rightarrow$ `provenance_key = "SEC_EXHIBIT_2"`, `base_confidence = 0.98`
   - Add matching entries (`SEC_FORM_10`, `SEC_S1`, `SEC_F1`, `SEC_S4_F4`, `SEC_DEFM14A`, `SEC_TENDER_OFFER`, `SEC_EXHIBIT_2`) to `PROVENANCE_CONFIDENCE_MAP` in [`ontology/validation.py`](../../ontology/validation.py) with exact numeric parity (zero `ontology -> ingestion` imports).
   - Add `get_corporate_action_harvest_forms() -> Tuple[str, ...]` in [`ingestion/sec/canon.py`](../../ingestion/sec/canon.py) returning `("10", "S-1", "F-1", "S-4", "F-4", "DEFM14A", "SC TO-T", "SC 14D-9")`, while `get_default_harvest_forms()` remains untouched.
   - Extend `_FORM_ALIASES` to normalize common EDGAR corporate-action filing variants (`10-12B/A`, `10-12G/A` $\rightarrow$ `"10"`; `S-1/A` $\rightarrow$ `"S-1"`; `F-1/A` $\rightarrow$ `"F-1"`; `S-4/A` $\rightarrow$ `"S-4"`; `F-4/A` $\rightarrow$ `"F-4"`; `SC TO-T/A`, `SCTO-T` $\rightarrow$ `"SC TO-T"`; `SC 14D9`, `SC 14D-9/A` $\rightarrow$ `"SC 14D-9"`).
2. **Extend `SEC_SECTION_CANON` (`29` $\rightarrow$ `34` canonical sections)**:
   - `Information Statement - Spin-Off Overview (Form 10)` (`applicable_forms=(FORM_10,)`, `high_signal_gleaning=True`)
   - `Prospectus Business & Supply Chain (S-1/F-1)` (`applicable_forms=(FORM_S1, FORM_F1)`, `high_signal_gleaning=True`)
   - `Merger Summary, Facilities & Regulatory Remedies (S-4/F-4/DEFM14A)` (`applicable_forms=(FORM_S4, FORM_F4, FORM_DEFM14A)`, `high_signal_gleaning=True`)
   - `Tender Offer Terms & Recommendation (SC TO-T/SC 14D-9)` (`applicable_forms=(FORM_SC_TO_T, FORM_SC_14D9)`, `high_signal_gleaning=True`)
   - `Exhibit 2 - Plan of Acquisition, Merger or Divestiture` (`applicable_forms=(FORM_8K, FORM_S4, FORM_F4, FORM_10K, FORM_DEFM14A)`, `high_signal_gleaning=True`)

### 4.2 Dedicated Corporate Actions Module ([`ingestion/sec/corporate_actions.py`](../../ingestion/sec/corporate_actions.py))

Create [`ingestion/sec/corporate_actions.py`](../../ingestion/sec/corporate_actions.py) encapsulating corporate-action classification, `Exhibit 2` pre-fetch filtering and clause windowing, targeted narrative slicing, and non-leaking metadata extraction:

1. **Action-Family Classification (`CorporateActionFamily`, `classify_corporate_action_form`)**:
   - Maps canonical forms into four operational families:
     - `IPO`: `S-1`, `F-1`
     - `SPIN_OFF`: `10` (`10-12B`, `10-12G`)
     - `MERGER_PROXY`: `S-4`, `F-4`, `DEFM14A`
     - `TENDER_OFFER`: `SC TO-T`, `SC 14D-9`
2. **Pre-Fetch `Exhibit 2` Classification Gate (`classify_exhibit_2_attachment`)**:
   - Matches `document_type` against `^EX[- ]?2(?:\.\d+)?\b` (skipping binaries/images).
   - **Deterministic Exclusion Stoplist**: rejects pure non-operational administrative attachments (e.g., `escrow`, `voting agreement`, `support agreement`, `lock-up`, `power of attorney`, `letter of transmittal`, `tax matters`, `employee matters`).
   - **Deterministic Structural Allowlist**: accepts acquisition, merger, reorganization, separation, distribution, asset purchase, stock purchase, contribution, and divestiture plans (`merger`, `acquisition`, `reorganization`, `separation`, `distribution`, `asset purchase`, `stock purchase`, `divestiture`, `plan of arrangement`, `business combination`, `spin-off`, `spinoff`).
3. **Operational `Exhibit 2` Clause Windowing (`extract_exhibit_2_operational_clauses`)**:
   - Preserves the **preamble / parties & recitals** (first ~`4_000` chars identifying exact legal counterparties and transaction structure) plus paragraphs/sections matching operational/structural cues (`divestiture`, `antitrust`, `ftc`, `doj`, `hsr`, `regulatory approval`, `remedy`, `facility`, `plant`, `manufacturing`, `fab`, `supply`, `transition services`, `tsa`, `separation`, `distribution date`, `outside date`, `end date`, `closing condition`, `material adverse effect`, `termination fee`, `breakup fee`, `subsidiary`, `intellectual property`, `license`).
   - Strips boilerplate representations/warranties, tax definitions, and signature blocks, bounding each plan independently at `DEFAULT_MAX_FILING_CHARS = 50_000`.
4. **Targeted Prospectus & Proxy Section Slicer (`extract_corporate_action_sections`)**:
   - Splits raw registration/proxy text by high-signal operational headings (e.g., `Business`, `Risk Factors`, `Properties`, `The Separation` / `Transition Services`, `Summary of the Merger`, `Regulatory Approvals`, `Antitrust`, `The Tender Offer`, `Reasons for the Recommendation`), discarding underwriting, tax consequences, dilution, and pro-forma financial footnote blocks.
   - Applies [`filter_english_operational_text`](../../ingestion/sec/foreign.py) automatically for foreign `F-1` / `F-4` filings.
   - Bounds each extracted section cleanly so total filing payload stays within `DEFAULT_MAX_FILING_CHARS = 50_000`.
5. **Non-Leaking Structural Metadata (`CorporateActionMetadata`, `extract_corporate_action_metadata`)**:
   - Frozen dataclass recording `form_type`, `action_family`, `filing_stage` (`"REGISTRATION"`, `"DEFINITIVE_PROXY"`, `"TENDER_OFFER"`, `"SPIN_OFF_REGISTRATION"`), `filing_date`, `acceptance_datetime`, `valid_from` (via `actionable_session`), `mentions_tsa: bool`, `mentions_antitrust_divestiture: bool`, and `stated_target_close_date: Optional[str]`.
   - Strictly informational: never modifies `valid_to` or historical read predicates.

### 4.3 Client, Harvester & Worker Integration ([`ingestion/sec/client.py`](../../ingestion/sec/client.py) & [`ingestion/sec/harvester.py`](../../ingestion/sec/harvester.py))

1. **`EdgarClient` Corporate-Action Extractors ([`ingestion/sec/client.py`](../../ingestion/sec/client.py))**:
   - `extract_exhibit_2_plans(filing, *, max_plans=3, max_chars=DEFAULT_MAX_FILING_CHARS) -> List[Dict[str, Any]]` returning filtered, clause-windowed `Exhibit 2` plans (`exhibit_key`, `description`, `matched_category`, `text`, `raw_char_count`, `filtered_char_count`).
   - Optional `include_exhibit_2: bool = False` keyword parameter on `fetch_recent_8k` and `extract_10k_sections` so `Exhibit 2` plans attached to `8-K` or `10-K` filings can be harvested on demand without changing default behavior.
   - `fetch_corporate_action_filings(ticker_or_cik, *, forms=None, year=None, limit=5) -> List[Any]` fetching requested forms from `get_corporate_action_harvest_forms()` (plus EDGAR `10-12B` / `10-12G` aliases when `"10"` is requested).
   - `extract_corporate_action_bundle(filing, *, include_exhibit_2=True, include_exhibit_10=False, include_subsidiaries=True, max_chars=DEFAULT_MAX_FILING_CHARS) -> Dict[str, Any]`:
     - Uses `EdgarClient._coerce_section_text(...)` defensively on all `edgartools` outputs.
     - Automatically extracts `Exhibit 99.1` Information Statements for `Form 10`, `Exhibit 21` subsidiaries for `S-1`, `Exhibit 8` subsidiaries for `F-1`, `Exhibit 10` operational contracts (including TSAs) when requested, and `Exhibit 2` plans for `S-4`/`F-4`/`DEFM14A`.
2. **Opt-In Corporate-Action Harvesting & Persistence ([`ingestion/sec/harvester.py`](../../ingestion/sec/harvester.py))**:
   - Add `HistoricalSECHarvester.harvest_corporate_actions_year(ticker_or_cik, year, *, forms=None, include_exhibit_2=True, include_exhibit_10=False)` staging under `{output_dir}/CORPORATE_ACTIONS/{TICKER}/{YEAR}/` (`metadata.json`, section `.txt` files, `exhibit_2_plans.json`, `subsidiaries.json`, `corporate_action_metadata.json`).
   - Add opt-in `include_corporate_actions: bool = False` on `harvest_company_year(...)` (default `False` to preserve exact existing behavior).
   - Add `EdgarWorker.process_corporate_action(ticker_or_cik, *, form_type, year=None, gics_sector=None)` ingesting sliced sections, `Exhibit 2` clauses, and IPO subsidiaries into `sec_subsidiaries`, `document_chunks`, `kg_nodes`/`kg_edges`, and Memgraph with `form_type`, `sec_graph_layer="DOMAIN1_OPERATIONAL"`, and `actionable_session` PiT timestamps.

---

## 5. Invariants & Guardrails

1. **Default Harvest Isolation**: `get_default_harvest_forms()` remains strictly `("10-K", "10-K/A", "10-Q", "10-Q/A", "8-K", "8-K/A")`, and `harvest_company_year(...)` never fetches corporate-action forms unless `include_corporate_actions=True`.
2. **Strict Termination Eligibility (`ADR-00033` Invariant #8)**: `is_termination_eligible_form(ft)` must remain strictly `False` for all 8 corporate-action forms (`10`, `S-1`, `F-1`, `S-4`, `F-4`, `DEFM14A`, `SC TO-T`, `SC 14D-9`), and `stated_target_close_date` must never be written to `valid_to`.
3. **`Exhibit 2` Noise & Budget Guard**: `classify_exhibit_2_attachment` must deterministically reject non-operational schedules (escrow, voting, lock-up, tax/employee matters), and `extract_exhibit_2_operational_clauses` must bound output strictly to `<= DEFAULT_MAX_FILING_CHARS` (`50_000` chars).
4. **Prospectus / Proxy Section Slicing Guard**: `extract_corporate_action_sections` must preserve operational/structural narrative while discarding underwriting, tax opinion, and pro-forma boilerplate, and must apply Rule 306 English filtering to `F-1`/`F-4`.
5. **Defensive `edgartools` Text Coercion**: All new `EdgarClient` methods must coerce filing/attachment text via `EdgarClient._coerce_section_text(...)` rather than `str(...)`.
6. **Zero New Cross-Package Import Cycles & Confidence Parity (`ADR-00045` Invariants #1 and #5)**: All 7 new provenance keys (`SEC_FORM_10`, `SEC_S1`, `SEC_F1`, `SEC_S4_F4`, `SEC_DEFM14A`, `SEC_TENDER_OFFER`, `SEC_EXHIBIT_2`) match `ontology/validation.py:PROVENANCE_CONFIDENCE_MAP` exactly with zero `ontology -> ingestion` imports; `ingestion/sec/canon.py` remains stdlib-only and `contagion/` stays a zero-dependency leaf.

---

## 6. Verification Plan

1. **New Phase 2c-ii Unit & Integration Suite** ([`tests/ingestion/sec/test_sec_phase2c_corporate_actions.py`](../../tests/ingestion/sec/test_sec_phase2c_corporate_actions.py)):
   - **Canon & Ontology Parity**: Verify all 8 corporate-action forms and `Exhibit 2` are `ACTIVE`, `get_default_harvest_forms()` is unchanged, `get_corporate_action_harvest_forms()` returns all 8 canonical codes, `is_termination_eligible_form(...)` is `False` for all 8 forms, EDGAR aliases (`10-12B`, `10-12G`, `S-1/A`, `SC 14D-9/A`) normalize cleanly, and all 7 new provenance keys match `PROVENANCE_CONFIDENCE_MAP`.
   - **`Exhibit 2` Classifier & Clause Windowing**: Verify merger/divestiture/separation plans pass while escrow/voting/lock-up/tax attachments are rejected; verify operational clauses (antitrust divestitures, shared plants, TSAs, outside dates, breakup fees) survive trimming while boilerplate reps & warranties are dropped under `50_000` chars.
   - **Spin-Off (`Form 10`), IPO (`S-1` / `F-1`) & M&A (`S-4` / `F-4` / `DEFM14A` / `SC TO-T` / `SC 14D-9`) Extraction**: Verify section slicing, `Form 10` `Exhibit 99.1` Information Statement + `Exhibit 10` TSA extraction, `S-1` `Exhibit 21` and `F-1` `Exhibit 8` + Rule 306 filtering, non-leaking `CorporateActionMetadata` (`valid_from` via `actionable_session`, `stated_target_close_date` informational only), opt-in staging under `CORPORATE_ACTIONS/{TICKER}/{YEAR}/`, and `EdgarWorker.process_corporate_action` chunk/subsidiary persistence.
   - **Canon Integrity Update**: Update [`tests/ingestion/sec/test_sec_canon_integrity.py`](../../tests/ingestion/sec/test_sec_canon_integrity.py) for the newly `ACTIVE` Phase 2c-ii forms, `Exhibit 2`, and `34` canonical sections.
2. **Full-Corpus Static & Regression Gate**:
   - `.venv/bin/mypy` (0 errors across full corpus + new tests).
   - `MPLCONFIGDIR=/tmp/matplotlib .venv/bin/pytest --ignore=tests/knowledge_graph/test_embedding_store.py -q`, including [`tests/docs/test_adr_integrity.py`](../../tests/docs/test_adr_integrity.py) and [`tests/docs/test_docs_integrity.py`](../../tests/docs/test_docs_integrity.py) (updating `Table 0.4` `ingestion` `.py` count `24` $\rightarrow$ `25` for `ingestion/sec/corporate_actions.py` in [`docs/technical-report/00-system-atlas.md`](../../docs/technical-report/00-system-atlas.md) and [`docs/reference/ingestion-and-universe.md`](../../docs/reference/ingestion-and-universe.md)).
   - `.venv/bin/graphify update .`.

---

## 7. Consequences & Downstream Impact

- **Positive / Guarantees**:
  - Closes pre-first-`10-K` IPO blind spots, captures post-spin-off TSA/shared-plant dependencies, and surfaces M&A facility combinations and FTC/DOJ antitrust divestitures before periodic annual reports catch up.
  - Preserves zero-leakage Point-in-Time invariants (`ADR-00033` Invariant #8) and keeps default S&P 500 batch harvesting clean until Phase 4 empirical ablation proves net lift.
- **Negative / Trade-offs**:
  - Adds one new module ([`ingestion/sec/corporate_actions.py`](../../ingestion/sec/corporate_actions.py), incrementing `ingestion` `.py` count `24` $\rightarrow$ `25` in `00-system-atlas.md`) and 5 new canonical sections (`29` $\rightarrow$ `34`) in [`ingestion/sec/canon.py`](../../ingestion/sec/canon.py).
  - Regex-based prospectus/proxy section slicing cannot capture every bespoke M&A heading layout (mitigated by graceful fallback to bounded preamble + high-signal paragraph windowing).
