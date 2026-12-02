"""YarnBall Zone B SEC Policy Overlay over `collectors.sec.canon` (ADR-00045 / ADR-00053 Stage 5a-sec-1).

Delegates all universal SEC EDGAR regulatory taxonomy, statutory Form 8-K items,
form aliases, and 39 compiled structural section header regexes to standalone
`collectors.sec.canon`, while retaining strictly YarnBall's Zone B modeling policies:
1. Knowledge Graph partition routing (`SECGraphLayer`) and ablation lifecycle (`SECFormStatus`).
2. Epistemic provenance confidence priors (`get_sec_provenance_confidence_map`).
3. Edge termination eligibility (`ADR-00033` Invariant #8) and 4-tier Form 8-K disruption lattice.
4. Targeted Pass-2 LLM gleaning & GICS sector elevation rules (`is_high_signal_section`).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re
from typing import Dict, List, Optional, Pattern, Tuple

from collectors.sec.canon import (
    SEC_EXHIBIT_CANON as _BASE_SEC_EXHIBIT_CANON,
    SEC_FORM_CANON as _BASE_SEC_FORM_CANON,
    SEC_ITEM_DESCRIPTIONS as _BASE_SEC_ITEM_DESCRIPTIONS,
    SEC_SECTION_CANON as _BASE_SEC_SECTION_CANON,
    SECForm8KItem as _BaseSECForm8KItem,
    SECFormCategory as _BaseSECFormCategory,
    SECFormType as _BaseSECFormType,
    normalize_form_type as _base_normalize_form_type,
)

# Explicit re-export bindings (single source of truth in `collectors.sec.canon`)
SECFormCategory = _BaseSECFormCategory
SECFormType = _BaseSECFormType
SECForm8KItem = _BaseSECForm8KItem
SEC_ITEM_DESCRIPTIONS: Dict[str, str] = _BASE_SEC_ITEM_DESCRIPTIONS
normalize_form_type = _base_normalize_form_type


class SECGraphLayer(str, Enum):
    """Target Knowledge Graph partition preventing cross-domain topology pollution."""

    DOMAIN1_OPERATIONAL = "DOMAIN1_OPERATIONAL"
    GOVERNANCE_INTERLOCK = "GOVERNANCE_INTERLOCK"
    CAPITAL_OWNERSHIP = "CAPITAL_OWNERSHIP"
    FINANCING_OFFERING = "FINANCING_OFFERING"


class SECIngestionMode(str, Enum):
    """Primary Zone B parsing modality for an SEC filing or exhibit."""

    TEXT_LLM_EXTRACTION = "TEXT_LLM_EXTRACTION"
    STRUCTURED_XML_OR_XBRL = "STRUCTURED_XML_OR_XBRL"
    HYBRID = "HYBRID"


class SECFormStatus(str, Enum):
    """Lifecycle posture in YarnBall's Zone B ingestion pipeline and ablation roadmap."""

    ACTIVE = "ACTIVE"
    PLANNED = "PLANNED"
    OPTIONAL_ABLATION = "OPTIONAL_ABLATION"


@dataclass(frozen=True)
class SECFormSpec:
    """Composed SEC form specification combining `collectors.sec.canon` facts + Zone B policy."""

    form_type: SECFormType
    category: SECFormCategory
    graph_layer: SECGraphLayer
    ingestion_mode: SECIngestionMode
    status: SECFormStatus
    default_batch_harvest: bool
    allow_contract_termination: bool
    tracked_exhibits: Tuple[str, ...]
    provenance_key: Optional[str]
    base_confidence: float
    roadmap_phase: str
    sector_scope: str
    description: str


@dataclass(frozen=True)
class SECExhibitSpec:
    """Composed SEC exhibit specification combining `collectors.sec.canon` facts + Zone B policy."""

    exhibit_key: str
    status: SECFormStatus
    applicable_forms: Tuple[SECFormType, ...]
    ingestion_mode: SECIngestionMode
    provenance_key: Optional[str]
    base_confidence: float
    roadmap_phase: str
    description: str


@dataclass(frozen=True)
class SECSectionSpec:
    """Composed section spec combining `collectors.sec.canon` header regex + Zone B gleaning policy."""

    canonical_name: str
    header_pattern: Pattern[str]
    applicable_forms: Tuple[SECFormType, ...]
    high_signal_gleaning: bool
    sector_gleaning_only: Tuple[str, ...] = ()
    gleaning_match_pattern: Optional[Pattern[str]] = None


# ==============================================================================
# 1. ZONE B FORM POLICY OVERLAY (COMPOSED WITH collectors.sec.canon.SEC_FORM_CANON)
# ==============================================================================

_FormPolicyTuple = Tuple[
    SECGraphLayer,
    SECIngestionMode,
    SECFormStatus,
    bool,
    bool,
    Optional[str],
    float,
    str,
    str,
]

_YARNBALL_FORM_POLICY: Dict[SECFormType, _FormPolicyTuple] = {
    SECFormType.FORM_10K: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.HYBRID, SECFormStatus.ACTIVE, True, False, "SEC_10K_ITEM1", 0.98, "Phase 1 / 2a", "All 11 S&P 500 GICS sectors"),
    SECFormType.FORM_10KA: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.HYBRID, SECFormStatus.ACTIVE, True, False, "SEC_10K_ITEM1", 0.98, "Phase 2a", "All 11 S&P 500 GICS sectors"),
    SECFormType.FORM_10Q: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.HYBRID, SECFormStatus.ACTIVE, True, False, "SEC_10Q", 0.95, "Phase 1 / 2a", "All 11 S&P 500 GICS sectors"),
    SECFormType.FORM_10QA: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.HYBRID, SECFormStatus.ACTIVE, True, False, "SEC_10Q", 0.95, "Phase 2a", "All 11 S&P 500 GICS sectors"),
    SECFormType.FORM_8K: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.TEXT_LLM_EXTRACTION, SECFormStatus.ACTIVE, True, True, "SEC_8K", 0.95, "Phase 1 / 2a", "All 11 S&P 500 GICS sectors"),
    SECFormType.FORM_8KA: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.TEXT_LLM_EXTRACTION, SECFormStatus.ACTIVE, True, True, "SEC_8K", 0.95, "Phase 1 / 2a", "All 11 S&P 500 GICS sectors"),
    SECFormType.FORM_10: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.TEXT_LLM_EXTRACTION, SECFormStatus.ACTIVE, False, False, "SEC_FORM_10", 0.98, "Phase 2c", "Industrials, Health Care, Staples, Materials, Energy"),
    SECFormType.FORM_S1: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.TEXT_LLM_EXTRACTION, SECFormStatus.ACTIVE, False, False, "SEC_S1", 0.98, "Phase 2c", "All 11 S&P 500 GICS sectors"),
    SECFormType.FORM_F1: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.TEXT_LLM_EXTRACTION, SECFormStatus.ACTIVE, False, False, "SEC_F1", 0.98, "Phase 2c", "Non-U.S. newly listed suppliers"),
    SECFormType.FORM_S4: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.TEXT_LLM_EXTRACTION, SECFormStatus.ACTIVE, False, False, "SEC_S4_F4", 0.95, "Phase 2c", "Energy, Health Care, Financials, Industrials, Consumer"),
    SECFormType.FORM_F4: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.TEXT_LLM_EXTRACTION, SECFormStatus.ACTIVE, False, False, "SEC_S4_F4", 0.95, "Phase 2c", "Cross-border M&A counterparties"),
    SECFormType.FORM_DEFM14A: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.TEXT_LLM_EXTRACTION, SECFormStatus.ACTIVE, False, False, "SEC_DEFM14A", 0.95, "Phase 2c", "All 11 S&P 500 GICS sectors"),
    SECFormType.FORM_SC_TO_T: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.TEXT_LLM_EXTRACTION, SECFormStatus.ACTIVE, False, False, "SEC_TENDER_OFFER", 0.95, "Phase 2c", "Health Care/Biotech, Industrials, IT"),
    SECFormType.FORM_SC_14D9: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.TEXT_LLM_EXTRACTION, SECFormStatus.ACTIVE, False, False, "SEC_TENDER_OFFER", 0.95, "Phase 2c", "Health Care/Biotech, Industrials, IT"),
    SECFormType.FORM_20F: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.HYBRID, SECFormStatus.ACTIVE, False, False, "SEC_20F", 0.98, "Phase 2c", "Non-U.S. Tier-1 suppliers across Pharma, Energy, Materials, Semis"),
    SECFormType.FORM_20FA: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.HYBRID, SECFormStatus.ACTIVE, False, False, "SEC_20F", 0.98, "Phase 2c", "Non-U.S. Tier-1 suppliers"),
    SECFormType.FORM_40F: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.HYBRID, SECFormStatus.ACTIVE, False, False, "SEC_40F", 0.98, "Phase 2c", "Canadian MJDS pipelines, energy, fertilizer, mining, and Class-I rail"),
    SECFormType.FORM_6K: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.TEXT_LLM_EXTRACTION, SECFormStatus.ACTIVE, False, False, "SEC_6K", 0.95, "Phase 2c", "Non-U.S. Tier-1 suppliers across all sectors"),
    SECFormType.FORM_DEF14A: (SECGraphLayer.GOVERNANCE_INTERLOCK, SECIngestionMode.TEXT_LLM_EXTRACTION, SECFormStatus.ACTIVE, False, False, "SEC_DEF14A", 0.95, "Phase 2d", "All 11 S&P 500 GICS sectors"),
    SECFormType.FORM_SD: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.TEXT_LLM_EXTRACTION, SECFormStatus.ACTIVE, False, False, "SEC_FORM_SD", 0.95, "Phase 2d", "Materials, Industrials, Aerospace, Electronics"),
    SECFormType.FORM_NT_10K: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.TEXT_LLM_EXTRACTION, SECFormStatus.ACTIVE, False, False, "SEC_NT_FILING", 0.95, "Phase 2d", "All 11 S&P 500 GICS sectors"),
    SECFormType.FORM_NT_10Q: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.TEXT_LLM_EXTRACTION, SECFormStatus.ACTIVE, False, False, "SEC_NT_FILING", 0.95, "Phase 2d", "All 11 S&P 500 GICS sectors"),
    SECFormType.FORM_25: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.STRUCTURED_XML_OR_XBRL, SECFormStatus.ACTIVE, False, False, "SEC_FORM_25", 1.00, "Phase 2d", "All 11 S&P 500 GICS sectors"),
    SECFormType.FORM_4: (SECGraphLayer.CAPITAL_OWNERSHIP, SECIngestionMode.STRUCTURED_XML_OR_XBRL, SECFormStatus.OPTIONAL_ABLATION, False, False, "SEC_FORM_4", 1.00, "Ablation", "All 11 S&P 500 GICS sectors"),
    SECFormType.FORM_13F_HR: (SECGraphLayer.CAPITAL_OWNERSHIP, SECIngestionMode.STRUCTURED_XML_OR_XBRL, SECFormStatus.OPTIONAL_ABLATION, False, False, None, 1.00, "Ablation", "Institutional asset managers"),
    SECFormType.FORM_SC_13D: (SECGraphLayer.CAPITAL_OWNERSHIP, SECIngestionMode.TEXT_LLM_EXTRACTION, SECFormStatus.OPTIONAL_ABLATION, False, False, None, 0.95, "Ablation", "All 11 S&P 500 GICS sectors"),
    SECFormType.FORM_SC_13G: (SECGraphLayer.CAPITAL_OWNERSHIP, SECIngestionMode.TEXT_LLM_EXTRACTION, SECFormStatus.OPTIONAL_ABLATION, False, False, None, 0.95, "Ablation", "All 11 S&P 500 GICS sectors"),
    SECFormType.FORM_ARS: (SECGraphLayer.DOMAIN1_OPERATIONAL, SECIngestionMode.TEXT_LLM_EXTRACTION, SECFormStatus.OPTIONAL_ABLATION, False, False, None, 0.90, "Ablation", "All 11 S&P 500 GICS sectors"),
    SECFormType.FORM_S3: (SECGraphLayer.FINANCING_OFFERING, SECIngestionMode.TEXT_LLM_EXTRACTION, SECFormStatus.OPTIONAL_ABLATION, False, False, None, 0.90, "Ablation", "All 11 S&P 500 GICS sectors"),
    SECFormType.FORM_424B2: (SECGraphLayer.FINANCING_OFFERING, SECIngestionMode.TEXT_LLM_EXTRACTION, SECFormStatus.OPTIONAL_ABLATION, False, False, None, 0.85, "Ablation", "Financials structured-note issuers"),
    SECFormType.FORM_424B5: (SECGraphLayer.FINANCING_OFFERING, SECIngestionMode.TEXT_LLM_EXTRACTION, SECFormStatus.OPTIONAL_ABLATION, False, False, None, 0.85, "Ablation", "All 11 S&P 500 GICS sectors"),
    SECFormType.FORM_FWP: (SECGraphLayer.FINANCING_OFFERING, SECIngestionMode.TEXT_LLM_EXTRACTION, SECFormStatus.OPTIONAL_ABLATION, False, False, None, 0.85, "Ablation", "All 11 S&P 500 GICS sectors"),
    SECFormType.FORM_D: (SECGraphLayer.FINANCING_OFFERING, SECIngestionMode.STRUCTURED_XML_OR_XBRL, SECFormStatus.OPTIONAL_ABLATION, False, False, None, 0.90, "Ablation", "Private exempt offerings"),
}

SEC_FORM_CANON: Dict[SECFormType, SECFormSpec] = {}
for _ft, _base_form in _BASE_SEC_FORM_CANON.items():
    (
        _layer,
        _mode,
        _status,
        _default_harvest,
        _allow_term,
        _prov_key,
        _base_conf,
        _phase,
        _sector_scope,
    ) = _YARNBALL_FORM_POLICY[_ft]
    SEC_FORM_CANON[_ft] = SECFormSpec(
        form_type=_base_form.form_type,
        category=_base_form.category,
        graph_layer=_layer,
        ingestion_mode=_mode,
        status=_status,
        default_batch_harvest=_default_harvest,
        allow_contract_termination=_allow_term,
        tracked_exhibits=_base_form.tracked_exhibits,
        provenance_key=_prov_key,
        base_confidence=_base_conf,
        roadmap_phase=_phase,
        sector_scope=_sector_scope,
        description=_base_form.description,
    )


# ==============================================================================
# 2. ZONE B EXHIBIT POLICY OVERLAY (COMPOSED WITH collectors.sec.canon)
# ==============================================================================

_ExhibitPolicyTuple = Tuple[
    SECFormStatus,
    SECIngestionMode,
    Optional[str],
    float,
    str,
]

_YARNBALL_EXHIBIT_POLICY: Dict[str, _ExhibitPolicyTuple] = {
    "Exhibit 21": (SECFormStatus.ACTIVE, SECIngestionMode.HYBRID, "SEC_EXHIBIT_21", 1.00, "Phase 1"),
    "Exhibit 99.1": (SECFormStatus.ACTIVE, SECIngestionMode.TEXT_LLM_EXTRACTION, None, 0.95, "Phase 2a / 2c"),
    "Exhibit 10": (SECFormStatus.ACTIVE, SECIngestionMode.TEXT_LLM_EXTRACTION, "SEC_EXHIBIT_10", 0.98, "Phase 2b"),
    "Exhibit 101 / XBRL": (SECFormStatus.ACTIVE, SECIngestionMode.STRUCTURED_XML_OR_XBRL, "SEC_XBRL_COMPANYFACTS", 1.00, "Phase 2b"),
    "Exhibit 8": (SECFormStatus.ACTIVE, SECIngestionMode.HYBRID, "SEC_EXHIBIT_8", 1.00, "Phase 2c"),
    "Exhibit 2": (SECFormStatus.ACTIVE, SECIngestionMode.TEXT_LLM_EXTRACTION, "SEC_EXHIBIT_2", 0.98, "Phase 2c"),
    "Exhibit 95": (SECFormStatus.ACTIVE, SECIngestionMode.HYBRID, "SEC_EXHIBIT_95", 0.98, "Phase 2d"),
    "Exhibit 96": (SECFormStatus.ACTIVE, SECIngestionMode.TEXT_LLM_EXTRACTION, "SEC_EXHIBIT_96", 0.95, "Phase 2d"),
    "Exhibit 4": (SECFormStatus.OPTIONAL_ABLATION, SECIngestionMode.TEXT_LLM_EXTRACTION, None, 0.95, "Ablation"),
}

SEC_EXHIBIT_CANON: Dict[str, SECExhibitSpec] = {
    _ex_key: SECExhibitSpec(
        exhibit_key=_base_ex.exhibit_key,
        status=_YARNBALL_EXHIBIT_POLICY[_ex_key][0],
        applicable_forms=_base_ex.applicable_forms,
        ingestion_mode=_YARNBALL_EXHIBIT_POLICY[_ex_key][1],
        provenance_key=_YARNBALL_EXHIBIT_POLICY[_ex_key][2],
        base_confidence=_YARNBALL_EXHIBIT_POLICY[_ex_key][3],
        roadmap_phase=_YARNBALL_EXHIBIT_POLICY[_ex_key][4],
        description=_base_ex.description,
    )
    for _ex_key, _base_ex in _BASE_SEC_EXHIBIT_CANON.items()
}


# ==============================================================================
# 3. ZONE B FORM 8-K 4-TIER DISRUPTION PRIORITY LATTICE (ADR-00014 / ADR-00045)
# ==============================================================================

SEC_8K_PRIORITY_TIERS: Tuple[Tuple[int, Tuple[str, ...]], ...] = (
    (
        1,
        (
            SECForm8KItem.ITEM_1_05.value,
            SECForm8KItem.ITEM_1_04.value,
            SECForm8KItem.ITEM_1_03.value,
            SECForm8KItem.ITEM_1_02.value,
            SECForm8KItem.ITEM_2_05.value,
            SECForm8KItem.ITEM_2_06.value,
            SECForm8KItem.ITEM_2_04.value,
        ),
    ),
    (
        2,
        (
            SECForm8KItem.ITEM_1_01.value,
            SECForm8KItem.ITEM_8_01.value,
        ),
    ),
    (
        3,
        (
            SECForm8KItem.ITEM_2_01.value,
            SECForm8KItem.ITEM_2_02.value,
            SECForm8KItem.ITEM_2_03.value,
            SECForm8KItem.ITEM_7_01.value,
        ),
    ),
    (
        4,
        (
            SECForm8KItem.ITEM_3_01.value,
            SECForm8KItem.ITEM_3_02.value,
            SECForm8KItem.ITEM_3_03.value,
            SECForm8KItem.ITEM_4_01.value,
            SECForm8KItem.ITEM_4_02.value,
            SECForm8KItem.ITEM_5_01.value,
            SECForm8KItem.ITEM_5_02.value,
            SECForm8KItem.ITEM_5_03.value,
            SECForm8KItem.ITEM_5_04.value,
            SECForm8KItem.ITEM_5_05.value,
            SECForm8KItem.ITEM_5_06.value,
            SECForm8KItem.ITEM_5_07.value,
            SECForm8KItem.ITEM_5_08.value,
            SECForm8KItem.ITEM_6_01.value,
            SECForm8KItem.ITEM_6_02.value,
            SECForm8KItem.ITEM_6_03.value,
            SECForm8KItem.ITEM_6_04.value,
            SECForm8KItem.ITEM_6_05.value,
            SECForm8KItem.ITEM_9_01.value,
        ),
    ),
)


# ==============================================================================
# 4. ZONE B PASS-2 GLEANING OVERLAY (COMPOSED WITH collectors.sec.canon REGEXES)
# ==============================================================================

_SectionPolicyTuple = Tuple[
    bool,
    Tuple[str, ...],
    Optional[Pattern[str]],
    Optional[str],  # Optional legacy display-name override for downstream parity
]

_YARNBALL_SECTION_POLICY: Dict[str, _SectionPolicyTuple] = {
    "Item 1 - Business": (True, (), re.compile(r"(?:^\s*item\s*1\s*$|\bitem\s*1\s*[-–—.\s]+business\b)", re.IGNORECASE), None),
    "Item 1A - Risk Factors": (True, (), re.compile(r"\bitem\s*1a\b", re.IGNORECASE), None),
    "Item 1C - Cybersecurity": (True, (), re.compile(r"\bitem\s*1c\b", re.IGNORECASE), None),
    "Item 2 - Properties": (False, ("Real Estate",), re.compile(r"(?:^\s*item\s*2\s*$|\bitem\s*2\s*[-–—.\s]+properties\b)", re.IGNORECASE), None),
    "Item 4 - Mine Safety Disclosures": (False, ("Materials", "Energy"), re.compile(r"(?:^\s*item\s*4\s*$|\bitem\s*4\s*[-–—.\s]+mine\s+safety\b|\bmine\s+safety\b)", re.IGNORECASE), None),
    "Item 7 - Management Discussion and Analysis": (False, ("Financials",), re.compile(r"(?:\bitem\s*7\b(?!a\b)(?!\.\d)|\bpart\s*i\s*,?\s*item\s*2\b.*\b(?:management|md&a)\b|\bmanagement(?:'s)?\s+discussion\s+and\s+analysis\b)", re.IGNORECASE), None),
    "Item 1.01 - Entry into Material Agreement": (True, (), re.compile(r"\bitem\s*1\.01\b", re.IGNORECASE), None),
    "Item 1.02 - Termination of Material Agreement": (True, (), re.compile(r"\bitem\s*1\.02\b", re.IGNORECASE), None),
    "Item 1.03 - Bankruptcy or Receivership": (True, (), re.compile(r"\bitem\s*1\.03\b", re.IGNORECASE), None),
    "Item 1.04 - Mine Safety Shutdowns": (True, (), re.compile(r"\bitem\s*1\.04\b", re.IGNORECASE), None),
    "Item 1.05 - Material Cybersecurity Incidents": (True, (), re.compile(r"\bitem\s*1\.05\b", re.IGNORECASE), None),
    "Item 2.01 - Completion of Acquisition or Disposition": (True, (), re.compile(r"\bitem\s*2\.01\b", re.IGNORECASE), None),
    "Item 2.04 - Acceleration of Financial Obligations": (True, (), re.compile(r"\bitem\s*2\.04\b", re.IGNORECASE), None),
    "Item 2.05 - Exit or Disposal Activities": (True, (), re.compile(r"\bitem\s*2\.05\b", re.IGNORECASE), None),
    "Item 2.06 - Material Impairments": (True, (), re.compile(r"\bitem\s*2\.06\b", re.IGNORECASE), None),
    "Item 8.01 - Other Events": (True, (), re.compile(r"\bitem\s*8\.01\b", re.IGNORECASE), None),
    "Exhibit 10 - Material Contract": (True, (), re.compile(r"\bexhibit\s*10(?:\.\d+)?\b", re.IGNORECASE), None),
    "Item 3.D - Risk Factors (20-F)": (True, (), re.compile(r"\bitem\s*3\.?d\b", re.IGNORECASE), None),
    "Item 4 - Information on the Company (20-F)": (True, (), re.compile(r"\bitem\s*4\s*[-–—.]+\s*information\s+on\s+the\s+company\b", re.IGNORECASE), None),
    "Item 5 - Operating and Financial Review (20-F)": (False, ("Financials",), re.compile(r"\bitem\s*5\s*[-–—.\s]+operating\s+and\s+financial\s+review\b", re.IGNORECASE), None),
    "Annual Information Form (40-F)": (True, (), re.compile(r"\bannual\s+information\s+form\b|\b40-f\b", re.IGNORECASE), None),
    "Information Statement - Spin-Off Overview (Form 10)": (True, (), re.compile(r"\binformation\s+statement\b|\bspin[-\s]?off\b|\bseparation\s+and\s+distribution\b", re.IGNORECASE), None),
    "Prospectus Business Overview (S-1/F-1)": (True, (), re.compile(r"\bprospectus\s+business\b|\bs-1\b|\bf-1\b|\bprospectus\s+summary\b", re.IGNORECASE), "Prospectus Business & Supply Chain (S-1/F-1)"),
    "Merger Summary & Regulatory Approvals (S-4/F-4/DEFM14A)": (True, (), re.compile(r"\bmerger\s+summary\b|\bregulatory\s+remedies\b|\bantitrust\b|\bdefm14a\b", re.IGNORECASE), "Merger Summary, Facilities & Regulatory Remedies (S-4/F-4/DEFM14A)"),
    "Tender Offer Terms & Recommendation (SC TO-T/SC 14D-9)": (True, (), re.compile(r"\btender\s+offer\b|\bsolicitation\s+or\s+recommendation\b|\bsc\s*14d-?9\b|\bsc\s*to-?t\b", re.IGNORECASE), None),
    "Exhibit 2 - Plan of Acquisition, Merger or Divestiture": (True, (), re.compile(r"\bexhibit\s*2(?:\.\d+)?\b", re.IGNORECASE), None),
    "Governance - Board & Item 404 Related-Party (DEF 14A)": (True, (), re.compile(r"\bboard\s+interlocks?\b|\bitem\s*404\b|\brelated[-\s]?party\b|\bdef\s*14a\b", re.IGNORECASE), "Governance - Board Interlocks & Item 404 Related-Party (DEF 14A)"),
    "Conflict Minerals Disclosure (Form SD)": (True, (), re.compile(r"\bconflict\s+minerals?\b|\b3tg\b|\bsmelter\b|\bform\s*sd\b", re.IGNORECASE), "Conflict Minerals & 3TG Smelter Disclosure (Form SD)"),
    "Late Filing Narrative Explanation (NT 10-K/NT 10-Q)": (True, (), re.compile(r"\blate\s+filing\b|\bpart\s+iii\b|\bnt\s*10-[kq]\b", re.IGNORECASE), None),
    "Exhibit 95 - Mine Safety Disclosures": (False, ("Materials", "Energy"), re.compile(r"\bexhibit\s*95(?:\.\d+)?\b|\bmine\s+safety\s+disclosures?\b", re.IGNORECASE), None),
    "Exhibit 96 - Mining Technical Report Summary": (False, ("Materials", "Energy"), re.compile(r"\bexhibit\s*96(?:\.\d+)?\b|\btechnical\s+report\s+summary\b", re.IGNORECASE), None),
}

SEC_SECTION_CANON: Tuple[SECSectionSpec, ...] = tuple(
    SECSectionSpec(
        canonical_name=_YARNBALL_SECTION_POLICY.get(_base_sec.canonical_name, (False, (), None, None))[3]
        or _base_sec.canonical_name,
        header_pattern=_base_sec.header_pattern,
        applicable_forms=_base_sec.applicable_forms,
        high_signal_gleaning=_YARNBALL_SECTION_POLICY.get(_base_sec.canonical_name, (False, (), None, None))[0],
        sector_gleaning_only=_YARNBALL_SECTION_POLICY.get(_base_sec.canonical_name, (False, (), None, None))[1],
        gleaning_match_pattern=_YARNBALL_SECTION_POLICY.get(_base_sec.canonical_name, (False, (), None, None))[2],
    )
    for _base_sec in _BASE_SEC_SECTION_CANON
)

_ITEM_1B_EXCLUSION_RE = re.compile(r"\bitem\s*1b\b", re.IGNORECASE)
_FORM_VALUE_MAP: Dict[str, SECFormType] = {ft.value: ft for ft in SECFormType}


# ==============================================================================
# 5. CANONICAL HELPER FUNCTIONS
# ==============================================================================

def get_form_spec(form_type: Optional[str]) -> Optional[SECFormSpec]:
    """Look up the composed Zone B `SECFormSpec` for a form type string or enum, if registered."""
    if isinstance(form_type, SECFormType):
        return SEC_FORM_CANON.get(form_type)
    normalized = normalize_form_type(form_type)
    enum_val = _FORM_VALUE_MAP.get(normalized)
    return SEC_FORM_CANON.get(enum_val) if enum_val is not None else None


def get_default_harvest_forms() -> Tuple[str, ...]:
    """Return canonical form codes enabled for default Domain-1 batch harvesting."""
    return tuple(
        spec.form_type.value
        for spec in SEC_FORM_CANON.values()
        if spec.status == SECFormStatus.ACTIVE and spec.default_batch_harvest
    )


def get_foreign_harvest_forms() -> Tuple[str, ...]:
    """Return canonical ACTIVE form codes for opt-in non-U.S. counterparty harvesting (ADR-00049)."""
    return tuple(
        spec.form_type.value
        for spec in SEC_FORM_CANON.values()
        if spec.status == SECFormStatus.ACTIVE and spec.category == SECFormCategory.FOREIGN_COUNTERPARTY
    )


def get_corporate_action_harvest_forms() -> Tuple[str, ...]:
    """Return canonical ACTIVE form codes for opt-in corporate actions, spin-offs, IPOs & M&A (ADR-00050)."""
    return tuple(
        spec.form_type.value
        for spec in SEC_FORM_CANON.values()
        if spec.status == SECFormStatus.ACTIVE
        and spec.category == SECFormCategory.CORPORATE_ACTION_MA_SPINOFF
    )


def get_governance_distress_harvest_forms() -> Tuple[str, ...]:
    """Return canonical ACTIVE form codes for Phase 2d governance, raw-materials & distress filings (ADR-00051)."""
    target_categories = (
        SECFormCategory.GOVERNANCE_PROXY,
        SECFormCategory.SECTOR_RAW_MATERIALS,
        SECFormCategory.DISTRESS_LATE_FILING,
    )
    return tuple(
        spec.form_type.value
        for spec in SEC_FORM_CANON.values()
        if spec.status == SECFormStatus.ACTIVE and spec.category in target_categories
    )


def get_forms_by_status(status: SECFormStatus) -> Tuple[SECFormType, ...]:
    """Return all canonical SECFormType entries carrying the requested lifecycle status."""
    return tuple(spec.form_type for spec in SEC_FORM_CANON.values() if spec.status == status)


def get_forms_by_layer(layer: SECGraphLayer) -> Tuple[SECFormType, ...]:
    """Return all canonical SECFormType entries assigned to a given Knowledge Graph layer."""
    return tuple(spec.form_type for spec in SEC_FORM_CANON.values() if spec.graph_layer == layer)


def is_termination_eligible_form(form_type: Optional[str]) -> bool:
    """Return True iff `form_type` is legally permitted to close edge `valid_to` (ADR-00033 Invariant #8)."""
    spec = get_form_spec(form_type)
    return bool(spec and spec.allow_contract_termination)


def get_section_patterns(form_type: Optional[str] = None) -> List[Tuple[str, Pattern[str]]]:
    """Return compiled `(canonical_name, header_pattern)` tuples for FinancialSectionSegmenter."""
    if form_type is None:
        return [(spec.canonical_name, spec.header_pattern) for spec in SEC_SECTION_CANON]
    normalized = normalize_form_type(form_type)
    target = _FORM_VALUE_MAP.get(normalized)
    if target is None:
        return [(spec.canonical_name, spec.header_pattern) for spec in SEC_SECTION_CANON]
    return [
        (spec.canonical_name, spec.header_pattern)
        for spec in SEC_SECTION_CANON
        if target in spec.applicable_forms
    ]


def is_high_signal_section(
    section_name: Optional[str],
    *,
    gics_sector: Optional[str] = None,
) -> bool:
    """Return True when `section_name` qualifies for targeted Pass-2 gleaning (ADR-00035 / ADR-00045 / ADR-00046)."""
    if not section_name:
        return False
    raw = str(section_name).strip()
    if _ITEM_1B_EXCLUSION_RE.search(raw):
        return False
    norm_sector = str(gics_sector).strip().lower() if gics_sector else ""
    for spec in SEC_SECTION_CANON:
        sector_allowed = bool(
            norm_sector
            and any(sec.strip().lower() == norm_sector for sec in spec.sector_gleaning_only)
        )
        if not spec.high_signal_gleaning and not sector_allowed:
            continue
        if raw.lower() == spec.canonical_name.lower():
            return True
        if spec.gleaning_match_pattern is not None and spec.gleaning_match_pattern.search(raw):
            return True
    return False


def get_sec_provenance_confidence_map() -> Dict[str, float]:
    """Return canonical SEC provenance-key -> base-confidence weights (parity-checked with ontology/validation.py)."""
    mapping: Dict[str, float] = {}
    for spec in SEC_FORM_CANON.values():
        if spec.provenance_key:
            mapping[spec.provenance_key] = spec.base_confidence
    for ex_spec in SEC_EXHIBIT_CANON.values():
        if ex_spec.provenance_key:
            mapping[ex_spec.provenance_key] = ex_spec.base_confidence
    return mapping


__all__ = [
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
    "get_corporate_action_harvest_forms",
    "get_governance_distress_harvest_forms",
    "get_forms_by_status",
    "get_forms_by_layer",
    "is_termination_eligible_form",
    "get_section_patterns",
    "is_high_signal_section",
    "get_sec_provenance_confidence_map",
]
