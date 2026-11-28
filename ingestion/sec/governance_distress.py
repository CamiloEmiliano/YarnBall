"""Governance Interlocks, Raw Materials & Distress/Delisting Ingestion Helpers (ADR-00051).

Provides:
1. Targeted `DEF 14A` governance slicer (`extract_def14a_governance_sections`) isolating
   board interlocks and Reg S-K Item 404 related-party transactions while stripping
   executive compensation and proxy ballot boilerplate (`SECGraphLayer.GOVERNANCE_INTERLOCK`).
2. Bounded `Form SD` 3TG conflict-minerals rollup summary (`FormSDSummary`, `extract_form_sd_summary`).
3. Deterministic `Exhibit 95` Mine Safety attachment gate & parser (`MineSafetyRecord`,
   `classify_exhibit_95_attachment`, `parse_exhibit_95_mine_safety`).
4. Deterministic `Exhibit 96` Mining Technical Summary attachment gate & clause windowing
   (`classify_exhibit_96_attachment`, `extract_exhibit_96_operational_clauses`) under `50_000` chars.
5. Deterministic `NT 10-K`/`NT 10-Q` late-filing distress classifier (`LateFilingDistressCategory`,
   `LateFilingAssessment`, `parse_nt_late_filing`) and `Form 25` XML/text delisting parser
   (`Form25DelistingRecord`, `parse_form_25_delisting`), anchored via `actionable_session`.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re
from typing import Any, Dict, List, Optional, Pattern, Tuple
import xml.etree.ElementTree as ET

from ingestion.sec.canon import SECFormType, normalize_form_type
from ingestion.sec.disruption_gating import DEFAULT_MAX_FILING_CHARS
from retrieval.temporal import actionable_session


# ==============================================================================
# 1. Shared Attachment Guards & Budget Helper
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


def _allocate_budgets(buckets: Dict[str, str], *, max_chars: int) -> Dict[str, str]:
    if not buckets or max_chars <= 0:
        return buckets
    total = sum(len(v) for v in buckets.values())
    if total <= max_chars:
        return buckets
    trimmed: Dict[str, str] = {}
    remaining = max_chars
    keys = list(buckets.keys())
    for idx, key in enumerate(keys):
        val = buckets[key]
        if idx == len(keys) - 1:
            alloc = max(0, remaining)
        else:
            alloc = min(len(val), max(1, int(max_chars * (len(val) / total))), remaining)
        if alloc > 0:
            trimmed[key] = val[:alloc].rstrip()
            remaining -= len(trimmed[key])
    return {k: v for k, v in trimmed.items() if v}


# ==============================================================================
# 2. DEF 14A Targeted Governance Slicer (GOVERNANCE_INTERLOCK)
# ==============================================================================

_DEF14A_HEADING_SPECS: Tuple[Tuple[str, Pattern[str]], ...] = (
    (
        "_SKIP_PROXY_BLOAT",
        re.compile(
            r"^\s*(?:COMPENSATION\s+DISCUSSION\s+AND\s+ANALYSIS|CD&A\b|"
            r"SUMMARY\s+COMPENSATION\s+TABLE|EXECUTIVE\s+COMPENSATION|"
            r"CEO\s+PAY\s+RATIO|PAY\s+VERSUS\s+PERFORMANCE|"
            r"ADVISORY\s+VOTE\s+ON\s+EXECUTIVE\s+COMPENSATION|SAY[-\s]ON[-\s]PAY|"
            r"GRANTS\s+OF\s+PLAN[-\s]BASED\s+AWARDS|OUTSTANDING\s+EQUITY\s+AWARDS|"
            r"SECURITY\s+OWNERSHIP\s+OF\s+CERTAIN\s+BENEFICIAL\s+OWNERS|"
            r"QUESTIONS\s+AND\s+ANSWERS\s+ABOUT\s+THE\s+(?:ANNUAL\s+)?MEETING|"
            r"PROXY\s+CARD|VOTING\s+PROCEDURES|RATIFICATION\s+OF\s+INDEPENDENT\s+AUDITORS)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "related_party_transactions",
        re.compile(
            r"^\s*(?:CERTAIN\s+RELATIONSHIPS\s+AND\s+RELATED\s+(?:PERSON|PARTY)\s+TRANSACTIONS|"
            r"RELATED[-\s]PARTY\s+TRANSACTIONS|ITEM\s+404\b|"
            r"TRANSACTIONS\s+WITH\s+RELATED\s+PERSONS)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "board_interlocks",
        re.compile(
            r"^\s*(?:BOARD\s+OF\s+DIRECTORS|PROPOSAL\s+1[\s:–—-]+ELECTION\s+OF\s+DIRECTORS|"
            r"DIRECTOR\s+NOMINEES|NOMINEES\s+FOR\s+ELECTION\s+TO\s+THE\s+BOARD|"
            r"BIOGRAPHICAL\s+INFORMATION\s+FOR\s+DIRECTORS|DIRECTOR\s+BIOGRAPHIES|"
            r"OTHER\s+PUBLIC\s+COMPANY\s+DIRECTORSHIPS)\b",
            re.IGNORECASE,
        ),
    ),
)

_DEF14A_FALLBACK_CUE_RE = re.compile(
    r"(?:\bboard\s+of\s+directors\b|\bdirector\s+since\b|\bserves\s+on\s+the\s+board\b|"
    r"\bitem\s*404\b|\brelated[-\s]party\b|\binterlock\b|\baffiliated\s+entity\b)",
    re.IGNORECASE,
)


def _match_def14a_heading(line: str) -> Optional[str]:
    stripped = line.strip()
    if not stripped or len(stripped) > 120:
        return None
    for bucket, pattern in _DEF14A_HEADING_SPECS:
        if pattern.match(stripped):
            return bucket
    return None


def extract_def14a_governance_sections(
    raw_text: str,
    *,
    max_chars: int = DEFAULT_MAX_FILING_CHARS,
) -> Dict[str, str]:
    """Slice DEF 14A proxy text to board interlocks & Item 404 related-party deals under `max_chars`."""
    if not raw_text:
        return {}
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return {}

    buckets: Dict[str, List[str]] = {}
    current_bucket: Optional[str] = None
    for line in text.splitlines():
        matched = _match_def14a_heading(line)
        if matched is not None:
            current_bucket = matched
            if matched != "_SKIP_PROXY_BLOAT":
                buckets.setdefault(matched, []).append(line.strip())
            continue
        if current_bucket is not None and current_bucket != "_SKIP_PROXY_BLOAT":
            buckets[current_bucket].append(line)

    assembled = {k: "\n".join(v).strip() for k, v in buckets.items() if "\n".join(v).strip()}
    if not assembled:
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n+", text) if p.strip()]
        cue_paras = [p for p in paragraphs if _DEF14A_FALLBACK_CUE_RE.search(p)]
        if cue_paras:
            fallback = "\n\n".join(cue_paras)
            if max_chars > 0:
                fallback = fallback[:max_chars].rstrip()
            assembled["board_interlocks"] = fallback
        return assembled

    return _allocate_budgets(assembled, max_chars=max_chars)


# ==============================================================================
# 3. Form SD 3TG Conflict Minerals Rollup Summary
# ==============================================================================

_3TG_MINERAL_PATTERNS: Tuple[Tuple[str, Pattern[str]], ...] = (
    ("tin", re.compile(r"\b(?:tin|cassiterite)\b", re.IGNORECASE)),
    ("tantalum", re.compile(r"\b(?:tantalum|coltan|columbite-tantalite)\b", re.IGNORECASE)),
    ("tungsten", re.compile(r"\b(?:tungsten|wolframite)\b", re.IGNORECASE)),
    ("gold", re.compile(r"\bgold\b", re.IGNORECASE)),
)

_SOURCING_COUNTRY_ALLOWLIST: Tuple[str, ...] = (
    "Democratic Republic of the Congo",
    "DRC",
    "Rwanda",
    "Uganda",
    "Burundi",
    "Tanzania",
    "Zambia",
    "Angola",
    "South Sudan",
    "Central African Republic",
    "Republic of the Congo",
    "China",
    "Indonesia",
    "Malaysia",
    "Peru",
    "Bolivia",
    "Brazil",
    "Australia",
    "Canada",
    "Chile",
    "Mexico",
    "South Africa",
    "Ghana",
    "Mali",
    "Switzerland",
    "Japan",
    "Germany",
    "Belgium",
    "United States",
)

_COUNTRY_PATTERNS: Tuple[Tuple[str, Pattern[str]], ...] = tuple(
    (
        country,
        re.compile(rf"\b{re.escape(country)}\b", re.IGNORECASE),
    )
    for country in _SOURCING_COUNTRY_ALLOWLIST
)

_SMELTER_ROW_RE = re.compile(
    r"(?:CID\d{6}|\b(?:Smelter|Refiner|Metallurgy|Mining|Gold\s+Refinery|Tin\s+Smelter)\b)",
    re.IGNORECASE,
)
_CMR_RE = re.compile(r"\bconflict\s+minerals\s+report\b|\bexhibit\s*1\.01\b", re.IGNORECASE)


@dataclass(frozen=True)
class FormSDSummary:
    """Bounded operational summary of Form SD 3TG conflict-mineral exposure (ADR-00051)."""

    minerals_3tg: Tuple[str, ...]
    sourcing_countries: Tuple[str, ...]
    smelter_count_estimate: int
    has_conflict_minerals_report: bool
    valid_from: Optional[str]
    known_at: Optional[str]
    summary_text: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "minerals_3tg": list(self.minerals_3tg),
            "sourcing_countries": list(self.sourcing_countries),
            "smelter_count_estimate": self.smelter_count_estimate,
            "has_conflict_minerals_report": self.has_conflict_minerals_report,
            "valid_from": self.valid_from,
            "known_at": self.known_at,
            "summary_text": self.summary_text,
        }


def extract_form_sd_summary(
    raw_text: str,
    *,
    filing_date: Optional[str] = None,
    acceptance_datetime: Optional[str] = None,
    max_chars: int = DEFAULT_MAX_FILING_CHARS,
) -> FormSDSummary:
    """Summarize Form SD 3TG mineral exposure and smelter counts without node explosion."""
    text = (raw_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    minerals = tuple(name for name, pat in _3TG_MINERAL_PATTERNS if pat.search(text))
    countries: List[str] = []
    seen_countries: set[str] = set()
    for country, pat in _COUNTRY_PATTERNS:
        canonical = "Democratic Republic of the Congo" if country == "DRC" else country
        if canonical not in seen_countries and pat.search(text):
            seen_countries.add(canonical)
            countries.append(canonical)

    smelter_lines = {
        line.strip()
        for line in text.splitlines()
        if line.strip() and _SMELTER_ROW_RE.search(line)
    }
    explicit_count_match = re.search(
        r"\b(\d{1,4})\s+(?:eligible\s+)?smelters?(?:\s+and\s+refiners?)?\b",
        text,
        re.IGNORECASE,
    )
    smelter_count = (
        max(len(smelter_lines), int(explicit_count_match.group(1)))
        if explicit_count_match
        else len(smelter_lines)
    )
    has_cmr = bool(_CMR_RE.search(text))

    session_date, known_at_utc, _ = actionable_session(
        acceptance_datetime,
        fallback_doc_date=filing_date or None,
    )
    valid_from_iso = session_date.isoformat() if session_date is not None else None
    known_at_iso = known_at_utc.isoformat() if known_at_utc is not None else None

    # Build concise bounded operational summary keeping narrative paragraphs and dropping giant smelter tables
    narrative_paras = [
        p.strip()
        for p in re.split(r"\n\s*\n+", text)
        if p.strip() and len(re.findall(r"\bCID\d{6}\b", p)) <= 3
    ]
    header = (
        f"Form SD 3TG Conflict Minerals Summary: minerals={list(minerals)}, "
        f"sourcing_countries={countries}, smelter_count_estimate={smelter_count}, "
        f"has_cmr={has_cmr}."
    )
    body = "\n\n".join([header, *narrative_paras]).strip()
    if max_chars > 0 and len(body) > max_chars:
        body = body[:max_chars].rstrip()

    return FormSDSummary(
        minerals_3tg=minerals,
        sourcing_countries=tuple(countries),
        smelter_count_estimate=smelter_count,
        has_conflict_minerals_report=has_cmr,
        valid_from=valid_from_iso,
        known_at=known_at_iso,
        summary_text=body,
    )


# ==============================================================================
# 4. Exhibit 95 Mine Safety Disclosures Gate & Parser (Dodd-Frank 1503)
# ==============================================================================

_EXHIBIT_95_TYPE_RE = re.compile(r"^EX[- \t]?95(?:\.(\d+))?(?![0-9A-Za-z])", re.IGNORECASE)
_EXHIBIT_95_DESC_RE = re.compile(
    r"(?:\bexhibit\s*95(?:\.(\d+))?(?![0-9A-Za-z])|\bmine\s+safety\s+disclosures?\b)",
    re.IGNORECASE,
)


def classify_exhibit_95_attachment(
    doc_type: str,
    description: str = "",
    document_name: str = "",
) -> Optional[str]:
    """Return `'MINE_SAFETY_DISCLOSURE'` when attachment is Exhibit 95, else `None`."""
    dt = (doc_type or "").strip().upper()
    desc = (description or "").strip()
    dname = (document_name or "").strip().lower()

    if dt and _EXCLUDED_EXHIBIT_TYPES_RE.match(dt):
        return None
    if dname and dname.endswith(_EXCLUDED_EXHIBIT_EXTS):
        return None

    is_ex95 = bool(_EXHIBIT_95_TYPE_RE.match(dt)) if dt else bool(_EXHIBIT_95_DESC_RE.search(desc))
    if not is_ex95:
        return None
    return "MINE_SAFETY_DISCLOSURE"


@dataclass(frozen=True)
class MineSafetyRecord:
    """Structured Dodd-Frank Section 1503 mine-safety violation counts per facility."""

    facility_name: str
    section_104_ss_violations: int
    section_104b_orders: int
    section_104d_citations: int
    section_107a_imminent_danger_orders: int
    fatalities: int
    proposed_assessments_usd: float
    has_imminent_danger_or_closure: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "facility_name": self.facility_name,
            "section_104_ss_violations": self.section_104_ss_violations,
            "section_104b_orders": self.section_104b_orders,
            "section_104d_citations": self.section_104d_citations,
            "section_107a_imminent_danger_orders": self.section_107a_imminent_danger_orders,
            "fatalities": self.fatalities,
            "proposed_assessments_usd": self.proposed_assessments_usd,
            "has_imminent_danger_or_closure": self.has_imminent_danger_or_closure,
        }


def _parse_int_cell(cell: str) -> int:
    cleaned = cell.strip().replace(",", "")
    if not cleaned or cleaned in ("-", "—", "N/A", "none"):
        return 0
    m = re.search(r"-?\d+", cleaned)
    return max(0, int(m.group(0))) if m else 0


def _parse_money_cell(cell: str) -> float:
    cleaned = cell.strip().replace("$", "").replace(",", "")
    if not cleaned or cleaned in ("-", "—", "N/A", "none"):
        return 0.0
    m = re.search(r"\d+(?:\.\d+)?", cleaned)
    return float(m.group(0)) if m else 0.0


def parse_exhibit_95_mine_safety(raw_text: str) -> List[MineSafetyRecord]:
    """Deterministically parse Dodd-Frank 1503 Exhibit 95 mine-safety tables and summaries."""
    if not raw_text:
        return []
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    records: List[MineSafetyRecord] = []

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if "|" in stripped:
            cols = [c.strip() for c in stripped.strip("|").split("|") if c.strip()]
        elif "\t" in stripped:
            cols = [c.strip() for c in stripped.split("\t") if c.strip()]
        else:
            cols = [c.strip() for c in re.split(r"\s{2,}", stripped) if c.strip()]

        if len(cols) < 5:
            continue
        facility = cols[0]
        lower_fac = facility.lower()
        if any(
            hdr in lower_fac
            for hdr in ("mine or operating", "facility", "total", "section 104", "msha")
        ):
            continue
        if not re.search(r"[A-Za-z]", facility):
            continue

        numeric_tail = cols[1:]
        if not any(re.search(r"\d", c) for c in numeric_tail):
            continue

        ss_104 = _parse_int_cell(numeric_tail[0]) if len(numeric_tail) > 0 else 0
        ord_104b = _parse_int_cell(numeric_tail[1]) if len(numeric_tail) > 1 else 0
        cit_104d = _parse_int_cell(numeric_tail[2]) if len(numeric_tail) > 2 else 0
        ord_107a = _parse_int_cell(numeric_tail[3]) if len(numeric_tail) > 3 else 0
        fatal = _parse_int_cell(numeric_tail[4]) if len(numeric_tail) > 4 else 0
        assess = _parse_money_cell(numeric_tail[5]) if len(numeric_tail) > 5 else 0.0

        records.append(
            MineSafetyRecord(
                facility_name=facility,
                section_104_ss_violations=ss_104,
                section_104b_orders=ord_104b,
                section_104d_citations=cit_104d,
                section_107a_imminent_danger_orders=ord_107a,
                fatalities=fatal,
                proposed_assessments_usd=assess,
                has_imminent_danger_or_closure=(ord_107a > 0 or ord_104b > 0 or fatal > 0),
            )
        )

    if not records and re.search(r"\b(?:107\(a\)|imminent\s+danger|section\s+104)\b", text, re.IGNORECASE):
        m_104 = re.search(r"(\d+)\s+section\s+104(?:\(a\))?\s+s&s", text, re.IGNORECASE)
        m_107 = re.search(r"(\d+)\s+section\s+107\(a\)", text, re.IGNORECASE)
        ord_107 = int(m_107.group(1)) if m_107 else 0
        ss_104 = int(m_104.group(1)) if m_104 else 0
        if ord_107 > 0 or ss_104 > 0:
            records.append(
                MineSafetyRecord(
                    facility_name="Aggregate Reported Operations",
                    section_104_ss_violations=ss_104,
                    section_104b_orders=0,
                    section_104d_citations=0,
                    section_107a_imminent_danger_orders=ord_107,
                    fatalities=0,
                    proposed_assessments_usd=0.0,
                    has_imminent_danger_or_closure=(ord_107 > 0),
                )
            )

    return records


# ==============================================================================
# 5. Exhibit 96 Mining Technical Report Summary Gate & Clause Windowing
# ==============================================================================

_EXHIBIT_96_TYPE_RE = re.compile(r"^EX[- \t]?96(?:\.(\d+))?(?![0-9A-Za-z])", re.IGNORECASE)
_EXHIBIT_96_DESC_RE = re.compile(
    r"(?:\bexhibit\s*96(?:\.(\d+))?(?![0-9A-Za-z])|\btechnical\s+report\s+summary\b)",
    re.IGNORECASE,
)

_EX96_BODY_SECTION_START_RE = re.compile(
    r"^\s*(?:(?:SECTION|CHAPTER)\s+\d+|\d+\.\s+[A-Z][A-Z0-9\s,&/-]{2,})",
    re.IGNORECASE,
)
_EX96_BOILERPLATE_APPENDIX_RE = re.compile(
    r"^\s*(?:(?:SECTION|CHAPTER|APPENDIX)\s+[A-Z0-9]+[.\s:\-–—]+|\d+\.\s+)"
    r"(?:DRILL[-\s]?HOLE\s+(?:COLLAR|SURVEY|ASSAY)|SAMPLE\s+PREPARATION\s+AND\s+ANALYSES|"
    r"DATA\s+VERIFICATION\s+APPENDIX|REFERENCES|DATE\s+AND\s+SIGNATURE\s+PAGE|"
    r"QUALIFIED\s+PERSON\s+CERTIFICATES)\b",
    re.IGNORECASE,
)
_EX96_OPERATIONAL_CUE_RE = re.compile(
    r"(?:"
    r"\breserves?\b|"
    r"\bmineral\s+resources?\b|"
    r"\bmine\s+life\b|"
    r"\bproduction\s+(?:capacity|rate|volume)\b|"
    r"\bprocessing\s+(?:plant|facility|mill)\b|"
    r"\bsmelter\b|"
    r"\brefiner(?:y|ies)\b|"
    r"\bconcentrator\b|"
    r"\bpower\s+(?:supply|grid|substation)\b|"
    r"\bwater\s+(?:supply|rights|pipeline)\b|"
    r"\brail\b|"
    r"\bport\b|"
    r"\bhaulage\b|"
    r"\bpermitting\b|"
    r"\btailings\b|"
    r"\bproven\s+and\s+probable\b|"
    r"\bore\s+body\b|"
    r"\blocation\b"
    r")",
    re.IGNORECASE,
)
_EX96_STRONG_SITE_CUE_RE = re.compile(
    r"(?:\bproven\s+and\s+probable\b|\bmine\s+life\b|\bprocessing\s+plant\b|\bport\b|\brail\b)",
    re.IGNORECASE,
)


def classify_exhibit_96_attachment(
    doc_type: str,
    description: str = "",
    document_name: str = "",
) -> Optional[str]:
    """Return `'MINING_TECHNICAL_SUMMARY'` when attachment is Exhibit 96, else `None`."""
    dt = (doc_type or "").strip().upper()
    desc = (description or "").strip()
    dname = (document_name or "").strip().lower()

    if dt and _EXCLUDED_EXHIBIT_TYPES_RE.match(dt):
        return None
    if dname and dname.endswith(_EXCLUDED_EXHIBIT_EXTS):
        return None

    is_ex96 = bool(_EXHIBIT_96_TYPE_RE.match(dt)) if dt else bool(_EXHIBIT_96_DESC_RE.search(desc))
    if not is_ex96:
        return None
    return "MINING_TECHNICAL_SUMMARY"


def extract_exhibit_96_operational_clauses(
    raw_text: str,
    *,
    max_chars: int = DEFAULT_MAX_FILING_CHARS,
    preamble_chars: int = 4_000,
) -> str:
    """Preserve Exhibit 96 mine site/reserves/processing/infrastructure clauses under `max_chars`."""
    if not raw_text:
        return ""
    cleaned = raw_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        return ""

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n+", cleaned) if p.strip()]
    if not paragraphs:
        return cleaned[:max_chars] if max_chars > 0 else cleaned

    kept_preamble: List[str] = []
    preamble_len = 0
    body_start_idx = 0
    for idx, para in enumerate(paragraphs):
        if idx > 0 and _EX96_BODY_SECTION_START_RE.match(para):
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
        if _EX96_BOILERPLATE_APPENDIX_RE.match(para) and not _EX96_STRONG_SITE_CUE_RE.search(para):
            continue
        if _EX96_OPERATIONAL_CUE_RE.search(para):
            kept_body.append(para)

    combined = "\n\n".join([*kept_preamble, *kept_body]).strip() or cleaned
    if max_chars > 0 and len(combined) > max_chars:
        combined = combined[:max_chars].rstrip()
    return combined


# ==============================================================================
# 6. NT 10-K / NT 10-Q Late-Filing Classifier & Form 25 Delisting Parser
# ==============================================================================

class LateFilingDistressCategory(str, Enum):
    """Deterministic root-cause taxonomy for SEC Rule 12b-25 (NT 10-K / NT 10-Q) notices."""

    ACCOUNTING_AUDIT = "ACCOUNTING_AUDIT"
    CYBER_IT_OUTAGE = "CYBER_IT_OUTAGE"
    LIQUIDITY_DISTRESS = "LIQUIDITY_DISTRESS"
    RESTRUCTURING_MA = "RESTRUCTURING_MA"
    ADMINISTRATIVE_DELAY = "ADMINISTRATIVE_DELAY"


_NT_PATTERNS: Tuple[Tuple[LateFilingDistressCategory, Pattern[str]], ...] = (
    (
        LateFilingDistressCategory.CYBER_IT_OUTAGE,
        re.compile(
            r"\b(?:cybersecurity|ransomware|unauthorized\s+access|data\s+breach|erp\s+outage|system\s+outage)\b",
            re.IGNORECASE,
        ),
    ),
    (
        LateFilingDistressCategory.LIQUIDITY_DISTRESS,
        re.compile(
            r"\b(?:going\s+concern|debt\s+covenant|default|forbearance|bankruptcy|chapter\s+11|liquidity\s+shortfall|restructuring\s+support)\b",
            re.IGNORECASE,
        ),
    ),
    (
        LateFilingDistressCategory.ACCOUNTING_AUDIT,
        re.compile(
            r"\b(?:restatement|non-?reliance|material\s+weakness|audit\s+committee|independent\s+registered\s+public\s+accounting|"
            r"auditor\s+resignation|internal\s+control\s+over\s+financial\s+reporting|accounting\s+errors?|valuation\s+allowance)\b",
            re.IGNORECASE,
        ),
    ),
    (
        LateFilingDistressCategory.RESTRUCTURING_MA,
        re.compile(
            r"\b(?:acquisition|merger|divestiture|spin-?off|carve-?out|purchase\s+accounting|discontinued\s+operations)\b",
            re.IGNORECASE,
        ),
    ),
)

_NT_PART_III_RE = re.compile(
    r"(?:PART\s+III\s*[-–—.]\s*NARRATIVE\b|EXPLANATION\s+OF\s+INABILITY\s+TO\s+TIMELY\s+FILE\b)(.*)",
    re.IGNORECASE | re.DOTALL,
)


@dataclass(frozen=True)
class LateFilingAssessment:
    """PiT-anchored distress classification for Rule 12b-25 NT 10-K / NT 10-Q filings."""

    form_type: str
    category: LateFilingDistressCategory
    is_material_distress: bool
    narrative_excerpt: str
    valid_from: Optional[str]
    known_at: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "form_type": self.form_type,
            "category": self.category.value,
            "is_material_distress": self.is_material_distress,
            "narrative_excerpt": self.narrative_excerpt,
            "valid_from": self.valid_from,
            "known_at": self.known_at,
        }


def parse_nt_late_filing(
    raw_text: str,
    form_type: str = SECFormType.FORM_NT_10K.value,
    *,
    filing_date: Optional[str] = None,
    acceptance_datetime: Optional[str] = None,
    max_chars: int = DEFAULT_MAX_FILING_CHARS,
) -> LateFilingAssessment:
    """Classify NT 10-K / NT 10-Q Part III narrative into a deterministic distress category."""
    canonical_form = normalize_form_type(form_type, default=SECFormType.FORM_NT_10K.value)
    text = (raw_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()

    part3_match = _NT_PART_III_RE.search(text)
    excerpt = part3_match.group(1).strip() if part3_match else text
    if max_chars > 0 and len(excerpt) > max_chars:
        excerpt = excerpt[:max_chars].rstrip()

    category = LateFilingDistressCategory.ADMINISTRATIVE_DELAY
    for cat, pat in _NT_PATTERNS:
        if pat.search(excerpt or text):
            category = cat
            break

    is_distress = category != LateFilingDistressCategory.ADMINISTRATIVE_DELAY
    session_date, known_at_utc, _ = actionable_session(
        acceptance_datetime,
        fallback_doc_date=filing_date or None,
    )
    return LateFilingAssessment(
        form_type=canonical_form,
        category=category,
        is_material_distress=is_distress,
        narrative_excerpt=excerpt,
        valid_from=(session_date.isoformat() if session_date is not None else None),
        known_at=(known_at_utc.isoformat() if known_at_utc is not None else None),
    )


@dataclass(frozen=True)
class Form25DelistingRecord:
    """Structured statutory delisting record parsed from SEC Form 25 XML or text."""

    exchange_name: Optional[str]
    issuer_name: Optional[str]
    security_class: Optional[str]
    rule_provision: Optional[str]
    effective_date: Optional[str]
    is_involuntary_distress: bool
    valid_from: Optional[str]
    known_at: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "exchange_name": self.exchange_name,
            "issuer_name": self.issuer_name,
            "security_class": self.security_class,
            "rule_provision": self.rule_provision,
            "effective_date": self.effective_date,
            "is_involuntary_distress": self.is_involuntary_distress,
            "valid_from": self.valid_from,
            "known_at": self.known_at,
        }


def _find_xml_text(root: ET.Element, tag_candidates: Tuple[str, ...]) -> Optional[str]:
    lowered = {t.lower() for t in tag_candidates}
    for elem in root.iter():
        local_tag = elem.tag.split("}", 1)[-1].strip().lower()
        if local_tag in lowered and elem.text and elem.text.strip():
            return elem.text.strip()
    return None


def parse_form_25_delisting(
    raw_text: str,
    *,
    filing_date: Optional[str] = None,
    acceptance_datetime: Optional[str] = None,
) -> Form25DelistingRecord:
    """Parse SEC Form 25 XML (with text fallback) into a PiT-anchored delisting record."""
    text = (raw_text or "").strip()
    exchange_name: Optional[str] = None
    issuer_name: Optional[str] = None
    security_class: Optional[str] = None
    rule_provision: Optional[str] = None
    effective_date: Optional[str] = None

    xml_candidate = text
    xml_start = text.find("<")
    if xml_start > 0:
        xml_candidate = text[xml_start:]
    if xml_candidate.startswith("<"):
        try:
            root = ET.fromstring(xml_candidate)
            exchange_name = _find_xml_text(root, ("exchangeName", "exchange", "nationalSecuritiesExchange"))
            issuer_name = _find_xml_text(root, ("issuerName", "companyName", "entityName"))
            security_class = _find_xml_text(
                root,
                ("securityClass", "classTitle", "securityDescription", "descriptionOfClass"),
            )
            rule_provision = _find_xml_text(root, ("ruleProvision", "delistingRule", "provision"))
            effective_date = _find_xml_text(root, ("effectiveDate", "delistingEffectiveDate"))
        except ET.ParseError:
            pass

    if not exchange_name:
        m_ex = re.search(r"\b(NYSE|New\s+York\s+Stock\s+Exchange|NASDAQ|Cboe(?:\s+BZX)?)\b", text, re.IGNORECASE)
        if m_ex:
            exchange_name = m_ex.group(1).strip()
    if not issuer_name:
        m_iss = re.search(r"Issuer\s+Name\s*:\s*([^\n]+)", text, re.IGNORECASE)
        if m_iss:
            issuer_name = m_iss.group(1).strip()
    if not security_class:
        m_sec = re.search(r"(?:Security\s+Class|Description\s+of\s+Class)\s*:\s*([^\n]+)", text, re.IGNORECASE)
        if m_sec:
            security_class = m_sec.group(1).strip()
    if not rule_provision:
        m_rule = re.search(r"(?:17\s*CFR\s*)?(?:Rule\s*)?(12d2-2\([a-c]\)(?:\(\d+\))?)", text, re.IGNORECASE)
        if m_rule:
            rule_provision = m_rule.group(1).strip()
    if not effective_date:
        m_eff = re.search(r"Effective\s+Date\s*:\s*(\d{4}-\d{2}-\d{2})", text, re.IGNORECASE)
        if m_eff:
            effective_date = m_eff.group(1).strip()

    rule_lower = (rule_provision or "").lower()
    text_lower = text.lower()
    is_involuntary = False
    if "12d2-2(b)" in rule_lower:
        is_involuntary = True
    elif "12d2-2(a)" in rule_lower or "merger" in text_lower or "redemption" in text_lower:
        is_involuntary = False
    elif re.search(
        r"\b(?:bankruptcy|chapter\s+11|failure\s+to\s+satisfy|continued\s+listing|involuntary)\b",
        text_lower,
    ):
        is_involuntary = True

    session_date, known_at_utc, _ = actionable_session(
        acceptance_datetime,
        fallback_doc_date=filing_date or None,
    )
    return Form25DelistingRecord(
        exchange_name=exchange_name,
        issuer_name=issuer_name,
        security_class=security_class,
        rule_provision=rule_provision,
        effective_date=effective_date,
        is_involuntary_distress=is_involuntary,
        valid_from=(session_date.isoformat() if session_date is not None else None),
        known_at=(known_at_utc.isoformat() if known_at_utc is not None else None),
    )


__all__ = [
    "extract_def14a_governance_sections",
    "FormSDSummary",
    "extract_form_sd_summary",
    "MineSafetyRecord",
    "classify_exhibit_95_attachment",
    "parse_exhibit_95_mine_safety",
    "classify_exhibit_96_attachment",
    "extract_exhibit_96_operational_clauses",
    "LateFilingDistressCategory",
    "LateFilingAssessment",
    "parse_nt_late_filing",
    "Form25DelistingRecord",
    "parse_form_25_delisting",
]
