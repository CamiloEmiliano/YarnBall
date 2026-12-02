"""Zone B Offline SEC Exhibit Filters & Domain Filing Bundle Extractors (ADR-00053 Stage 5a-sec-3).

Retains strictly YarnBall's offline Zone B analytical filtering and filing bundle extraction:
- Supply-chain Exhibit 10 allowlist/stoplist gating (`classify_exhibit_10_attachment`)
- 50k operational contract clause windowing (`extract_operational_contract_clauses`)
- Offline filing-object bundle extractors (`ZoneBSecFilingExtractor`)
- Offline diode adapter (`StagedSecDiodeClient`) rejecting any outbound EDGAR network calls

Strictly air-gapped Zone B module: zero outbound HTTP and zero external EDGAR client imports.
"""

from __future__ import annotations

import logging
from pathlib import Path
import re
from typing import Any, Dict, List, NoReturn, Optional, Sequence, Tuple, Union

from .canon import (
    SECFormType,
    SECGraphLayer,
    get_corporate_action_harvest_forms,
    get_form_spec,
    get_governance_distress_harvest_forms,
    normalize_form_type,
)
from .corporate_actions import (
    classify_exhibit_2_attachment,
    extract_corporate_action_metadata,
    extract_corporate_action_sections,
    extract_exhibit_2_operational_clauses,
)
from .diode_reader import ZoneBSecFiling, load_staged_sec_filings
from .disruption_gating import DEFAULT_MAX_FILING_CHARS
from .foreign import filter_english_operational_text, sanitize_sec_6k_text
from .governance_distress import (
    classify_exhibit_95_attachment,
    classify_exhibit_96_attachment,
    extract_def14a_governance_sections,
    extract_exhibit_96_operational_clauses,
    extract_form_sd_summary,
    parse_exhibit_95_mine_safety,
    parse_form_25_delisting,
    parse_nt_late_filing,
)

logger = logging.getLogger("ingestion.sec.exhibit_filters")

# Default S&P 500 benchmark seed tickers for testing and focused graph construction
DEFAULT_SP500_BENCHMARK = [
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA", "BRK.B", "UNH", "JNJ",
    "JPM", "V", "PG", "MA", "HD", "CVX", "MRK", "ABBV", "PEP", "KO",
    "BAC", "COST", "AVGO", "TMO", "CSCO", "MCD", "WMT", "ABT", "ACN", "DIS",
    "LIN", "ADBE", "NFLX", "TXN", "PM", "AMD", "QCOM", "VZ", "CRM", "NKE",
    "INTC", "BMY", "WFC", "COP", "RTX", "HON", "IBM", "AMGN", "GE", "CAT",
]

# ==============================================================================
# Operational Exhibit 10 Classification & Clause Windowing (ADR-00048)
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

_EXHIBIT_10_TYPE_RE = re.compile(r"^EX[- \t]?10(?:\.(\d+))?\b", re.IGNORECASE)
_EXHIBIT_10_DESC_RE = re.compile(r"\bexhibit\s*10(?:\.(\d+))?\b", re.IGNORECASE)

_EX10_EXCLUSION_STOPLIST_RE = re.compile(
    r"(?:"
    r"\bemployment\b|"
    r"\bseverance\b|"
    r"\bchange[\s-]+in[\s-]+control\b|"
    r"\bincentive\s+plan\b|"
    r"\bequity\s+(?:incentive\s+)?plan\b|"
    r"\bstock\s+option\b|"
    r"\brestricted\s+stock\b|"
    r"\brsus?\b|"
    r"\bpsus?\b|"
    r"\bbonus\s+plan\b|"
    r"\bdeferred\s+compensation\b|"
    r"\bdirector\s+compensation\b|"
    r"\bexecutive\s+compensation\b|"
    r"\bnon-employee\s+director\b|"
    r"\bindemnification\b|"
    r"\bretirement\b|"
    r"\bpension\b|"
    r"\bcredit\s+agreement\b|"
    r"\bloan\s+agreement\b|"
    r"\bpromissory\s+note\b|"
    r"\bindenture\b|"
    r"\bunderwriting\b|"
    r"\bregistration\s+rights\b|"
    r"\bvoting\s+agreement\b|"
    r"\bstockholders?\s+agreement\b|"
    r"\bshareholders?\s+agreement\b|"
    r"\bshare\s+repurchase\b|"
    r"\bstock\s+purchase\s+plan\b|"
    r"\b(?:share|stock|note|securities)\s+purchase\s+agreement\b|"
    r"\boffer\s+letter\b"
    r")",
    re.IGNORECASE,
)

_EX10_OPERATIONAL_ALLOWLIST: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    (
        "SUPPLY_MANUFACTURING",
        re.compile(
            r"\b(?:supply|manufacturing|foundry|wafer|contract\s+manufacturing|procurement|capacity\s+reservation|fabrication)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "PHARMA_LICENSING_CDMO",
        re.compile(
            r"\b(?:cdmo|collaboration|co-?development|licens(?:e|ing)|clinical\s+supply|commercial\s+supply)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "ENERGY_PIPELINE_PPA",
        re.compile(
            r"\b(?:off[-\s]?take|power\s+purchase|ppa|pipeline|gathering|terminal|lng|interconnection|transmission)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "COMMERCIAL_DISTRIBUTION_PBM",
        re.compile(
            r"\b(?:distribution|pharmacy\s+benefit|pbm|co[-\s]?brand(?:ed)?|purchase\s+agreement)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "CLOUD_INFRA_LOGISTICS",
        re.compile(
            r"\b(?:cloud\s+services?|data\s+center|colocation|hosting|logistics|freight|charter|transportation)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "TSA_JOINT_VENTURE",
        re.compile(
            r"\b(?:transition\s+services|tsa|joint\s+venture|strategic\s+alliance)\b",
            re.IGNORECASE,
        ),
    ),
)

_EX10_BODY_SECTION_START_RE = re.compile(
    r"^\s*(?:(?:ARTICLE|SECTION)\s+[IVX0-9]+|\d+\.\s+[A-Z][A-Z0-9\s,&/-]{2,})",
    re.IGNORECASE,
)
_EX10_SIGNATURE_TAIL_RE = re.compile(
    r"(?:\n|^)\s*(?:IN\s+WITNESS\s+WHEREOF\b|SIGNATURES?\s*$)",
    re.IGNORECASE | re.MULTILINE,
)
_EX10_BOILERPLATE_HEADING_RE = re.compile(
    r"^\s*(?:(?:ARTICLE|SECTION)\s+[IVX0-9]+[.\s:\-–—]+|\d+\.\s+)"
    r"(?:DEFINITIONS?|NOTICES?|MISCELLANEOUS|COUNTERPARTS|SEVERABILITY|ENTIRE\s+AGREEMENT|"
    r"GOVERNING\s+LAW|HEADINGS|WAIVER|FURTHER\s+ASSURANCES|INTERPRETATION|ASSIGNMENT\s+AND\s+NOTICES)\b",
    re.IGNORECASE,
)
_EX10_OPERATIONAL_CLAUSE_RE = re.compile(
    r"(?:"
    r"\bexclusiv\w*\b|"
    r"\bsole[-\s]+source\b|"
    r"\bsingle[-\s]+source\b|"
    r"\bminimum\b|"
    r"\btake[-\s]+or[-\s]+pay\b|"
    r"\bcapacity\b|"
    r"\binventory\b|"
    r"\bsafety\s+stock\b|"
    r"\bbuffer\b|"
    r"\blead\s+time\b|"
    r"\bdelivery\b|"
    r"\bforce\s+majeure\b|"
    r"\btermination\b|"
    r"\broyalt(?:y|ies)\b|"
    r"\bfacilit(?:y|ies)\b|"
    r"\bplant\b|"
    r"\bfab\b|"
    r"\bwafers?\b|"
    r"\bsupply\b|"
    r"\bvolume\b|"
    r"\boff[-\s]?take\b|"
    r"\btransition\s+services?\b"
    r")",
    re.IGNORECASE,
)
_EX10_STRONG_QUANT_CUE_RE = re.compile(
    r"(?:\bsole[-\s]+source\b|\bexclusiv\w*\b|\bsafety\s+stock\b|\btake[-\s]+or[-\s]+pay\b|\blead\s+time\b|\bdays?\s+of\s+(?:inventory|buffer|supply)\b)",
    re.IGNORECASE,
)


def classify_exhibit_10_attachment(
    doc_type: str,
    description: str,
    document_name: str = "",
) -> Optional[str]:
    """Deterministically gate Exhibit 10 attachments before text extraction (ADR-00048).

    Returns the matched operational contract category string if the attachment is an
    operational material contract (supply, CDMO, off-take/PPA, PBM, logistics, TSA/JV),
    or None if it is non-EX-10, binary/XBRL, or rejected by the compensation/debt stoplist.
    """
    dt = (doc_type or "").strip().upper()
    desc = (description or "").strip()
    dname = (document_name or "").strip().lower()

    if dt and _EXCLUDED_EXHIBIT_TYPES_RE.match(dt):
        return None
    if dname and dname.endswith(_EXCLUDED_EXHIBIT_EXTS):
        return None

    is_ex10 = bool(_EXHIBIT_10_TYPE_RE.match(dt)) if dt else bool(_EXHIBIT_10_DESC_RE.search(desc))
    if not is_ex10:
        return None

    haystack = f"{desc} {dname}".strip()
    if not haystack:
        return None
    if _EX10_EXCLUSION_STOPLIST_RE.search(haystack):
        return None

    for category, pattern in _EX10_OPERATIONAL_ALLOWLIST:
        if pattern.search(haystack):
            return category
    return None


def extract_operational_contract_clauses(
    raw_text: str,
    *,
    max_chars: int = DEFAULT_MAX_FILING_CHARS,
    preamble_chars: int = 4_000,
) -> str:
    """Preserve contract preamble/recitals + operational supply/termination clauses under `max_chars` (ADR-00048)."""
    if not raw_text:
        return ""
    cleaned = raw_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        return ""

    # Strip trailing signature block when it occurs past the contract opening
    sig_match = _EX10_SIGNATURE_TAIL_RE.search(cleaned)
    if sig_match is not None and sig_match.start() >= 200:
        cleaned = cleaned[: sig_match.start()].rstrip()

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n+", cleaned) if p.strip()]
    if not paragraphs:
        return cleaned[:max_chars] if max_chars > 0 else cleaned

    kept_preamble: List[str] = []
    preamble_len = 0
    body_start_idx = 0

    for idx, para in enumerate(paragraphs):
        if idx > 0 and _EX10_BODY_SECTION_START_RE.match(para):
            body_start_idx = idx
            break
        if preamble_len > 0 and preamble_len + len(para) + 2 > preamble_chars:
            body_start_idx = idx
            break
        kept_preamble.append(para[:preamble_chars] if preamble_len == 0 and len(para) > preamble_chars else para)
        preamble_len += len(kept_preamble[-1]) + 2
        body_start_idx = idx + 1

    kept_body: List[str] = []
    for para in paragraphs[body_start_idx:]:
        if _EX10_BOILERPLATE_HEADING_RE.match(para) and not _EX10_STRONG_QUANT_CUE_RE.search(para):
            continue
        if _EX10_OPERATIONAL_CLAUSE_RE.search(para):
            kept_body.append(para)

    combined = "\n\n".join([*kept_preamble, *kept_body]).strip()
    if not combined:
        combined = cleaned
    if max_chars > 0 and len(combined) > max_chars:
        combined = combined[:max_chars].rstrip()
    return combined

class ZoneBSecFilingExtractor:
    """Pure offline Zone B SEC filing section, exhibit, and bundle extractor (zero network calls)."""

    _EXCLUDED_EXHIBIT_TYPES_RE = _EXCLUDED_EXHIBIT_TYPES_RE
    _EXCLUDED_EXHIBIT_EXTS = _EXCLUDED_EXHIBIT_EXTS
    _EXHIBIT_8_TYPE_RE = re.compile(r"^EX[- \t]?8(?:\.(\d+))?\b", re.IGNORECASE)
    _EXHIBIT_8_DESC_RE = re.compile(r"\bexhibit\s*8(?:\.(\d+))?\b", re.IGNORECASE)
    _EXHIBIT_99_TYPE_RE = re.compile(r"^EX[- \t]?99(?:\.(\d+))?\b", re.IGNORECASE)
    _EXHIBIT_99_DESC_RE = re.compile(r"\bexhibit\s*99(?:\.(\d+))?\b", re.IGNORECASE)
    _FORM_20F_SECTION_BOUNDARY_RE = re.compile(
        r"(?:\n|^)\s*(ITEM\s+(?:3\.?D|4A?|5|6|7|8)\b[^\n]*)",
        re.IGNORECASE,
    )

    @staticmethod
    def _coerce_section_text(value: Any) -> str:
        """Safely coerce a staged filing or exhibit section value into clean text without stringifying mocks."""
        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip()
        text_attr = getattr(value, "text", None)
        if isinstance(text_attr, str):
            return text_attr.strip()
        if callable(text_attr):
            try:
                rendered = text_attr()
                if isinstance(rendered, str):
                    return rendered.strip()
            except Exception:
                return ""
        return ""

    @classmethod
    def _extract_report_item(
        cls,
        report_obj: Any,
        attr_names: Tuple[str, ...],
        item_keys: Tuple[str, ...],
    ) -> str:
        """Extract a single narrative item from a structured report object or section dict."""
        if report_obj is None:
            return ""
        for attr in attr_names:
            try:
                text = cls._coerce_section_text(getattr(report_obj, attr, None))
                if text:
                    return text
            except Exception:
                continue
        if hasattr(report_obj, "__getitem__"):
            for key in item_keys:
                try:
                    text = cls._coerce_section_text(report_obj[key])
                    if text:
                        return text
                except Exception:
                    continue
        return ""

    @staticmethod
    def _extract_acceptance_datetime(filing: Any) -> Optional[str]:
        """Extract EDGAR acceptance_datetime timestamp from a staged filing if present."""
        raw = getattr(filing, "acceptance_datetime", None)
        if raw is None:
            header = getattr(filing, "header", None)
            if header is not None:
                raw = getattr(header, "acceptance_datetime", None)
        if raw is None:
            return None
        if hasattr(raw, "isoformat"):
            iso_val = raw.isoformat()
            if isinstance(iso_val, str) and iso_val.strip():
                return iso_val.strip()
        if isinstance(raw, str):
            text = raw.strip()
            return text or None
        return None

    def extract_10k_sections(
        self,
        filing: Any,
        *,
        include_exhibit_10: bool = False,
        include_exhibit_2: bool = False,
        include_exhibit_95: bool = False,
        include_exhibit_96: bool = False,
    ) -> Dict[str, Any]:
        """Extract structured sections from a staged 10-K or 10-K/A filing (ADR-00046 / ADR-00048 / ADR-00050 / ADR-00051)."""
        raw_form = getattr(filing, "form", None)
        canonical_form = (
            normalize_form_type(raw_form, default=SECFormType.FORM_10K.value)
            if isinstance(raw_form, str)
            else SECFormType.FORM_10K.value
        )
        result: Dict[str, Any] = {
            "accession_number": getattr(filing, "accession_number", getattr(filing, "accession_no", "UNKNOWN")),
            "filing_date": str(getattr(filing, "filing_date", "")),
            "acceptance_datetime": self._extract_acceptance_datetime(filing),
            "report_date": str(getattr(filing, "report_date", "")),
            "form": canonical_form,
            "item_1_business": "",
            "item_1a_risk_factors": "",
            "item_1c_cybersecurity": "",
            "item_2_properties": "",
            "item_3_legal_proceedings": "",
            "item_7_mda": "",
            "subsidiaries": [],
        }

        if not filing:
            if include_exhibit_10:
                result["exhibit_10_contracts"] = []
            if include_exhibit_2:
                result["exhibit_2_plans"] = []
            if include_exhibit_95:
                result["exhibit_95_mine_safety"] = []
            if include_exhibit_96:
                result["exhibit_96_mining_summaries"] = []
            return result

        try:
            tenk = filing.obj() if hasattr(filing, "obj") else None
            if tenk is not None:
                section_map: Tuple[Tuple[str, Tuple[str, ...], Tuple[str, ...]], ...] = (
                    ("item_1_business", ("item_1", "business"), ("Item 1", "Item 1.", "Item 1 - Business")),
                    ("item_1a_risk_factors", ("item_1a", "risk_factors"), ("Item 1A", "Item 1A.", "Item 1A - Risk Factors")),
                    ("item_1c_cybersecurity", ("item_1c", "cybersecurity"), ("Item 1C", "Item 1C.", "Item 1C - Cybersecurity")),
                    ("item_2_properties", ("item_2", "properties"), ("Item 2", "Item 2.", "Item 2 - Properties")),
                    ("item_3_legal_proceedings", ("item_3", "legal_proceedings"), ("Item 3", "Item 3.", "Item 3 - Legal Proceedings")),
                    ("item_7_mda", ("item_7", "management_discussion"), ("Item 7", "Item 7.", "Item 7 - Management Discussion and Analysis")),
                )
                for result_key, attr_names, item_keys in section_map:
                    result[result_key] = self._extract_report_item(tenk, attr_names, item_keys)

            # Extract Exhibit 21 (Subsidiaries) — captures delayed Exhibit 21 schedules on 10-K/A as well
            result["subsidiaries"] = self.extract_exhibit_21_subsidiaries(filing)

            if include_exhibit_10:
                result["exhibit_10_contracts"] = self.extract_exhibit_10_contracts(filing)
            if include_exhibit_2:
                result["exhibit_2_plans"] = self.extract_exhibit_2_plans(filing)
            if include_exhibit_95:
                result["exhibit_95_mine_safety"] = self.extract_exhibit_95_mine_safety(filing)
            if include_exhibit_96:
                result["exhibit_96_mining_summaries"] = self.extract_exhibit_96_mining_summaries(filing)

        except Exception as e:
            logger.warning(f"Error extracting sections from {canonical_form} filing: {e}")
            if include_exhibit_10 and "exhibit_10_contracts" not in result:
                result["exhibit_10_contracts"] = []
            if include_exhibit_2 and "exhibit_2_plans" not in result:
                result["exhibit_2_plans"] = []
            if include_exhibit_95 and "exhibit_95_mine_safety" not in result:
                result["exhibit_95_mine_safety"] = []
            if include_exhibit_96 and "exhibit_96_mining_summaries" not in result:
                result["exhibit_96_mining_summaries"] = []

        return result

    def extract_exhibit_21_subsidiaries(self, filing: Any) -> List[Dict[str, str]]:
        """Find and parse Exhibit 21 attachments from filing."""
        subsidiaries: List[Dict[str, str]] = []
        if not filing:
            return subsidiaries

        try:
            attachments = getattr(filing, "attachments", None)
            if attachments:
                for att in attachments:
                    desc = str(getattr(att, "description", "")).lower()
                    doc_type = str(getattr(att, "document_type", "")).upper()
                    if "EX-21" in doc_type or "exhibit 21" in desc or "subsidiaries" in desc:
                        content = self._coerce_section_text(att)
                        if content:
                            subsidiaries.extend(self._parse_subsidiaries_text(content))
        except Exception as e:
            logger.debug(f"Exhibit 21 extraction error: {e}")

        return subsidiaries

    def _parse_subsidiaries_text(self, text: str) -> List[Dict[str, str]]:
        """Parse raw text/HTML table of subsidiaries into names and jurisdictions."""
        results = []
        boilerplate_pattern = re.compile(
            r"(exhibit\s*21|subsidiaries\s+of|following\s+is\s+a\s+list|omitting\s+subsidiaries|"
            r"considered\s+in\s+the\s+aggregate|significant\s+subsidiary|jurisdiction\s+of|"
            r"state\s+or\s+other|percent\s+owned|all\s+100%|item\s+\d+|table\s+of\s+contents|"
            r"^\s*owned\)?\s*$)",
            re.IGNORECASE,
        )

        lines = [line.strip() for line in text.split("\n") if line.strip()]
        for line in lines:
            # Skip boilerplate and header rows
            if boilerplate_pattern.search(line):
                continue
            if re.search(r"\b(name|state|jurisdiction|country|incorporation|subsidiary)\b", line, re.I) and len(line) < 60:
                continue

            # Split by tabs or 2+ spaces
            parts = re.split(r"\t+|\s{2,}", line)
            if len(parts) >= 2:
                name = parts[0].strip(" -:;,")
                jurisdiction = parts[1].strip(" -:;,")
                if len(name) >= 3 and len(name) < 120 and not boilerplate_pattern.search(name):
                    results.append({"name": name, "jurisdiction": jurisdiction or "Unknown"})
            elif len(parts) == 1:
                name = parts[0].strip(" -:;,")
                if len(name) >= 4 and len(name) < 100 and " " in name and not boilerplate_pattern.search(name):
                    results.append({"name": name, "jurisdiction": "Unknown"})
        return results

    def extract_exhibit_8_subsidiaries(self, filing: Any) -> List[Dict[str, str]]:
        """Find and parse Form 20-F / F-1 Exhibit 8 significant subsidiaries attachments (ADR-00049)."""
        subsidiaries: List[Dict[str, str]] = []
        if not filing:
            return subsidiaries

        try:
            attachments = getattr(filing, "attachments", None)
            if not attachments:
                return subsidiaries
            for att in attachments:
                raw_type = getattr(att, "document_type", "")
                doc_type = raw_type.strip().upper() if isinstance(raw_type, str) else ""
                raw_desc = getattr(att, "description", "")
                desc = raw_desc.strip() if isinstance(raw_desc, str) else ""
                raw_doc = getattr(att, "document", "")
                doc_name = raw_doc.strip().lower() if isinstance(raw_doc, str) else ""

                if doc_type and self._EXCLUDED_EXHIBIT_TYPES_RE.match(doc_type):
                    continue
                if doc_name and doc_name.endswith(self._EXCLUDED_EXHIBIT_EXTS):
                    continue

                is_ex8 = bool(self._EXHIBIT_8_TYPE_RE.match(doc_type)) if doc_type else False
                if not is_ex8 and not doc_type:
                    is_ex8 = bool(self._EXHIBIT_8_DESC_RE.search(desc) or "significant subsidiaries" in desc.lower())
                elif not is_ex8 and doc_type.startswith("EX-8"):
                    is_ex8 = bool(self._EXHIBIT_8_TYPE_RE.match(doc_type))
                if not is_ex8:
                    continue

                content = self._coerce_section_text(att)
                if content:
                    subsidiaries.extend(self._parse_subsidiaries_text(content))
        except Exception as e:
            logger.debug(f"Exhibit 8 extraction error: {e}")

        return subsidiaries

    def _regex_extract_20f_sections(cls, raw_text: str) -> Dict[str, str]:
        """Fallback splitter extracting Item 3.D, Item 4, and Item 5 from plain Form 20-F text."""
        extracted = {
            "item_3d_risk_factors": "",
            "item_4_company_info": "",
            "item_5_operating_review": "",
        }
        if not raw_text:
            return extracted

        matches = list(cls._FORM_20F_SECTION_BOUNDARY_RE.finditer(raw_text))
        for idx, match in enumerate(matches):
            heading = match.group(1).strip().upper()
            end_pos = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw_text)
            body = raw_text[match.end() : end_pos].strip()
            if not body:
                continue
            if re.match(r"ITEM\s+3\.?D\b", heading) and not extracted["item_3d_risk_factors"]:
                extracted["item_3d_risk_factors"] = body
            elif re.match(r"ITEM\s+4\b(?!A\b)", heading) and not extracted["item_4_company_info"]:
                extracted["item_4_company_info"] = body
            elif re.match(r"ITEM\s+5\b", heading) and not extracted["item_5_operating_review"]:
                extracted["item_5_operating_review"] = body
        return extracted

    def extract_20f_sections(
        self,
        filing: Any,
        *,
        include_exhibit_10: bool = False,
        max_fallback_chars: int = DEFAULT_MAX_FILING_CHARS,
    ) -> Dict[str, Any]:
        """Extract Form 20-F / 20-F/A narrative sections (Items 3.D, 4, 5) and Exhibit 8 subsidiaries (ADR-00049)."""
        raw_form = getattr(filing, "form", None)
        canonical_form = (
            normalize_form_type(raw_form, default=SECFormType.FORM_20F.value)
            if isinstance(raw_form, str)
            else SECFormType.FORM_20F.value
        )
        result: Dict[str, Any] = {
            "accession_number": getattr(filing, "accession_number", getattr(filing, "accession_no", "UNKNOWN")),
            "filing_date": str(getattr(filing, "filing_date", "")),
            "acceptance_datetime": self._extract_acceptance_datetime(filing),
            "report_date": str(getattr(filing, "report_date", "")),
            "form": canonical_form,
            "item_3d_risk_factors": "",
            "item_4_company_info": "",
            "item_5_operating_review": "",
            "subsidiaries": [],
        }
        if not filing:
            if include_exhibit_10:
                result["exhibit_10_contracts"] = []
            return result

        try:
            report_obj = filing.obj() if hasattr(filing, "obj") else None
            if report_obj is not None:
                section_map: Tuple[Tuple[str, Tuple[str, ...], Tuple[str, ...]], ...] = (
                    ("item_3d_risk_factors", ("item_3d", "risk_factors"), ("Item 3.D", "Item 3D", "Item 3.D - Risk Factors (20-F)")),
                    ("item_4_company_info", ("item_4", "company_info", "business"), ("Item 4", "Item 4.", "Item 4 - Information on the Company (20-F)")),
                    ("item_5_operating_review", ("item_5", "operating_review", "management_discussion"), ("Item 5", "Item 5.", "Item 5 - Operating and Financial Review (20-F)")),
                )
                for result_key, attr_names, item_keys in section_map:
                    result[result_key] = self._extract_report_item(report_obj, attr_names, item_keys)

            if not any(result[k] for k in ("item_3d_risk_factors", "item_4_company_info", "item_5_operating_review")):
                raw_text = self._coerce_section_text(filing)
                if raw_text:
                    regex_secs = self._regex_extract_20f_sections(raw_text)
                    for key, val in regex_secs.items():
                        if val:
                            result[key] = val[:max_fallback_chars] if max_fallback_chars > 0 else val

            result["subsidiaries"] = self.extract_exhibit_8_subsidiaries(filing)
            if include_exhibit_10:
                result["exhibit_10_contracts"] = self.extract_exhibit_10_contracts(filing)
        except Exception as e:
            logger.warning(f"Error extracting sections from {canonical_form} filing: {e}")
            if include_exhibit_10 and "exhibit_10_contracts" not in result:
                result["exhibit_10_contracts"] = []

        return result

    def extract_40f_sections(
        self,
        filing: Any,
        *,
        max_chars: int = DEFAULT_MAX_FILING_CHARS,
    ) -> Dict[str, Any]:
        """Extract Canadian MJDS Form 40-F Annual Information Form (AIF) & MD&A exhibits (ADR-00049)."""
        raw_form = getattr(filing, "form", None)
        canonical_form = (
            normalize_form_type(raw_form, default=SECFormType.FORM_40F.value)
            if isinstance(raw_form, str)
            else SECFormType.FORM_40F.value
        )
        result: Dict[str, Any] = {
            "accession_number": getattr(filing, "accession_number", getattr(filing, "accession_no", "UNKNOWN")),
            "filing_date": str(getattr(filing, "filing_date", "")),
            "acceptance_datetime": self._extract_acceptance_datetime(filing),
            "report_date": str(getattr(filing, "report_date", "")),
            "form": canonical_form,
            "annual_information_form": "",
            "exhibits": {},
            "text": "",
        }
        if not filing:
            return result

        try:
            exhibits_raw = self.extract_exhibit_99_attachments(filing, max_chars=max_chars)
            filtered_exhibits: Dict[str, str] = {}
            for key, ex_text in exhibits_raw.items():
                en_text, lang_rep = filter_english_operational_text(ex_text)
                if en_text and lang_rep.is_usable_english:
                    filtered_exhibits[key] = en_text[:max_chars] if max_chars > 0 else en_text
            result["exhibits"] = filtered_exhibits

            if filtered_exhibits:
                aif_text = "\n\n".join(
                    f"[{key}]\n{body}" for key, body in filtered_exhibits.items()
                )
                result["annual_information_form"] = aif_text[:max_chars] if max_chars > 0 else aif_text
                result["text"] = result["annual_information_form"]
            else:
                raw_primary = self._coerce_section_text(filing)
                en_primary, _ = filter_english_operational_text(raw_primary)
                bounded = (en_primary or raw_primary)[:max_chars] if max_chars > 0 else (en_primary or raw_primary)
                result["annual_information_form"] = bounded
                result["text"] = bounded
        except Exception as e:
            logger.warning(f"Error extracting sections from {canonical_form} filing: {e}")

        return result

    def extract_exhibit_10_contracts(
        self,
        filing: Any,
        *,
        max_contracts: int = 5,
        max_chars: int = DEFAULT_MAX_FILING_CHARS,
    ) -> List[Dict[str, Any]]:
        """Pre-filter and clause-window operational Exhibit 10 material contracts (ADR-00048)."""
        contracts: List[Dict[str, Any]] = []
        if not filing or max_contracts <= 0:
            return contracts

        try:
            attachments = getattr(filing, "attachments", None)
            if not attachments:
                return contracts
            for att in attachments:
                raw_type = getattr(att, "document_type", "")
                doc_type = raw_type.strip().upper() if isinstance(raw_type, str) else ""
                raw_desc = getattr(att, "description", "")
                desc = raw_desc.strip() if isinstance(raw_desc, str) else ""
                raw_doc = getattr(att, "document", "")
                doc_name = raw_doc.strip() if isinstance(raw_doc, str) else ""

                # Pre-fetch classification gate: reject comp/debt/non-EX-10 BEFORE reading text
                category = classify_exhibit_10_attachment(doc_type, desc, doc_name)
                if category is None:
                    continue

                raw_text = self._coerce_section_text(att)
                if not raw_text:
                    continue

                filtered_text = extract_operational_contract_clauses(raw_text, max_chars=max_chars)
                if not filtered_text:
                    continue

                type_match = _EXHIBIT_10_TYPE_RE.match(doc_type) if doc_type else None
                desc_match = _EXHIBIT_10_DESC_RE.search(desc) if desc else None
                if type_match:
                    suffix = type_match.group(1)
                    exhibit_key = f"EX-10.{suffix}" if suffix else "EX-10"
                elif desc_match:
                    suffix = desc_match.group(1)
                    exhibit_key = f"EX-10.{suffix}" if suffix else "EX-10"
                else:
                    exhibit_key = "EX-10"

                contracts.append(
                    {
                        "exhibit_key": exhibit_key,
                        "description": desc,
                        "matched_category": category,
                        "text": filtered_text,
                        "raw_char_count": len(raw_text),
                        "filtered_char_count": len(filtered_text),
                    }
                )
                if len(contracts) >= max_contracts:
                    break
        except Exception as e:
            logger.debug(f"Exhibit 10 extraction error: {e}")

        return contracts

    def extract_exhibit_2_plans(
        self,
        filing: Any,
        *,
        max_plans: int = 3,
        max_chars: int = DEFAULT_MAX_FILING_CHARS,
    ) -> List[Dict[str, Any]]:
        """Pre-filter and clause-window Exhibit 2 merger/divestiture/separation plans (ADR-00050)."""
        plans: List[Dict[str, Any]] = []
        if not filing or max_plans <= 0:
            return plans

        ex2_type_re = re.compile(r"^EX[- \t]?2(?:\.(\d+))?(?![0-9A-Za-z])", re.IGNORECASE)
        ex2_desc_re = re.compile(r"\bexhibit\s*2(?:\.(\d+))?(?![0-9A-Za-z])", re.IGNORECASE)

        try:
            attachments = getattr(filing, "attachments", None)
            if not attachments:
                return plans
            for att in attachments:
                raw_type = getattr(att, "document_type", "")
                doc_type = raw_type.strip().upper() if isinstance(raw_type, str) else ""
                raw_desc = getattr(att, "description", "")
                desc = raw_desc.strip() if isinstance(raw_desc, str) else ""
                raw_doc = getattr(att, "document", "")
                doc_name = raw_doc.strip() if isinstance(raw_doc, str) else ""

                category = classify_exhibit_2_attachment(doc_type, desc, doc_name)
                if category is None:
                    continue

                raw_text = self._coerce_section_text(att)
                if not raw_text:
                    continue

                filtered_text = extract_exhibit_2_operational_clauses(raw_text, max_chars=max_chars)
                if not filtered_text:
                    continue

                type_match = ex2_type_re.match(doc_type) if doc_type else None
                desc_match = ex2_desc_re.search(desc) if desc else None
                if type_match:
                    suffix = type_match.group(1)
                    exhibit_key = f"EX-2.{suffix}" if suffix else "EX-2"
                elif desc_match:
                    suffix = desc_match.group(1)
                    exhibit_key = f"EX-2.{suffix}" if suffix else "EX-2"
                else:
                    exhibit_key = "EX-2"

                plans.append(
                    {
                        "exhibit_key": exhibit_key,
                        "description": desc,
                        "matched_category": category,
                        "text": filtered_text,
                        "raw_char_count": len(raw_text),
                        "filtered_char_count": len(filtered_text),
                    }
                )
                if len(plans) >= max_plans:
                    break
        except Exception as e:
            logger.debug(f"Exhibit 2 extraction error: {e}")

        return plans

    def extract_corporate_action_bundle(
        self,
        filing: Any,
        *,
        include_exhibit_2: bool = True,
        include_exhibit_10: bool = False,
        include_subsidiaries: bool = True,
        max_chars: int = DEFAULT_MAX_FILING_CHARS,
    ) -> Dict[str, Any]:
        """Extract sliced narrative, structural metadata, exhibits, and subsidiaries for a corporate-action filing."""
        raw_form = getattr(filing, "form", None)
        canonical_form = (
            normalize_form_type(raw_form, default=SECFormType.FORM_S1.value)
            if isinstance(raw_form, str)
            else SECFormType.FORM_S1.value
        )
        filing_date_str = str(getattr(filing, "filing_date", ""))
        acceptance_dt_str = self._extract_acceptance_datetime(filing)
        result: Dict[str, Any] = {
            "accession_number": getattr(filing, "accession_number", getattr(filing, "accession_no", "UNKNOWN")),
            "filing_date": filing_date_str,
            "acceptance_datetime": acceptance_dt_str,
            "report_date": str(getattr(filing, "report_date", "")),
            "form": canonical_form,
            "sections": {},
            "metadata": {},
            "exhibits": {},
            "subsidiaries": [],
            "exhibit_2_plans": [],
            "exhibit_10_contracts": [],
        }
        if not filing:
            return result

        try:
            raw_text = self._coerce_section_text(filing)
            exhibits: Dict[str, str] = {}
            if canonical_form == SECFormType.FORM_10.value:
                exhibits = self.extract_exhibit_99_attachments(filing, max_chars=max_chars)
                result["exhibits"] = exhibits
                if "EX-99.1" in exhibits:
                    result["exhibit_99_1"] = exhibits["EX-99.1"]
                elif exhibits:
                    result["exhibit_99_1"] = next(iter(exhibits.values()))

            combined_for_slicing = raw_text
            if canonical_form == SECFormType.FORM_10.value and result.get("exhibit_99_1"):
                combined_for_slicing = (
                    f"{raw_text}\n\n{result['exhibit_99_1']}".strip()
                    if raw_text
                    else str(result["exhibit_99_1"])
                )

            result["sections"] = extract_corporate_action_sections(
                combined_for_slicing,
                canonical_form,
                max_chars=max_chars,
            )
            meta = extract_corporate_action_metadata(
                combined_for_slicing,
                canonical_form,
                filing_date=filing_date_str or None,
                acceptance_datetime=acceptance_dt_str,
            )
            result["metadata"] = meta.to_dict()

            if include_subsidiaries:
                if canonical_form == SECFormType.FORM_S1.value:
                    result["subsidiaries"] = self.extract_exhibit_21_subsidiaries(filing)
                elif canonical_form == SECFormType.FORM_F1.value:
                    result["subsidiaries"] = self.extract_exhibit_8_subsidiaries(filing)

            if include_exhibit_2:
                result["exhibit_2_plans"] = self.extract_exhibit_2_plans(filing, max_chars=max_chars)
            if include_exhibit_10:
                result["exhibit_10_contracts"] = self.extract_exhibit_10_contracts(
                    filing,
                    max_chars=max_chars,
                )
        except Exception as e:
            logger.warning(f"Error extracting corporate action bundle for {canonical_form}: {e}")

        return result

    def extract_exhibit_95_mine_safety(self, filing: Any) -> List[Dict[str, Any]]:
        """Extract and parse Exhibit 95 Dodd-Frank Section 1503 mine-safety disclosures (ADR-00051)."""
        results: List[Dict[str, Any]] = []
        if not filing:
            return results

        ex95_type_re = re.compile(r"^EX[- \t]?95(?:\.(\d+))?(?![0-9A-Za-z])", re.IGNORECASE)
        ex95_desc_re = re.compile(r"\bexhibit\s*95(?:\.(\d+))?(?![0-9A-Za-z])", re.IGNORECASE)

        try:
            attachments = getattr(filing, "attachments", None)
            if not attachments:
                return results
            for att in attachments:
                raw_type = getattr(att, "document_type", "")
                doc_type = raw_type.strip().upper() if isinstance(raw_type, str) else ""
                raw_desc = getattr(att, "description", "")
                desc = raw_desc.strip() if isinstance(raw_desc, str) else ""
                raw_doc = getattr(att, "document", "")
                doc_name = raw_doc.strip() if isinstance(raw_doc, str) else ""

                category = classify_exhibit_95_attachment(doc_type, desc, doc_name)
                if category is None:
                    continue

                raw_text = self._coerce_section_text(att)
                if not raw_text:
                    continue

                records = [r.to_dict() for r in parse_exhibit_95_mine_safety(raw_text)]
                type_match = ex95_type_re.match(doc_type) if doc_type else None
                desc_match = ex95_desc_re.search(desc) if desc else None
                if type_match:
                    suffix = type_match.group(1)
                    exhibit_key = f"EX-95.{suffix}" if suffix else "EX-95"
                elif desc_match:
                    suffix = desc_match.group(1)
                    exhibit_key = f"EX-95.{suffix}" if suffix else "EX-95"
                else:
                    exhibit_key = "EX-95"

                results.append(
                    {
                        "exhibit_key": exhibit_key,
                        "description": desc,
                        "matched_category": category,
                        "records": records,
                        "has_imminent_danger_or_closure": any(
                            r.get("has_imminent_danger_or_closure") for r in records
                        ),
                        "text": raw_text[:DEFAULT_MAX_FILING_CHARS],
                    }
                )
        except Exception as e:
            logger.debug(f"Exhibit 95 extraction error: {e}")

        return results

    def extract_exhibit_96_mining_summaries(
        self,
        filing: Any,
        *,
        max_reports: int = 3,
        max_chars: int = DEFAULT_MAX_FILING_CHARS,
    ) -> List[Dict[str, Any]]:
        """Pre-filter and clause-window Exhibit 96 mining technical report summaries (ADR-00051)."""
        reports: List[Dict[str, Any]] = []
        if not filing or max_reports <= 0:
            return reports

        ex96_type_re = re.compile(r"^EX[- \t]?96(?:\.(\d+))?(?![0-9A-Za-z])", re.IGNORECASE)
        ex96_desc_re = re.compile(r"\bexhibit\s*96(?:\.(\d+))?(?![0-9A-Za-z])", re.IGNORECASE)

        try:
            attachments = getattr(filing, "attachments", None)
            if not attachments:
                return reports
            for att in attachments:
                raw_type = getattr(att, "document_type", "")
                doc_type = raw_type.strip().upper() if isinstance(raw_type, str) else ""
                raw_desc = getattr(att, "description", "")
                desc = raw_desc.strip() if isinstance(raw_desc, str) else ""
                raw_doc = getattr(att, "document", "")
                doc_name = raw_doc.strip() if isinstance(raw_doc, str) else ""

                category = classify_exhibit_96_attachment(doc_type, desc, doc_name)
                if category is None:
                    continue

                raw_text = self._coerce_section_text(att)
                if not raw_text:
                    continue

                filtered_text = extract_exhibit_96_operational_clauses(raw_text, max_chars=max_chars)
                if not filtered_text:
                    continue

                type_match = ex96_type_re.match(doc_type) if doc_type else None
                desc_match = ex96_desc_re.search(desc) if desc else None
                if type_match:
                    suffix = type_match.group(1)
                    exhibit_key = f"EX-96.{suffix}" if suffix else "EX-96"
                elif desc_match:
                    suffix = desc_match.group(1)
                    exhibit_key = f"EX-96.{suffix}" if suffix else "EX-96"
                else:
                    exhibit_key = "EX-96"

                reports.append(
                    {
                        "exhibit_key": exhibit_key,
                        "description": desc,
                        "matched_category": category,
                        "text": filtered_text,
                        "raw_char_count": len(raw_text),
                        "filtered_char_count": len(filtered_text),
                    }
                )
                if len(reports) >= max_reports:
                    break
        except Exception as e:
            logger.debug(f"Exhibit 96 extraction error: {e}")

        return reports

    def extract_governance_distress_bundle(
        self,
        filing: Any,
        *,
        max_chars: int = DEFAULT_MAX_FILING_CHARS,
    ) -> Dict[str, Any]:
        """Extract layer-isolated DEF 14A, Form SD, NT 10-K/Q, or Form 25 delisting bundles."""
        raw_form = getattr(filing, "form", None)
        canonical_form = (
            normalize_form_type(raw_form, default=SECFormType.FORM_DEF14A.value)
            if isinstance(raw_form, str)
            else SECFormType.FORM_DEF14A.value
        )
        spec = get_form_spec(canonical_form)
        sec_layer = (
            spec.graph_layer.value
            if spec is not None
            else SECGraphLayer.DOMAIN1_OPERATIONAL.value
        )
        filing_date_str = str(getattr(filing, "filing_date", ""))
        acceptance_dt_str = self._extract_acceptance_datetime(filing)

        result: Dict[str, Any] = {
            "accession_number": getattr(filing, "accession_number", getattr(filing, "accession_no", "UNKNOWN")),
            "filing_date": filing_date_str,
            "acceptance_datetime": acceptance_dt_str,
            "report_date": str(getattr(filing, "report_date", "")),
            "form": canonical_form,
            "sec_graph_layer": sec_layer,
            "sections": {},
            "structured_record": {},
        }
        if not filing:
            return result

        try:
            raw_text = self._coerce_section_text(filing)
            if canonical_form == SECFormType.FORM_DEF14A.value:
                result["sections"] = extract_def14a_governance_sections(raw_text, max_chars=max_chars)
            elif canonical_form == SECFormType.FORM_SD.value:
                sd_summary = extract_form_sd_summary(
                    raw_text,
                    filing_date=filing_date_str or None,
                    acceptance_datetime=acceptance_dt_str,
                    max_chars=max_chars,
                )
                result["structured_record"] = sd_summary.to_dict()
                if sd_summary.summary_text:
                    result["sections"] = {"conflict_minerals_summary": sd_summary.summary_text}
            elif canonical_form in (SECFormType.FORM_NT_10K.value, SECFormType.FORM_NT_10Q.value):
                nt_assessment = parse_nt_late_filing(
                    raw_text,
                    canonical_form,
                    filing_date=filing_date_str or None,
                    acceptance_datetime=acceptance_dt_str,
                    max_chars=max_chars,
                )
                result["structured_record"] = nt_assessment.to_dict()
                if nt_assessment.narrative_excerpt:
                    result["sections"] = {"late_filing_narrative": nt_assessment.narrative_excerpt}
            elif canonical_form == SECFormType.FORM_25.value:
                f25_rec = parse_form_25_delisting(
                    raw_text,
                    filing_date=filing_date_str or None,
                    acceptance_datetime=acceptance_dt_str,
                )
                result["structured_record"] = f25_rec.to_dict()
        except Exception as e:
            logger.warning(f"Error extracting Phase 2d bundle for {canonical_form}: {e}")

        return result

    def extract_exhibit_99_attachments(
        self,
        filing: Any,
        *,
        max_chars: int = DEFAULT_MAX_FILING_CHARS,
    ) -> Dict[str, str]:
        """Extract Exhibit 99.x narrative press-release attachments, each bounded independently (ADR-00046)."""
        exhibits: Dict[str, str] = {}
        if not filing:
            return exhibits

        try:
            attachments = getattr(filing, "attachments", None)
            if not attachments:
                return exhibits
            for att in attachments:
                raw_type = getattr(att, "document_type", "")
                doc_type = raw_type.strip().upper() if isinstance(raw_type, str) else ""
                raw_desc = getattr(att, "description", "")
                desc = raw_desc.strip() if isinstance(raw_desc, str) else ""
                raw_doc = getattr(att, "document", "")
                doc_name = raw_doc.strip().lower() if isinstance(raw_doc, str) else ""

                if doc_type and self._EXCLUDED_EXHIBIT_TYPES_RE.match(doc_type):
                    continue
                if doc_name and doc_name.endswith(self._EXCLUDED_EXHIBIT_EXTS):
                    continue

                type_match = self._EXHIBIT_99_TYPE_RE.match(doc_type) if doc_type else None
                desc_match = self._EXHIBIT_99_DESC_RE.search(desc) if desc else None
                is_press_release = not doc_type and "press release" in desc.lower()
                if not type_match and not desc_match and not is_press_release:
                    continue

                if type_match:
                    suffix = type_match.group(1)
                    exhibit_key = f"EX-99.{suffix}" if suffix else "EX-99"
                elif desc_match:
                    suffix = desc_match.group(1)
                    exhibit_key = f"EX-99.{suffix}" if suffix else "EX-99.1"
                else:
                    exhibit_key = "EX-99.1"

                text = self._coerce_section_text(att)
                if not text:
                    continue
                bounded = text[:max_chars] if max_chars > 0 else text
                if exhibit_key in exhibits:
                    suffix_idx = 2
                    while f"{exhibit_key}_{suffix_idx}" in exhibits:
                        suffix_idx += 1
                    exhibit_key = f"{exhibit_key}_{suffix_idx}"
                exhibits[exhibit_key] = bounded
        except Exception as e:
            logger.debug(f"Exhibit 99.x extraction error: {e}")

        return exhibits

    def extract_8k_record(
        self,
        filing: Any,
        *,
        form_type: Optional[str] = None,
        include_exhibit_2: bool = False,
        max_chars: int = DEFAULT_MAX_FILING_CHARS,
    ) -> Dict[str, Any]:
        """Extract a normalized offline Form 8-K or 8-K/A record with EX-99.x and opt-in EX-2 plans."""
        raw_form = getattr(filing, "form", None) or form_type
        canonical_form = (
            normalize_form_type(raw_form, default=SECFormType.FORM_8K.value)
            if isinstance(raw_form, str)
            else SECFormType.FORM_8K.value
        )
        raw_text = self._coerce_section_text(filing)
        bounded_text = raw_text[:max_chars] if max_chars > 0 else raw_text
        raw_items = getattr(filing, "items", None)
        if isinstance(raw_items, (list, tuple)):
            items = [str(item) for item in raw_items if item is not None]
        elif raw_items:
            items = [str(raw_items)]
        else:
            items = []

        exhibits = self.extract_exhibit_99_attachments(filing, max_chars=max_chars)
        exhibit_99_1 = exhibits.get("EX-99.1") or (next(iter(exhibits.values())) if exhibits else "")

        rec: Dict[str, Any] = {
            "accession_number": getattr(filing, "accession_number", getattr(filing, "accession_no", "UNKNOWN")),
            "filing_date": str(getattr(filing, "filing_date", "")),
            "acceptance_datetime": self._extract_acceptance_datetime(filing),
            "form": canonical_form,
            "items": items,
            "text": bounded_text,
            "exhibits": exhibits,
            "exhibit_99_1": exhibit_99_1,
        }
        if include_exhibit_2:
            rec["exhibit_2_plans"] = self.extract_exhibit_2_plans(filing, max_chars=max_chars)
        return rec

    def extract_10q_sections(
        self,
        filing: Any,
        *,
        max_fallback_chars: int = DEFAULT_MAX_FILING_CHARS,
    ) -> Dict[str, Any]:
        """Extract part-qualified narrative sections from a Form 10-Q or 10-Q/A filing (ADR-00046)."""
        raw_form = getattr(filing, "form", None)
        canonical_form = (
            normalize_form_type(raw_form, default=SECFormType.FORM_10Q.value)
            if isinstance(raw_form, str)
            else SECFormType.FORM_10Q.value
        )
        result: Dict[str, Any] = {
            "accession_number": getattr(filing, "accession_number", getattr(filing, "accession_no", "UNKNOWN")),
            "filing_date": str(getattr(filing, "filing_date", "")),
            "acceptance_datetime": self._extract_acceptance_datetime(filing),
            "report_date": str(getattr(filing, "report_date", "")),
            "form": canonical_form,
            "part1_item2_mda": "",
            "part1_item3_market_risk": "",
            "part2_item1_legal_proceedings": "",
            "part2_item1a_risk_factors": "",
            "text": "",
        }
        if not filing:
            return result

        try:
            tenq = filing.obj() if hasattr(filing, "obj") else None
            if tenq is not None:
                # Strictly part-qualified keys so Part I Item 1 (GAAP tables) never collides with Part II Item 1 (Legal)
                section_map: Tuple[Tuple[str, Tuple[str, ...], Tuple[str, ...]], ...] = (
                    ("part1_item2_mda", ("part1_item2", "management_discussion"), ("Part I, Item 2", "part_i_item_2", "Item 7 - Management Discussion and Analysis")),
                    ("part1_item3_market_risk", ("part1_item3",), ("Part I, Item 3", "part_i_item_3", "Item 7A - Quantitative and Qualitative Disclosures")),
                    ("part2_item1_legal_proceedings", ("part2_item1",), ("Part II, Item 1", "part_ii_item_1", "Item 3 - Legal Proceedings")),
                    ("part2_item1a_risk_factors", ("part2_item1a", "risk_factors"), ("Part II, Item 1A", "part_ii_item_1a", "Item 1A - Risk Factors")),
                )
                for result_key, attr_names, item_keys in section_map:
                    result[result_key] = self._extract_report_item(tenq, attr_names, item_keys)
        except Exception as e:
            logger.warning(f"Error extracting sections from {canonical_form} filing: {e}")

        composed_parts: List[str] = []
        labeled_sections: Tuple[Tuple[str, str], ...] = (
            ("part1_item2_mda", "PART I, ITEM 2 - MANAGEMENT'S DISCUSSION AND ANALYSIS"),
            ("part1_item3_market_risk", "PART I, ITEM 3 - QUANTITATIVE AND QUALITATIVE DISCLOSURES ABOUT MARKET RISK"),
            ("part2_item1_legal_proceedings", "PART II, ITEM 1 - LEGAL PROCEEDINGS"),
            ("part2_item1a_risk_factors", "PART II, ITEM 1A - RISK FACTORS"),
        )
        for key, heading in labeled_sections:
            sec_text = result[key]
            if sec_text:
                composed_parts.append(f"{heading}\n\n{sec_text}")

        if composed_parts:
            result["text"] = "\n\n".join(composed_parts)
        else:
            fallback_raw = self._coerce_section_text(filing)
            result["text"] = fallback_raw[:max_fallback_chars] if max_fallback_chars > 0 else fallback_raw

        return result

_OUTBOUND_PROHIBITED_MSG = (
    "Outbound SEC EDGAR fetching is prohibited in Zone B (ADR-00053). "
    "Collect filings in Zone A via standalone `collectors.sec.EdgarClient` and consume "
    "SHA-256-verified drops via `ingestion.sec.diode_reader.load_staged_sec_filings`."
)


class StagedSecDiodeClient(ZoneBSecFilingExtractor):
    """Offline Zone B adapter replacing live `EdgarClient` inside `graphrag_finance` (ADR-00053).

    Inherits all deterministic offline bundle extractors from `ZoneBSecFilingExtractor` and
    loads verified `collectors.sec` drops from `staging_root`, while failing fast on any
    attempt to issue outbound EDGAR network requests from Zone B.
    """

    def __init__(self, staging_root: Optional[Union[str, Path]] = None) -> None:
        self.staging_root: Optional[Path] = Path(staging_root) if staging_root is not None else None

    def load_staged_manifest(
        self,
        manifest_path: Union[str, Path],
        *,
        max_chars: int = DEFAULT_MAX_FILING_CHARS,
    ) -> Tuple[ZoneBSecFiling, ...]:
        """Load, SHA-256-verify, and 50k-window a staged `collectors.sec` manifest drop."""
        return load_staged_sec_filings(
            manifest_path,
            staging_root=self.staging_root,
            max_chars=max_chars,
        )

    def _forbid_outbound(self, method_name: str) -> NoReturn:
        raise RuntimeError(f"{method_name}: {_OUTBOUND_PROHIBITED_MSG}")

    def get_company(self, ticker_or_cik: str) -> Optional[Any]:
        return self._forbid_outbound("get_company")

    def fetch_10k_filings(self, *args: Any, **kwargs: Any) -> List[Any]:
        return self._forbid_outbound("fetch_10k_filings")

    def fetch_latest_10k(self, *args: Any, **kwargs: Any) -> Optional[Any]:
        return self._forbid_outbound("fetch_latest_10k")

    def fetch_10q_filings(self, *args: Any, **kwargs: Any) -> List[Any]:
        return self._forbid_outbound("fetch_10q_filings")

    def fetch_recent_8k(self, *args: Any, **kwargs: Any) -> List[Dict[str, Any]]:
        return self._forbid_outbound("fetch_recent_8k")

    def fetch_20f_filings(self, *args: Any, **kwargs: Any) -> List[Any]:
        return self._forbid_outbound("fetch_20f_filings")

    def fetch_40f_filings(self, *args: Any, **kwargs: Any) -> List[Any]:
        return self._forbid_outbound("fetch_40f_filings")

    def fetch_recent_6k(self, *args: Any, **kwargs: Any) -> List[Dict[str, Any]]:
        return self._forbid_outbound("fetch_recent_6k")

    def fetch_corporate_action_filings(self, *args: Any, **kwargs: Any) -> List[Any]:
        return self._forbid_outbound("fetch_corporate_action_filings")

    def fetch_governance_distress_filings(self, *args: Any, **kwargs: Any) -> List[Any]:
        return self._forbid_outbound("fetch_governance_distress_filings")

    def fetch_form4_transactions(self, *args: Any, **kwargs: Any) -> List[Dict[str, Any]]:
        return self._forbid_outbound("fetch_form4_transactions")


__all__ = [
    "DEFAULT_SP500_BENCHMARK",
    "StagedSecDiodeClient",
    "ZoneBSecFilingExtractor",
    "classify_exhibit_10_attachment",
    "extract_operational_contract_clauses",
]
