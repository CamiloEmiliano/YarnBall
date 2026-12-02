"""
SEC EDGAR Regulatory Disclosures Ingestion Subpackage.

Modules:
- `canon`: Zero-dependency canonical SEC EDGAR form, exhibit, 8-K item & section registry (ADR-00045)
- `exhibit_filters`: `DEFAULT_SP500_BENCHMARK`, operational Exhibit 10 filter, `ZoneBSecFilingExtractor` & offline `StagedSecDiodeClient` (ADR-00053)
- `diode_reader`: Offline SHA-256 staging manifest verifier, sidecar resolver, and 50k Zone B context windowing (ADR-00053)
- `foreign`: Foreign Private Issuer (`20-F`/`40-F`/`6-K`/`Exhibit 8`) registry, Rule 306 guard & 6-K gating (ADR-00049)
- `xbrl`: Offline US-GAAP & IFRS XBRL `companyfacts` DIO & ASC 280 concentration priors store (ADR-00048)
- `parser`: `EdgarEntityLinker`, `normalize_company_name`, section extractor, LLM prompts
- `harvester`: `HistoricalSECHarvester`, `EdgarWorker`, batch queue pipeline
- `disruption_gating`: Form 8-K boilerplate sanitization & disruption gating (ADR-00014)
"""

from .canon import (
    SEC_8K_PRIORITY_TIERS,
    SEC_EXHIBIT_CANON,
    SEC_FORM_CANON,
    SEC_ITEM_DESCRIPTIONS,
    SEC_SECTION_CANON,
    SECExhibitSpec,
    SECForm8KItem,
    SECFormCategory,
    SECFormSpec,
    SECFormStatus,
    SECFormType,
    SECGraphLayer,
    SECIngestionMode,
    SECSectionSpec,
    get_default_harvest_forms,
    get_foreign_harvest_forms,
    get_form_spec,
    get_forms_by_layer,
    get_forms_by_status,
    get_sec_provenance_confidence_map,
    get_section_patterns,
    is_high_signal_section,
    is_termination_eligible_form,
    normalize_form_type,
)
from .exhibit_filters import (
    DEFAULT_SP500_BENCHMARK,
    StagedSecDiodeClient,
    ZoneBSecFilingExtractor,
    classify_exhibit_10_attachment,
    extract_operational_contract_clauses,
)
from .foreign import (
    DEFAULT_TIER1_FOREIGN_COUNTERPARTIES,
    ForeignCounterparty,
    LanguageFilterReport,
    assess_sec_6k_disruption,
    filter_english_operational_text,
    filter_foreign_counterparties,
    is_foreign_counterparty,
    lookup_foreign_counterparty,
    sanitize_sec_6k_text,
)
from .xbrl import (
    PHYSICAL_INVENTORY_GICS_SECTORS,
    XBRLConcentrationRecord,
    XBRLDIOPriorRecord,
    XBRLPriorRecord,
    XBRLPriorStore,
    extract_asc280_concentration_from_companyfacts,
    extract_xbrl_dio_priors_from_companyfacts,
    fetch_companyfacts_json,
    is_physical_inventory_sector,
    lookup_pit_xbrl_dio,
)
from .parser import (
    CORP_SUFFIXES,
    EdgarEntityLinker,
    SEC_EXTRACTION_PROMPT,
    extract_sec_relationships,
    is_high_signal_gleaning_section,
    normalize_company_name,
    rank_salient_chunks,
    score_chunk_salience,
    select_salient_sec_context,
    should_glean_chunk,
    sync_sec_companies_from_sec,
)
from .harvester import (
    EdgarWorker,
    HistoricalSECHarvester,
    run_sec_ingestion,
)
from .disruption_gating import (
    SanitizedDisruptionAssessment,
    assess_sec_8k_disruption,
    extract_8k_exhibit_texts,
    get_sec_8k_item_tier,
    normalize_staged_8k_payload,
    sanitize_sec_8k_text,
    select_primary_sec_8k_item,
)
from .diode_reader import (
    ManifestIntegrityError,
    WindowedExhibit,
    ZoneBSecFiling,
    apply_zone_b_window,
    load_staged_company_tickers_json,
    load_staged_companyfacts_json,
    load_staged_sec_filings,
    load_verified_sec_manifest,
    materialize_zone_b_filing,
    resolve_exhibit_text,
)

__all__ = [
    # Canon (ADR-00045)
    "SECFormCategory",
    "SECGraphLayer",
    "SECIngestionMode",
    "SECFormStatus",
    "SECFormType",
    "SECFormSpec",
    "SECExhibitSpec",
    "SECSectionSpec",
    "SEC_FORM_CANON",
    "SEC_EXHIBIT_CANON",
    "SECForm8KItem",
    "SEC_ITEM_DESCRIPTIONS",
    "SEC_8K_PRIORITY_TIERS",
    "SEC_SECTION_CANON",
    "normalize_form_type",
    "get_form_spec",
    "get_default_harvest_forms",
    "get_foreign_harvest_forms",
    "get_forms_by_status",
    "get_forms_by_layer",
    "is_termination_eligible_form",
    "get_section_patterns",
    "is_high_signal_section",
    "get_sec_provenance_confidence_map",
    # Exhibit Filters & Offline Diode Client (ADR-00048 / ADR-00053)
    "DEFAULT_SP500_BENCHMARK",
    "StagedSecDiodeClient",
    "ZoneBSecFilingExtractor",
    "classify_exhibit_10_attachment",
    "extract_operational_contract_clauses",
    # Foreign Counterparties (ADR-00049)
    "DEFAULT_TIER1_FOREIGN_COUNTERPARTIES",
    "ForeignCounterparty",
    "LanguageFilterReport",
    "assess_sec_6k_disruption",
    "filter_english_operational_text",
    "filter_foreign_counterparties",
    "is_foreign_counterparty",
    "lookup_foreign_counterparty",
    "sanitize_sec_6k_text",
    # XBRL Priors (ADR-00048)
    "PHYSICAL_INVENTORY_GICS_SECTORS",
    "XBRLConcentrationRecord",
    "XBRLDIOPriorRecord",
    "XBRLPriorRecord",
    "XBRLPriorStore",
    "extract_asc280_concentration_from_companyfacts",
    "extract_xbrl_dio_priors_from_companyfacts",
    "fetch_companyfacts_json",
    "is_physical_inventory_sector",
    "lookup_pit_xbrl_dio",
    # Parser
    "EdgarEntityLinker",
    "normalize_company_name",
    "CORP_SUFFIXES",
    "SEC_EXTRACTION_PROMPT",
    "score_chunk_salience",
    "rank_salient_chunks",
    "is_high_signal_gleaning_section",
    "should_glean_chunk",
    "select_salient_sec_context",
    "extract_sec_relationships",
    "sync_sec_companies_from_sec",
    # Harvester
    "HistoricalSECHarvester",
    "EdgarWorker",
    "run_sec_ingestion",
    # Disruption Gating (ADR-00014)
    "SanitizedDisruptionAssessment",
    "assess_sec_8k_disruption",
    "extract_8k_exhibit_texts",
    "get_sec_8k_item_tier",
    "normalize_staged_8k_payload",
    "sanitize_sec_8k_text",
    "select_primary_sec_8k_item",
    # Zone B Diode Reader (ADR-00053 Stage 5a-sec-2)
    "ManifestIntegrityError",
    "WindowedExhibit",
    "ZoneBSecFiling",
    "apply_zone_b_window",
    "load_staged_company_tickers_json",
    "load_staged_companyfacts_json",
    "load_staged_sec_filings",
    "load_verified_sec_manifest",
    "materialize_zone_b_filing",
    "resolve_exhibit_text",
]
