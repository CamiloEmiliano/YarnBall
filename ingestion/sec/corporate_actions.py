"""Corporate Actions, Spin-Offs, IPOs, M&A & Exhibit 2 Ingestion Helpers (ADR-00050).

Provides:
1. Action-family taxonomy (`CorporateActionFamily`: IPO, SPIN_OFF, MERGER_PROXY, TENDER_OFFER).
2. Deterministic `Exhibit 2` pre-fetch attachment gate (`classify_exhibit_2_attachment`)
   and operational clause windowing (`extract_exhibit_2_operational_clauses`) bounded to
   `DEFAULT_MAX_FILING_CHARS` (`50_000` chars).
3. Targeted prospectus / spin-off / proxy narrative slicer (`extract_corporate_action_sections`)
   reusing `filter_english_operational_text` (SEC Rule 306) on `F-1` / `F-4`.
4. Non-leaking structural metadata extractor (`CorporateActionMetadata`,
   `extract_corporate_action_metadata`) anchored via `actionable_session` (`ADR-00033`),
   recording stated closing/separation dates strictly as informational metadata.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
import re
from typing import Any, Dict, List, Optional, Pattern, Tuple

from ingestion.sec.canon import SECFormType, normalize_form_type
from ingestion.sec.disruption_gating import DEFAULT_MAX_FILING_CHARS
from ingestion.sec.foreign import filter_english_operational_text
from retrieval.temporal import actionable_session


class CorporateActionFamily(str, Enum):
    """Operational corporate-action categories mapped from canonical SEC forms."""

    IPO = "IPO"
    SPIN_OFF = "SPIN_OFF"
    MERGER_PROXY = "MERGER_PROXY"
    TENDER_OFFER = "TENDER_OFFER"


_FORM_TO_FAMILY: Dict[str, CorporateActionFamily] = {
    SECFormType.FORM_S1.value: CorporateActionFamily.IPO,
    SECFormType.FORM_F1.value: CorporateActionFamily.IPO,
    SECFormType.FORM_10.value: CorporateActionFamily.SPIN_OFF,
    SECFormType.FORM_S4.value: CorporateActionFamily.MERGER_PROXY,
    SECFormType.FORM_F4.value: CorporateActionFamily.MERGER_PROXY,
    SECFormType.FORM_DEFM14A.value: CorporateActionFamily.MERGER_PROXY,
    SECFormType.FORM_SC_TO_T.value: CorporateActionFamily.TENDER_OFFER,
    SECFormType.FORM_SC_14D9.value: CorporateActionFamily.TENDER_OFFER,
}

_FORM_TO_STAGE: Dict[str, str] = {
    SECFormType.FORM_10.value: "SPIN_OFF_REGISTRATION",
    SECFormType.FORM_S1.value: "REGISTRATION",
    SECFormType.FORM_F1.value: "REGISTRATION",
    SECFormType.FORM_S4.value: "REGISTRATION",
    SECFormType.FORM_F4.value: "REGISTRATION",
    SECFormType.FORM_DEFM14A.value: "DEFINITIVE_PROXY",
    SECFormType.FORM_SC_TO_T.value: "TENDER_OFFER",
    SECFormType.FORM_SC_14D9.value: "TENDER_OFFER",
}


def classify_corporate_action_form(form_type: Optional[str]) -> Optional[CorporateActionFamily]:
    """Map a raw or canonical SEC corporate-action form string to `CorporateActionFamily`."""
    normalized = normalize_form_type(form_type)
    return _FORM_TO_FAMILY.get(normalized)


# ==============================================================================
# 1. Pre-Fetch Exhibit 2 Classification & Operational Clause Windowing
# ==============================================================================

_EXCLUDED_EXHIBIT_TYPES_RE = re.compile(
    r"^(?:EX[- \t]*)?(?:101|104)(?:\b|[._-])|^(?:GRAPHIC|ZIP|EXCEL|XML|JSON|PDF)\b",
    re.IGNORECASE,
)
_EXCLUDED_EXHIBIT_EXTS: Tuple[str, ...] = (
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".svg",
    ".pdf",
    ".zip",
    ".xls",
    ".xlsx",
    ".xsd",
    ".xml",
)

_EXHIBIT_2_TYPE_RE = re.compile(r"^EX[- \t]?2(?:\.(\d+))?(?![0-9A-Za-z])", re.IGNORECASE)
_EXHIBIT_2_DESC_RE = re.compile(r"\bexhibit\s*2(?:\.(\d+))?(?![0-9A-Za-z])", re.IGNORECASE)

_EX2_EXCLUSION_STOPLIST_RE = re.compile(
    r"(?:"
    r"\bescrow\b|"
    r"\bvoting\s+agreement\b|"
    r"\bsupport\s+agreement\b|"
    r"\block[-\s]?up\b|"
    r"\bpower\s+of\s+attorney\b|"
    r"\bletter\s+of\s+transmittal\b|"
    r"\btax\s+matters\b|"
    r"\bemployee\s+matters\b|"
    r"\bproxy\s+card\b|"
    r"\bpress\s+release\b"
    r")",
    re.IGNORECASE,
)

_EX2_STRUCTURAL_ALLOWLIST: Tuple[Tuple[str, Pattern[str]], ...] = (
    (
        "DIVESTITURE_PLAN",
        re.compile(r"\b(?:divestiture|remedy\s+sale|carve[-\s]?out)\b", re.IGNORECASE),
    ),
    (
        "SPINOFF_SEPARATION_PLAN",
        re.compile(
            r"\b(?:separation(?:\s+and\s+distribution)?|distribution\s+agreement|spin[-\s]?off|spinoff|contribution\s+agreement)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "MERGER_PLAN",
        re.compile(r"\b(?:merger|business\s+combination|plan\s+of\s+arrangement)\b", re.IGNORECASE),
    ),
    (
        "ACQUISITION_PLAN",
        re.compile(
            r"\b(?:acquisition|asset\s+purchase|stock\s+purchase)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "REORGANIZATION_PLAN",
        re.compile(r"\b(?:reorganization|restructuring\s+plan)\b", re.IGNORECASE),
    ),
)

_EX2_BODY_SECTION_START_RE = re.compile(
    r"^\s*(?:(?:ARTICLE|SECTION)\s+[IVX0-9]+|\d+\.\s+[A-Z][A-Z0-9\s,&/-]{2,})",
    re.IGNORECASE,
)
_EX2_SIGNATURE_TAIL_RE = re.compile(
    r"(?:\n|^)\s*(?:IN\s+WITNESS\s+WHEREOF\b|SIGNATURES?\s*$)",
    re.IGNORECASE | re.MULTILINE,
)
_EX2_BOILERPLATE_HEADING_RE = re.compile(
    r"^\s*(?:(?:ARTICLE|SECTION)\s+[IVX0-9]+[.\s:\-–—]+|\d+\.\s+)"
    r"(?:DEFINITIONS?|NOTICES?|MISCELLANEOUS|COUNTERPARTS|SEVERABILITY|ENTIRE\s+AGREEMENT|"
    r"GOVERNING\s+LAW|HEADINGS|WAIVER|FURTHER\s+ASSURANCES|INTERPRETATION|"
    r"REPRESENTATIONS\s+AND\s+WARRANTIES|TAX\s+DEFINITIONS|EXPENSES\s+AND\s+FEES)\b",
    re.IGNORECASE,
)
_EX2_OPERATIONAL_CLAUSE_RE = re.compile(
    r"(?:"
    r"\bdivestitur\w*\b|"
    r"\bantitrust\b|"
    r"\bftc\b|"
    r"\bdoj\b|"
    r"\bhsr\b|"
    r"\bregulatory\s+approvals?\b|"
    r"\bremed(?:y|ies)\b|"
    r"\bfacilit(?:y|ies)\b|"
    r"\bplant\b|"
    r"\bmanufacturing\b|"
    r"\bfab\b|"
    r"\bsupply\b|"
    r"\btransition\s+services?\b|"
    r"\btsa\b|"
    r"\bseparation\b|"
    r"\bdistribution\s+date\b|"
    r"\boutside\s+date\b|"
    r"\bend\s+date\b|"
    r"\bclosing\s+conditions?\b|"
    r"\bmaterial\s+adverse\s+effect\b|"
    r"\btermination\s+fee\b|"
    r"\bbreakup\s+fee\b|"
    r"\bsubsidiar(?:y|ies)\b|"
    r"\bintellectual\s+property\b|"
    r"\blicens(?:e|ing)\b"
    r")",
    re.IGNORECASE,
)
_EX2_STRONG_STRUCTURAL_CUE_RE = re.compile(
    r"(?:\bdivestitur\w*\b|\bantitrust\b|\bftc\b|\bdoj\b|\btransition\s+services?\b|"
    r"\boutside\s+date\b|\bbreakup\s+fee\b|\btermination\s+fee\b|\bdistribution\s+date\b)",
    re.IGNORECASE,
)


def classify_exhibit_2_attachment(
    doc_type: str,
    description: str = "",
    document_name: str = "",
) -> Optional[str]:
    """Deterministically gate Exhibit 2 attachments before text extraction (ADR-00050).

    Returns the matched structural plan category (`DIVESTITURE_PLAN`,
    `SPINOFF_SEPARATION_PLAN`, `MERGER_PLAN`, `ACQUISITION_PLAN`, or
    `REORGANIZATION_PLAN`), or `None` if non-Exhibit-2, binary, or excluded by stoplist.
    """
    dt = (doc_type or "").strip().upper()
    desc = (description or "").strip()
    dname = (document_name or "").strip().lower()

    if dt and _EXCLUDED_EXHIBIT_TYPES_RE.match(dt):
        return None
    if dname and dname.endswith(_EXCLUDED_EXHIBIT_EXTS):
        return None

    is_ex2 = bool(_EXHIBIT_2_TYPE_RE.match(dt)) if dt else bool(_EXHIBIT_2_DESC_RE.search(desc))
    if not is_ex2:
        return None

    haystack = f"{desc} {dname}".strip()
    if not haystack:
        return None
    if _EX2_EXCLUSION_STOPLIST_RE.search(haystack):
        return None

    for category, pattern in _EX2_STRUCTURAL_ALLOWLIST:
        if pattern.search(haystack):
            return category
    return None


def extract_exhibit_2_operational_clauses(
    raw_text: str,
    *,
    max_chars: int = DEFAULT_MAX_FILING_CHARS,
    preamble_chars: int = 4_000,
) -> str:
    """Preserve Exhibit 2 parties/recitals + divestiture/facility/TSA/closing clauses under `max_chars`."""
    if not raw_text:
        return ""
    cleaned = raw_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        return ""

    sig_match = _EX2_SIGNATURE_TAIL_RE.search(cleaned)
    if sig_match is not None and sig_match.start() >= 200:
        cleaned = cleaned[: sig_match.start()].rstrip()

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n+", cleaned) if p.strip()]
    if not paragraphs:
        return cleaned[:max_chars] if max_chars > 0 else cleaned

    kept_preamble: List[str] = []
    preamble_len = 0
    body_start_idx = 0

    for idx, para in enumerate(paragraphs):
        if idx > 0 and _EX2_BODY_SECTION_START_RE.match(para):
            body_start_idx = idx
            break
        if preamble_len > 0 and preamble_len + len(para) + 2 > preamble_chars:
            body_start_idx = idx
            break
        kept_preamble.append(
            para[:preamble_chars] if preamble_len == 0 and len(para) > preamble_chars else para
        )
        preamble_len += len(kept_preamble[-1]) + 2
        body_start_idx = idx + 1

    kept_body: List[str] = []
    for para in paragraphs[body_start_idx:]:
        if _EX2_BOILERPLATE_HEADING_RE.match(para) and not _EX2_STRONG_STRUCTURAL_CUE_RE.search(para):
            continue
        if _EX2_OPERATIONAL_CLAUSE_RE.search(para):
            kept_body.append(para)

    combined = "\n\n".join([*kept_preamble, *kept_body]).strip()
    if not combined:
        combined = cleaned
    if max_chars > 0 and len(combined) > max_chars:
        combined = combined[:max_chars].rstrip()
    return combined


# ==============================================================================
# 2. Targeted Prospectus, Spin-Off & Proxy Section Slicer
# ==============================================================================

_HEADING_SPECS: Tuple[Tuple[str, Pattern[str]], ...] = (
    (
        "_SKIP_BOILERPLATE",
        re.compile(
            r"^\s*(?:PART\s+[IVX]+\s*[-–—.]\s*)?"
            r"(?:UNDERWRITING|PLAN\s+OF\s+DISTRIBUTION|MATERIAL\s+U\.S\.\s+FEDERAL\s+INCOME\s+TAX|"
            r"CERTAIN\s+U\.S\.\s+FEDERAL\s+INCOME\s+TAX|DILUTION|CAPITALIZATION|"
            r"UNAUDITED\s+PRO\s+FORMA|SELECTED\s+(?:CONSOLIDATED\s+)?FINANCIAL\s+DATA|"
            r"INDEX\s+TO\s+FINANCIAL\s+STATEMENTS|LEGAL\s+MATTERS|EXPERTS|WHERE\s+YOU\s+CAN\s+FIND)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "spinoff_tsa_overview",
        re.compile(
            r"^\s*(?:THE\s+SEPARATION(?:\s+AND\s+DISTRIBUTION)?|SPIN[-\s]?OFF\s+OVERVIEW|"
            r"TRANSITION\s+SERVICES\s+AGREEMENT(?:S)?|RELATIONSHIPS\s+WITH\s+THE\s+PARENT|"
            r"CERTAIN\s+RELATIONSHIPS\s+AND\s+RELATED\s+(?:PERSON|PARTY)\s+TRANSACTIONS)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "merger_summary_remedies",
        re.compile(
            r"^\s*(?:SUMMARY\s+OF\s+THE\s+MERGER|THE\s+MERGER(?:\s+AGREEMENT)?|"
            r"REGULATORY\s+APPROVALS(?:\s+REQUIRED\s+FOR\s+THE\s+MERGER)?|"
            r"ANTITRUST\s+(?:MATTERS|CLEARANCE|REMEDIES)|DIVESTITURES?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "tender_offer_terms",
        re.compile(
            r"^\s*(?:THE\s+TENDER\s+OFFER|TERMS\s+OF\s+THE\s+OFFER|"
            r"SOLICITATION\s+OR\s+RECOMMENDATION|REASONS\s+FOR\s+THE\s+RECOMMENDATION|"
            r"PURPOSE\s+OF\s+THE\s+OFFER\s+AND\s+PLANS)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "risk_factors",
        re.compile(r"^\s*(?:ITEM\s+1A[.\s–—\-]+)?RISK\s+FACTORS\b", re.IGNORECASE),
    ),
    (
        "properties_facilities",
        re.compile(
            r"^\s*(?:ITEM\s+2[.\s–—\-]+)?(?:PROPERTIES|FACILITIES|MANUFACTURING\s+AND\s+FACILITIES)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "business_overview",
        re.compile(
            r"^\s*(?:ITEM\s+1[.\s–—\-]+BUSINESS|PROSPECTUS\s+SUMMARY|OUR\s+BUSINESS|BUSINESS\s+OVERVIEW|"
            r"INFORMATION\s+ABOUT\s+THE\s+COMPANY|INDUSTRY\s+AND\s+SUPPLIERS)\b",
            re.IGNORECASE,
        ),
    ),
)

_OPERATIONAL_FALLBACK_CUE_RE = re.compile(
    r"(?:\bsuppl(?:ier|y)\b|\bcustomer\b|\bmanufactur\w*\b|\bfacilit(?:y|ies)\b|\bplant\b|"
    r"\btransition\s+services?\b|\bdivestitur\w*\b|\bantitrust\b|\bspin[-\s]?off\b|\bmerger\b|"
    r"\btender\s+offer\b|\bsole[-\s]+source\b|\bfoundry\b|\bpipeline\b)",
    re.IGNORECASE,
)


def _match_heading(line: str) -> Optional[str]:
    stripped = line.strip()
    if not stripped or len(stripped) > 120:
        return None
    for bucket, pattern in _HEADING_SPECS:
        if pattern.match(stripped):
            return bucket
    return None


def _allocate_section_budgets(
    buckets: Dict[str, str],
    *,
    max_chars: int,
) -> Dict[str, str]:
    if not buckets:
        return {}
    if max_chars <= 0:
        return buckets

    total = sum(len(v) for v in buckets.values())
    if total <= max_chars:
        return buckets

    trimmed: Dict[str, str] = {}
    remaining_budget = max_chars
    keys = list(buckets.keys())
    for idx, key in enumerate(keys):
        val = buckets[key]
        if idx == len(keys) - 1:
            alloc = max(0, remaining_budget)
        else:
            share = max(1, int(max_chars * (len(val) / total)))
            alloc = min(len(val), share, remaining_budget)
        if alloc > 0:
            trimmed[key] = val[:alloc].rstrip()
            remaining_budget -= len(trimmed[key])
    return {k: v for k, v in trimmed.items() if v}


def extract_corporate_action_sections(
    raw_text: str,
    form_type: str,
    *,
    max_chars: int = DEFAULT_MAX_FILING_CHARS,
) -> Dict[str, str]:
    """Slice corporate-action prospectus/proxy text to operational sections under `max_chars` (ADR-00050)."""
    if not raw_text:
        return {}

    canonical_form = normalize_form_type(form_type)
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return {}

    # SEC Rule 306 English/bilingual guard for foreign F-1 / F-4 registration statements
    if canonical_form in (SECFormType.FORM_F1.value, SECFormType.FORM_F4.value):
        filtered_text, lang_report = filter_english_operational_text(text)
        if not lang_report.is_usable_english:
            return {}
        text = filtered_text

    buckets: Dict[str, List[str]] = {}
    current_bucket: Optional[str] = None

    for line in text.splitlines():
        matched = _match_heading(line)
        if matched is not None:
            current_bucket = matched
            if matched != "_SKIP_BOILERPLATE":
                buckets.setdefault(matched, []).append(line.strip())
            continue
        if current_bucket is not None and current_bucket != "_SKIP_BOILERPLATE":
            buckets[current_bucket].append(line)

    assembled: Dict[str, str] = {}
    for key, lines in buckets.items():
        body = "\n".join(lines).strip()
        if body:
            assembled[key] = body

    if not assembled:
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n+", text) if p.strip()]
        operational_paras = [p for p in paragraphs if _OPERATIONAL_FALLBACK_CUE_RE.search(p)]
        fallback_text = "\n\n".join(operational_paras) if operational_paras else text
        if max_chars > 0:
            fallback_text = fallback_text[:max_chars].rstrip()
        if fallback_text:
            assembled["summary_extract"] = fallback_text
        return assembled

    return _allocate_section_budgets(assembled, max_chars=max_chars)


# ==============================================================================
# 3. Non-Leaking Structural Metadata Extractor (ADR-00033 Invariant #8)
# ==============================================================================

_TSA_MENTION_RE = re.compile(
    r"\b(?:transition\s+services?\s+agreement|transition\s+services|tsa)\b",
    re.IGNORECASE,
)
_ANTITRUST_DIVESTITURE_RE = re.compile(
    r"(?:\bdivestitur\w*\b|\bantitrust\s+remed\w*\b|\bftc\b|\bdoj\b|\bconsent\s+decree\b|"
    r"\bhart[-\s]?scott[-\s]?rodino\b|\bhsr\b)",
    re.IGNORECASE,
)
_TARGET_CLOSE_DATE_RE = re.compile(
    r"(?:expected\s+to\s+close|anticipated\s+closing\s+date|target\s+closing\s+date|"
    r"expected\s+closing\s+date|expected\s+distribution\s+date|separation\s+date|outside\s+date|"
    r"scheduled\s+to\s+expire)"
    r"[^.\n]{0,60}?"
    r"((?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},\s+\d{4}"
    r"|\d{4}-\d{2}-\d{2})",
    re.IGNORECASE,
)


def _normalize_extracted_date(raw_date: str) -> str:
    cleaned = raw_date.strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", cleaned):
        return cleaned
    try:
        return datetime.strptime(cleaned, "%B %d, %Y").strftime("%Y-%m-%d")
    except ValueError:
        return cleaned


@dataclass(frozen=True)
class CorporateActionMetadata:
    """Non-leaking structural metadata for corporate-action SEC filings (ADR-00050)."""

    form_type: str
    action_family: str
    filing_stage: str
    filing_date: Optional[str]
    acceptance_datetime: Optional[str]
    valid_from: Optional[str]
    known_at: Optional[str]
    mentions_tsa: bool
    mentions_antitrust_divestiture: bool
    stated_target_close_date: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "form_type": self.form_type,
            "action_family": self.action_family,
            "filing_stage": self.filing_stage,
            "filing_date": self.filing_date,
            "acceptance_datetime": self.acceptance_datetime,
            "valid_from": self.valid_from,
            "known_at": self.known_at,
            "mentions_tsa": self.mentions_tsa,
            "mentions_antitrust_divestiture": self.mentions_antitrust_divestiture,
            "stated_target_close_date": self.stated_target_close_date,
        }


def extract_corporate_action_metadata(
    raw_text: str,
    form_type: str,
    *,
    filing_date: Optional[str] = None,
    acceptance_datetime: Optional[str] = None,
) -> CorporateActionMetadata:
    """Extract PiT-anchored corporate-action metadata without altering `valid_to` (ADR-00050)."""
    canonical_form = normalize_form_type(form_type)
    family = classify_corporate_action_form(canonical_form)
    family_val = family.value if family is not None else "UNKNOWN"
    stage_val = _FORM_TO_STAGE.get(canonical_form, "CORPORATE_ACTION")

    session_date, known_at_utc, _ = actionable_session(
        acceptance_datetime,
        fallback_doc_date=filing_date or None,
    )
    valid_from_iso = session_date.isoformat() if session_date is not None else None
    known_at_iso = known_at_utc.isoformat() if known_at_utc is not None else None

    text = raw_text or ""
    close_match = _TARGET_CLOSE_DATE_RE.search(text)
    stated_close = _normalize_extracted_date(close_match.group(1)) if close_match else None

    return CorporateActionMetadata(
        form_type=canonical_form,
        action_family=family_val,
        filing_stage=stage_val,
        filing_date=filing_date,
        acceptance_datetime=acceptance_datetime,
        valid_from=valid_from_iso,
        known_at=known_at_iso,
        mentions_tsa=bool(_TSA_MENTION_RE.search(text)),
        mentions_antitrust_divestiture=bool(_ANTITRUST_DIVESTITURE_RE.search(text)),
        stated_target_close_date=stated_close,
    )


__all__ = [
    "CorporateActionFamily",
    "CorporateActionMetadata",
    "classify_corporate_action_form",
    "classify_exhibit_2_attachment",
    "extract_exhibit_2_operational_clauses",
    "extract_corporate_action_sections",
    "extract_corporate_action_metadata",
]
