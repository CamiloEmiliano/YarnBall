"""Phase 4 Stratified Cohort Harvester & Single-Pass Ablation Snapshot Builder (ADR-00052).

Builds a unified, `(form_type, sec_graph_layer)`-tagged Parquet snapshot (`nodes.parquet`,
`edges.parquet`, `chunks.parquet`) over a fixed 15-issuer stratified cohort spanning all 11
S&P 500 GICS sectors plus 4 Tier-1 foreign upstream suppliers (`TSM`, `ASML`, `NVO`, `ENB`),
along with an auditable chunk-verified `queries_gold.jsonl` benchmark for `tools/eval_kg_form_ablation.py`.

Supports three reproducible execution modes:
1. `--stage-only`: Harvest SEC EDGAR filings (with per-ticker resume checkpointing) under `raw_dir`.
2. `--extract-from-staged`: Run single-pass `yarnball-qwen:7b` chunking & extraction into Parquet.
3. `--mock-extract`: Construct a deterministic 15-issuer multi-form Parquet snapshot + 30 verified
   gold queries offline with zero LLM or EDGAR calls (CI / dry-run verification).
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
import json
import logging
from pathlib import Path
import sys
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import pyarrow as pa
import pyarrow.parquet as pq

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from ingestion.sec.canon import (
    SECFormType,
    SECGraphLayer,
    get_default_harvest_forms,
    get_form_spec,
    normalize_form_type,
)
from ingestion.sec.foreign import lookup_foreign_counterparty
from ingestion.sec.harvester import HistoricalSECHarvester
from ingestion.sec.parser import extract_sec_relationships, rank_salient_chunks
from ingestion.segmentation.chunker import FilingMetadata, FinancialSectionSegmenter
from knowledge_graph.ablation import GoldQueryCase, validate_gold_queries_against_chunks
from retrieval.temporal import actionable_session
from universe.sp500 import SP500Constituent

logger = logging.getLogger("tools.build_phase4_ablation_snapshot")

PHASE4_FISCAL_YEAR_DEFAULT: int = 2024
PHASE4_AS_OF_DEFAULT: str = "2025-06-30"
DEFAULT_RAW_DIR = Path("data") / "eval" / "adr00052" / "raw_filings"
DEFAULT_SNAPSHOT_DIR = Path("data") / "eval" / "adr00052" / "snapshot"
DEFAULT_QUERIES_OUT = Path("data") / "eval" / "adr00052" / "queries_gold.jsonl"


@dataclass(frozen=True)
class CohortIssuer:
    """Declarative benchmark cohort member spanning 11 GICS sectors + Tier-1 foreign suppliers."""

    ticker: str
    cik: str
    company_name: str
    gics_sector: str
    is_foreign: bool
    annual_form: str
    role_notes: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


PHASE4_STRATIFIED_COHORT_15: Tuple[CohortIssuer, ...] = (
    # 11 Domestic S&P 500 Issuers (1 per GICS Sector)
    CohortIssuer(
        ticker="AAPL",
        cik="0000320193",
        company_name="Apple Inc.",
        gics_sector="Information Technology",
        is_foreign=False,
        annual_form="10-K",
        role_notes="Physical inventory; overseas sole-source foundry & packaging dependency",
    ),
    CohortIssuer(
        ticker="UNH",
        cik="0000731766",
        company_name="UnitedHealth Group Incorporated",
        gics_sector="Health Care",
        is_foreign=False,
        annual_form="10-K",
        role_notes="PBM & specialty pharma supply contracts (Exhibit 10)",
    ),
    CohortIssuer(
        ticker="JPM",
        cik="0000019617",
        company_name="JPMorgan Chase & Co.",
        gics_sector="Financials",
        is_foreign=False,
        annual_form="10-K",
        role_notes="Non-physical XBRL DIO exclusion control + DEF 14A governance interlocks",
    ),
    CohortIssuer(
        ticker="XOM",
        cik="0000034088",
        company_name="Exxon Mobil Corporation",
        gics_sector="Energy",
        is_foreign=False,
        annual_form="10-K",
        role_notes="Physical inventory; pipeline/LNG off-take & refining throughput",
    ),
    CohortIssuer(
        ticker="GE",
        cik="0000040545",
        company_name="GE Aerospace",
        gics_sector="Industrials",
        is_foreign=False,
        annual_form="10-K",
        role_notes="Corporate spin-off TSA dependencies (Form 10) & aerospace supply",
    ),
    CohortIssuer(
        ticker="LIN",
        cik="0001707925",
        company_name="Linde plc",
        gics_sector="Materials",
        is_foreign=False,
        annual_form="10-K",
        role_notes="Physical inventory; industrial gases, Form SD & mining/safety disclosures",
    ),
    CohortIssuer(
        ticker="PG",
        cik="0000080424",
        company_name="The Procter & Gamble Company",
        gics_sector="Consumer Staples",
        is_foreign=False,
        annual_form="10-K",
        role_notes="Physical inventory; global packaging & chemical feedstocks",
    ),
    CohortIssuer(
        ticker="AMZN",
        cik="0001018724",
        company_name="Amazon.com, Inc.",
        gics_sector="Consumer Discretionary",
        is_foreign=False,
        annual_form="10-K",
        role_notes="Logistics, fulfillment, and cloud/GPU infrastructure supply",
    ),
    CohortIssuer(
        ticker="VZ",
        cik="0000732712",
        company_name="Verizon Communications Inc.",
        gics_sector="Communication Services",
        is_foreign=False,
        annual_form="10-K",
        role_notes="Non-physical XBRL DIO exclusion control; telecom equipment & fiber",
    ),
    CohortIssuer(
        ticker="NEE",
        cik="0000753308",
        company_name="NextEra Energy, Inc.",
        gics_sector="Utilities",
        is_foreign=False,
        annual_form="10-K",
        role_notes="Non-physical XBRL DIO exclusion control; PPAs & grid equipment",
    ),
    CohortIssuer(
        ticker="PLD",
        cik="0001045609",
        company_name="Prologis, Inc.",
        gics_sector="Real Estate",
        is_foreign=False,
        annual_form="10-K",
        role_notes="Non-physical XBRL DIO exclusion control; Item 2 logistics properties",
    ),
    # 4 Tier-1 Foreign Upstream Suppliers (ADR-00049)
    CohortIssuer(
        ticker="TSM",
        cik="0001046179",
        company_name="Taiwan Semiconductor Manufacturing Company Limited",
        gics_sector="Information Technology",
        is_foreign=True,
        annual_form="20-F",
        role_notes="Advanced wafer foundry (20-F, 6-K, Exhibit 8, IFRS TWD DIO)",
    ),
    CohortIssuer(
        ticker="ASML",
        cik="0000937966",
        company_name="ASML Holding N.V.",
        gics_sector="Information Technology",
        is_foreign=True,
        annual_form="20-F",
        role_notes="Sole-source EUV lithography (20-F, 6-K, Exhibit 8, IFRS EUR DIO)",
    ),
    CohortIssuer(
        ticker="NVO",
        cik="0000353278",
        company_name="Novo Nordisk A/S",
        gics_sector="Health Care",
        is_foreign=True,
        annual_form="20-F",
        role_notes="European GLP-1 biologics supplier (20-F, 6-K, Exhibit 8)",
    ),
    CohortIssuer(
        ticker="ENB",
        cik="0000895728",
        company_name="Enbridge Inc.",
        gics_sector="Energy",
        is_foreign=True,
        annual_form="40-F",
        role_notes="Canadian MJDS mainline pipeline operator (40-F, 6-K)",
    ),
)

_NODE_SCHEMA = pa.schema(
    [
        ("id", pa.string()),
        ("label", pa.string()),
        ("ticker", pa.string()),
        ("source_hash", pa.string()),
        ("properties_json", pa.string()),
    ]
)

_EDGE_SCHEMA = pa.schema(
    [
        ("source_id", pa.string()),
        ("target_id", pa.string()),
        ("rel_type", pa.string()),
        ("source_hash", pa.string()),
        ("properties_json", pa.string()),
    ]
)

_CHUNK_SCHEMA = pa.schema(
    [
        ("chunk_id", pa.string()),
        ("doc_id", pa.string()),
        ("source_type", pa.string()),
        ("cik", pa.string()),
        ("section", pa.string()),
        ("char_start", pa.int64()),
        ("char_end", pa.int64()),
        ("text", pa.string()),
        ("valid_from", pa.string()),
        ("known_at", pa.string()),
        ("form_type", pa.string()),
        ("sec_graph_layer", pa.string()),
    ]
)


def _select_cohort(tickers: Optional[Sequence[str]] = None) -> List[CohortIssuer]:
    if not tickers:
        return list(PHASE4_STRATIFIED_COHORT_15)
    wanted = {t.strip().upper() for t in tickers if t.strip()}
    return [c for c in PHASE4_STRATIFIED_COHORT_15 if c.ticker.upper() in wanted]


def write_phase4_parquet_snapshot(
    snapshot_dir: Path | str,
    nodes: Sequence[Mapping[str, Any]],
    edges: Sequence[Mapping[str, Any]],
    chunks: Sequence[Mapping[str, Any]],
    *,
    metadata: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Write `(nodes, edges, chunks)` Parquet files matching `SnapshotManager` schemas (ADR-00052)."""
    snap = Path(snapshot_dir)
    snap.mkdir(parents=True, exist_ok=True)

    node_rows: List[Dict[str, Any]] = []
    for n in nodes:
        props_raw = n.get("properties_json")
        if props_raw is None:
            props_raw = json.dumps(n.get("properties") or {})
        node_rows.append(
            {
                "id": str(n.get("id") or ""),
                "label": str(n.get("label") or "Company"),
                "ticker": (str(n["ticker"]) if n.get("ticker") else None),
                "source_hash": (str(n["source_hash"]) if n.get("source_hash") else None),
                "properties_json": str(props_raw),
            }
        )

    edge_rows: List[Dict[str, Any]] = []
    for e in edges:
        props_raw = e.get("properties_json")
        if props_raw is None:
            props_raw = json.dumps(e.get("properties") or {})
        edge_rows.append(
            {
                "source_id": str(e.get("source_id") or e.get("source") or ""),
                "target_id": str(e.get("target_id") or e.get("target") or ""),
                "rel_type": str(e.get("rel_type") or e.get("type") or "SUPPLIES_TO"),
                "source_hash": (str(e["source_hash"]) if e.get("source_hash") else None),
                "properties_json": str(props_raw),
            }
        )

    chunk_rows: List[Dict[str, Any]] = []
    for c in chunks:
        raw_form = c.get("form_type")
        norm_form = normalize_form_type(str(raw_form)) if raw_form else None
        raw_layer = c.get("sec_graph_layer")
        norm_layer = str(raw_layer).strip() if raw_layer else None
        if norm_form and not norm_layer:
            spec = get_form_spec(norm_form)
            if spec is not None:
                norm_layer = spec.graph_layer.value
        chunk_rows.append(
            {
                "chunk_id": str(c.get("chunk_id") or ""),
                "doc_id": str(c.get("doc_id") or ""),
                "source_type": str(c.get("source_type") or "sec_filing"),
                "cik": (str(c["cik"]) if c.get("cik") else None),
                "section": str(c.get("section") or ""),
                "char_start": int(c.get("char_start") or 0),
                "char_end": int(c.get("char_end") or 0),
                "text": str(c.get("text") or ""),
                "valid_from": (str(c["valid_from"]) if c.get("valid_from") is not None else None),
                "known_at": (str(c["known_at"]) if c.get("known_at") is not None else None),
                "form_type": norm_form,
                "sec_graph_layer": norm_layer,
            }
        )

    node_tbl = pa.Table.from_pylist(node_rows, schema=_NODE_SCHEMA) if node_rows else pa.Table.from_batches([], schema=_NODE_SCHEMA)
    edge_tbl = pa.Table.from_pylist(edge_rows, schema=_EDGE_SCHEMA) if edge_rows else pa.Table.from_batches([], schema=_EDGE_SCHEMA)
    chunk_tbl = pa.Table.from_pylist(chunk_rows, schema=_CHUNK_SCHEMA) if chunk_rows else pa.Table.from_batches([], schema=_CHUNK_SCHEMA)

    pq.write_table(node_tbl, snap / "nodes.parquet", compression="snappy")
    pq.write_table(edge_tbl, snap / "edges.parquet", compression="snappy")
    pq.write_table(chunk_tbl, snap / "chunks.parquet", compression="snappy")

    manifest = {
        "adr_id": "ADR-00052",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "node_count": len(node_rows),
        "edge_count": len(edge_rows),
        "chunk_count": len(chunk_rows),
        "metadata": dict(metadata or {}),
    }
    (snap / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def stage_phase4_cohort(
    raw_dir: Path | str,
    *,
    year: int = PHASE4_FISCAL_YEAR_DEFAULT,
    cohort: Sequence[CohortIssuer] = PHASE4_STRATIFIED_COHORT_15,
    harvester: Optional[HistoricalSECHarvester] = None,
    include_stress_controls: bool = False,
) -> Dict[str, Any]:
    """Harvest multi-form SEC filings across the stratified cohort with per-ticker checkpointing."""
    base_dir = Path(raw_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    ckpt_path = base_dir / "stage_checkpoint.json"
    completed: Dict[str, Any] = {}
    if ckpt_path.is_file():
        completed = json.loads(ckpt_path.read_text(encoding="utf-8"))

    active_harvester = harvester or HistoricalSECHarvester(output_dir=base_dir)
    staged_summary: Dict[str, Any] = {"year": year, "tickers_completed": []}

    for member in cohort:
        if member.ticker in completed:
            staged_summary["tickers_completed"].append(member.ticker)
            continue

        if member.is_foreign:
            fc = lookup_foreign_counterparty(member.ticker)
            if fc is None:
                logger.warning("Foreign cohort member %s not in registry; skipping", member.ticker)
                continue
            stats = active_harvester.harvest_foreign_counterparty_year(
                fc,
                year,
                include_exhibit_10=True,
            )
        else:
            constituent = SP500Constituent(
                ticker=member.ticker,
                cik=member.cik,
                company_name=member.company_name,
                gics_sector=member.gics_sector,
                gics_sub_industry=member.gics_sector,
            )
            forms = list(get_default_harvest_forms())
            if include_stress_controls:
                forms.append(SECFormType.FORM_4.value)
            stats = active_harvester.harvest_company_year(
                constituent,
                year,
                forms=forms,
                include_exhibit_10=True,
                include_corporate_actions=True,
                include_governance_distress=True,
            )

        completed[member.ticker] = stats
        ckpt_path.write_text(json.dumps(completed, indent=2) + "\n", encoding="utf-8")
        staged_summary["tickers_completed"].append(member.ticker)

    return staged_summary


def _iter_staged_bundles(raw_dir: Path) -> Iterable[Tuple[Path, Dict[str, Any]]]:
    for meta_path in sorted(raw_dir.rglob("metadata.json")):
        bundle_dir = meta_path.parent
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(meta, dict) and meta.get("form"):
            yield bundle_dir, meta


def extract_phase4_from_staged(
    raw_dir: Path | str,
    snapshot_dir: Path | str,
    *,
    year: int = PHASE4_FISCAL_YEAR_DEFAULT,
    as_of: str = PHASE4_AS_OF_DEFAULT,
    cohort: Sequence[CohortIssuer] = PHASE4_STRATIFIED_COHORT_15,
    include_stress_controls: bool = False,
) -> Dict[str, Any]:
    """Run single-pass chunking & extraction over staged Phase 4 filings into Parquet."""
    base_raw = Path(raw_dir)
    snap_dir = Path(snapshot_dir)
    snap_dir.mkdir(parents=True, exist_ok=True)
    ckpt_path = snap_dir / "extract_checkpoint.json"
    processed_dirs: Set[str] = set()
    if ckpt_path.is_file():
        processed_dirs = set(json.loads(ckpt_path.read_text(encoding="utf-8")).get("completed_dirs", []))

    cohort_by_ticker = {c.ticker.upper(): c for c in cohort}
    segmenter = FinancialSectionSegmenter(max_tokens=800, overlap_tokens=120)

    nodes_by_id: Dict[str, Dict[str, Any]] = {}
    edges_out: List[Dict[str, Any]] = []
    chunks_out: List[Dict[str, Any]] = []

    if (snap_dir / "nodes.parquet").is_file():
        for row in pq.read_table(snap_dir / "nodes.parquet").to_pylist():
            nodes_by_id[str(row["id"])] = row
    if (snap_dir / "edges.parquet").is_file():
        edges_out.extend(pq.read_table(snap_dir / "edges.parquet").to_pylist())
    if (snap_dir / "chunks.parquet").is_file():
        chunks_out.extend(pq.read_table(snap_dir / "chunks.parquet").to_pylist())

    for member in cohort:
        nodes_by_id.setdefault(
            member.company_name,
            {
                "id": member.company_name,
                "label": "Company",
                "ticker": member.ticker,
                "source_hash": None,
                "properties_json": json.dumps({"cik": member.cik, "gics_sector": member.gics_sector}),
            },
        )

    for bundle_dir, meta in _iter_staged_bundles(base_raw):
        rel_key = str(bundle_dir.relative_to(base_raw))
        if rel_key in processed_dirs:
            continue

        ticker = str(meta.get("ticker") or "").upper()
        if cohort_by_ticker and ticker not in cohort_by_ticker:
            continue
        issuer_member: Optional[CohortIssuer] = cohort_by_ticker.get(ticker)
        form_code = normalize_form_type(str(meta.get("form") or ""))
        if not form_code:
            continue
        if not include_stress_controls and form_code in (SECFormType.FORM_4.value, SECFormType.FORM_13F_HR.value):
            continue

        spec = get_form_spec(form_code)
        sec_layer = spec.graph_layer.value if spec is not None else SECGraphLayer.DOMAIN1_OPERATIONAL.value
        acc_num = str(meta.get("accession_number") or bundle_dir.name)
        filing_date_str = str(meta.get("filing_date") or f"{year}-06-30")
        acceptance_dt = meta.get("acceptance_datetime")
        session_date, known_at_utc, _ = actionable_session(
            acceptance_dt,
            fallback_doc_date=filing_date_str or None,
        )
        valid_from_iso = session_date.isoformat() if session_date else filing_date_str
        known_at_iso = known_at_utc.isoformat() if known_at_utc else None

        filing_meta = FilingMetadata(
            cik=str(meta.get("cik") or (issuer_member.cik if issuer_member else "0000000000")),
            ticker=ticker,
            company_name=str(meta.get("company_name") or (issuer_member.company_name if issuer_member else ticker)),
            form_type=form_code,
            period=str(meta.get("report_date") or filing_date_str),
            filing_date=filing_date_str,
            accession_number=acc_num,
        )

        for txt_path in sorted(bundle_dir.glob("*.txt")):
            raw_text = txt_path.read_text(encoding="utf-8").strip()
            if not raw_text:
                continue
            section_name = txt_path.stem.replace("_", " ").title()
            raw_chunks = segmenter.segment_filing(raw_text, filing_meta, default_section_name=section_name)
            for c in raw_chunks:
                chunks_out.append(
                    {
                        "chunk_id": c.chunk_id,
                        "doc_id": acc_num,
                        "source_type": "sec_filing",
                        "cik": filing_meta.cik,
                        "section": c.section_name,
                        "char_start": c.start_char,
                        "char_end": c.end_char,
                        "text": c.text,
                        "valid_from": valid_from_iso,
                        "known_at": known_at_iso,
                        "form_type": form_code,
                        "sec_graph_layer": sec_layer,
                    }
                )
            for chunk in rank_salient_chunks(raw_chunks):
                try:
                    extracted = extract_sec_relationships(
                        chunk.text,
                        source_id=f"{acc_num}:{txt_path.stem}",
                        doc_id=acc_num,
                        cik=filing_meta.cik,
                        ticker=ticker,
                        company_name=filing_meta.company_name,
                        form_type=form_code,
                        filing_date=filing_date_str,
                        section_name=chunk.section_name,
                        gics_sector=(issuer_member.gics_sector if issuer_member else None),
                    )
                except Exception as exc:
                    logger.warning("Skipping quarantined Phase 4 chunk %s: %s", chunk.chunk_id, exc)
                    continue

                for node in extracted.get("nodes") or []:
                    nid = str(node.get("id") or "").strip()
                    if nid and nid not in nodes_by_id:
                        nodes_by_id[nid] = {
                            "id": nid,
                            "label": str(node.get("label") or "Company"),
                            "ticker": node.get("ticker"),
                            "source_hash": acc_num,
                            "properties_json": json.dumps(node.get("properties") or {}),
                        }
                for edge in extracted.get("edges") or []:
                    src = str(edge.get("source") or "").strip()
                    tgt = str(edge.get("target") or "").strip()
                    rel = str(edge.get("type") or "SUPPLIES_TO").strip().upper()
                    if not src or not tgt:
                        continue
                    eprops = dict(edge.get("properties") or {})
                    eprops["form_type"] = form_code
                    eprops["sec_graph_layer"] = sec_layer
                    eprops["valid_from"] = valid_from_iso
                    eprops["known_at"] = known_at_iso
                    eprops["evidence_chunk_ids"] = [chunk.chunk_id]
                    eprops["evidence_status"] = "chunked"
                    edges_out.append(
                        {
                            "source_id": src,
                            "target_id": tgt,
                            "rel_type": rel,
                            "source_hash": acc_num,
                            "properties_json": json.dumps(eprops),
                        }
                    )

        processed_dirs.add(rel_key)
        ckpt_path.write_text(
            json.dumps({"completed_dirs": sorted(processed_dirs)}, indent=2) + "\n",
            encoding="utf-8",
        )

    return write_phase4_parquet_snapshot(
        snap_dir,
        list(nodes_by_id.values()),
        edges_out,
        chunks_out,
        metadata={"year": year, "as_of": as_of, "cohort_size": len(cohort), "mode": "staged_extract"},
    )


def build_mock_phase4_snapshot(
    snapshot_dir: Path | str,
    queries_out_path: Path | str,
    *,
    as_of: str = PHASE4_AS_OF_DEFAULT,
    include_stress_controls: bool = True,
) -> Dict[str, Any]:
    """Deterministically build a 15-issuer multi-form Parquet snapshot + 30 verified gold queries (ADR-00052)."""
    nodes: List[Dict[str, Any]] = []
    edges: List[Dict[str, Any]] = []
    chunks: List[Dict[str, Any]] = []
    gold_rows: List[Dict[str, Any]] = []

    for member in PHASE4_STRATIFIED_COHORT_15:
        nodes.append(
            {
                "id": member.company_name,
                "label": "Company",
                "ticker": member.ticker,
                "source_hash": None,
                "properties_json": json.dumps(
                    {
                        "cik": member.cik,
                        "gics_sector": member.gics_sector,
                        "is_foreign": member.is_foreign,
                    }
                ),
            }
        )

    def _add_record(
        *,
        src: str,
        tgt: str,
        rel_type: str,
        form_type: str,
        doc_id: str,
        cik: str,
        section: str,
        valid_from: str,
        text: str,
        share: float = 0.25,
        buffer_days: float = 30.0,
        provenance: str = "EXTRACTED_QUANTITATIVE",
        ticker_hint: Optional[str] = None,
        query_prompt: Optional[str] = None,
    ) -> str:
        spec = get_form_spec(form_type)
        norm_form = normalize_form_type(form_type)
        layer = spec.graph_layer.value if spec is not None else SECGraphLayer.DOMAIN1_OPERATIONAL.value
        chunk_id = f"{doc_id}#{section.lower().replace(' ', '_')}:c001"
        chunks.append(
            {
                "chunk_id": chunk_id,
                "doc_id": doc_id,
                "source_type": "sec_filing",
                "cik": cik,
                "section": section,
                "char_start": 0,
                "char_end": len(text),
                "text": text,
                "valid_from": valid_from,
                "known_at": f"{valid_from}T14:00:00+00:00",
                "form_type": norm_form,
                "sec_graph_layer": layer,
            }
        )
        edges.append(
            {
                "source_id": src,
                "target_id": tgt,
                "rel_type": rel_type,
                "source_hash": doc_id,
                "properties_json": json.dumps(
                    {
                        "form_type": norm_form,
                        "sec_graph_layer": layer,
                        "valid_from": valid_from,
                        "share": share,
                        "buffer_days": buffer_days,
                        "param_provenance": provenance,
                        "evidence_status": "chunked",
                        "evidence_chunk_ids": [chunk_id],
                    }
                ),
            }
        )
        if query_prompt:
            qid = f"Q{len(gold_rows) + 1:03d}"
            gold_rows.append(
                {
                    "query_id": qid,
                    "query": query_prompt,
                    "relevant_chunk_ids": [chunk_id],
                    "target_ticker": ticker_hint,
                    "form_types": [norm_form],
                }
            )
        return chunk_id

    # Seed realistic multi-sector operational edges across Phases 1, 2a, 2b, 2c-i, 2c-ii, and 2d
    records_spec: List[Dict[str, Any]] = [
        # Core 10-K / 10-K/A / 10-Q / 8-K across sectors
        dict(
            src="Taiwan Semiconductor Manufacturing Company Limited",
            tgt="Apple Inc.",
            rel_type="SUPPLIES_TO",
            form_type="10-K",
            doc_id="0000320193-24-000123",
            cik="0000320193",
            section="Item 1 Business",
            valid_from="2024-11-01",
            share=0.65,
            buffer_days=28.0,
            ticker_hint="AAPL",
            text="Apple Inc. relies on Taiwan Semiconductor Manufacturing Company Limited as sole-source foundry for 3nm custom silicon wafers with 28 days of buffer inventory.",
            query_prompt="Apple sole-source 3nm wafer foundry supplier and inventory buffer days",
        ),
        dict(
            src="ASML Holding N.V.",
            tgt="Taiwan Semiconductor Manufacturing Company Limited",
            rel_type="SUPPLIES_TO",
            form_type="20-F",
            doc_id="0001046179-24-000045",
            cik="0001046179",
            section="Item 4 Company Info",
            valid_from="2024-04-18",
            share=0.80,
            buffer_days=45.0,
            ticker_hint="TSM",
            text="TSMC procures extreme ultraviolet EUV lithography scanners exclusively from ASML Holding N.V. in Veldhoven for advanced fab nodes.",
            query_prompt="EUV lithography equipment vendor supplying TSMC advanced wafer fabs",
        ),
        dict(
            src="ASML Holding N.V.",
            tgt="Apple Inc.",
            rel_type="SUPPLIES_TO",
            form_type="20-F",
            doc_id="0000937966-24-000020",
            cik="0000937966",
            section="Item 3D Risk Factors",
            valid_from="2024-02-15",
            share=0.35,
            buffer_days=40.0,
            ticker_hint="ASML",
            text="ASML Holding N.V. Dutch export license restrictions on EUV lithography tools affect downstream smartphone and AI silicon schedules.",
            query_prompt="ASML Dutch export control risks on EUV lithography shipments",
        ),
        dict(
            src="Taiwan Semiconductor Manufacturing Company Limited",
            tgt="Amazon.com, Inc.",
            rel_type="SUPPLIES_TO",
            form_type="6-K",
            doc_id="0001046179-24-000099",
            cik="0001046179",
            section="Exhibit 99.1",
            valid_from="2024-04-04",
            share=0.30,
            buffer_days=21.0,
            ticker_hint="TSM",
            text="Hualien Taiwan earthquake caused temporary cleanroom inspection shutdown across TSMC advanced logic lines serving cloud accelerator chips.",
            query_prompt="Taiwan earthquake fab inspection disruption impacting TSMC cloud accelerator production",
        ),
        dict(
            src="Novo Nordisk A/S",
            tgt="UnitedHealth Group Incorporated",
            rel_type="SUPPLIES_TO",
            form_type="20-F",
            doc_id="0000353278-24-000018",
            cik="0000353278",
            section="Item 4 Company Info",
            valid_from="2024-02-05",
            share=0.30,
            buffer_days=35.0,
            ticker_hint="NVO",
            text="Novo Nordisk A/S GLP-1 sterile fill-finish capacity in Denmark supplies U.S. pharmacy benefit networks including OptumRx and UnitedHealth.",
            query_prompt="Novo Nordisk GLP-1 sterile fill-finish supply for UnitedHealth OptumRx",
        ),
        dict(
            src="Novo Nordisk A/S",
            tgt="UnitedHealth Group Incorporated",
            rel_type="CONTRACTS_WITH",
            form_type="10-K",
            doc_id="0000731766-24-000051",
            cik="0000731766",
            section="Exhibit 10",
            valid_from="2024-02-28",
            share=0.22,
            buffer_days=30.0,
            ticker_hint="UNH",
            text="UnitedHealth OptumRx pharmacy benefit management agreement covers biologics rebate tiers and cold-chain specialty distribution.",
            query_prompt="UnitedHealth OptumRx pharmacy benefit management biologics contract terms",
        ),
        dict(
            src="Enbridge Inc.",
            tgt="Exxon Mobil Corporation",
            rel_type="TRANSPORTS_FOR",
            form_type="40-F",
            doc_id="0000895728-24-000015",
            cik="0000895728",
            section="Annual Information Form",
            valid_from="2024-02-12",
            share=0.40,
            buffer_days=14.0,
            ticker_hint="ENB",
            text="Enbridge Inc. Mainline crude oil pipeline system delivers Canadian heavy crude feedstock directly to Exxon Mobil Gulf Coast and Midwest refineries.",
            query_prompt="Enbridge Mainline pipeline crude oil deliveries to Exxon Mobil refineries",
        ),
        dict(
            src="Enbridge Inc.",
            tgt="Exxon Mobil Corporation",
            rel_type="CONTRACTS_WITH",
            form_type="6-K",
            doc_id="0000895728-24-000077",
            cik="0000895728",
            section="Exhibit 99.1",
            valid_from="2024-07-11",
            share=0.25,
            buffer_days=10.0,
            ticker_hint="ENB",
            text="Enbridge Line 5 integrity inspection forced a temporary flow curtailment impacting Midwest refinery crude slate nominations.",
            query_prompt="Enbridge Line 5 pipeline curtailment affecting Midwest refinery feedstocks",
        ),
        dict(
            src="Exxon Mobil Corporation",
            tgt="The Procter & Gamble Company",
            rel_type="SUPPLIES_TO",
            form_type="10-K",
            doc_id="0000034088-24-000030",
            cik="0000034088",
            section="Item 1 Business",
            valid_from="2024-02-22",
            share=0.20,
            buffer_days=25.0,
            ticker_hint="XOM",
            text="Exxon Mobil petrochemical crackers in Baytown and Baton Rouge supply linear alpha olefins and polypropylene resin for consumer packaging.",
            query_prompt="Exxon Mobil petrochemical resin supply for Procter and Gamble packaging",
        ),
        dict(
            src="Linde plc",
            tgt="Taiwan Semiconductor Manufacturing Company Limited",
            rel_type="SUPPLIES_TO",
            form_type="10-K",
            doc_id="0001707925-24-000019",
            cik="0001707925",
            section="Item 1 Business",
            valid_from="2024-02-27",
            share=0.45,
            buffer_days=18.0,
            ticker_hint="LIN",
            text="Linde plc operates on-site ultra-high-purity nitrogen and neon cryogenic air separation plants dedicated to semiconductor wafer fabs.",
            query_prompt="Linde ultra-high-purity nitrogen cryogenic plants serving wafer fabs",
        ),
        dict(
            src="Linde plc",
            tgt="Exxon Mobil Corporation",
            rel_type="SUPPLIES_TO",
            form_type="10-Q",
            doc_id="0001707925-24-000088",
            cik="0001707925",
            section="Part I Item 2 MDA",
            valid_from="2024-10-31",
            share=0.28,
            buffer_days=20.0,
            ticker_hint="LIN",
            text="Linde Gulf Coast hydrogen pipeline network supplies Gulf Coast refineries under long-term take-or-pay industrial gas agreements.",
            query_prompt="Linde Gulf Coast hydrogen pipeline take-or-pay refinery supply",
        ),
        dict(
            src="Linde plc",
            tgt="Apple Inc.",
            rel_type="SUPPLIES_TO",
            form_type="SD",
            doc_id="0001707925-24-000112",
            cik="0001707925",
            section="Conflict Minerals Summary",
            valid_from="2024-05-30",
            share=0.12,
            buffer_days=30.0,
            ticker_hint="LIN",
            text="Form SD 3TG Conflict Minerals Disclosure identifies tungsten and tantalum catalyst refiners sourced across Rwanda and Indonesia.",
            query_prompt="Linde Form SD 3TG conflict minerals tungsten and tantalum sourcing countries",
        ),
        dict(
            src="GE Aerospace",
            tgt="Amazon.com, Inc.",
            rel_type="SUPPLIES_TO",
            form_type="10",
            doc_id="0000040545-24-000011",
            cik="0000040545",
            section="Information Statement TSA",
            valid_from="2024-03-14",
            share=0.18,
            buffer_days=24.0,
            ticker_hint="GE",
            text="Form 10 Spin-Off Transition Services Agreement (TSA) governs shared turbine testing facilities, ERP IT hosting, and logistics for 24 months.",
            query_prompt="GE Form 10 spin-off Transition Services Agreement shared plants and IT hosting",
        ),
        dict(
            src="NextEra Energy, Inc.",
            tgt="GE Aerospace",
            rel_type="SUPPLIES_TO",
            form_type="10-K",
            doc_id="0000753308-24-000042",
            cik="0000753308",
            section="Exhibit 10",
            valid_from="2024-02-16",
            share=0.22,
            buffer_days=15.0,
            ticker_hint="NEE",
            text="NextEra Energy utility Power Purchase Agreement (PPA) and grid substation interconnection supplies renewable power to industrial manufacturing sites.",
            query_prompt="NextEra Energy utility Power Purchase Agreement grid substation supply",
        ),
        dict(
            src="Prologis, Inc.",
            tgt="Amazon.com, Inc.",
            rel_type="LEASES_TO",
            form_type="10-K",
            doc_id="0001045609-24-000033",
            cik="0001045609",
            section="Item 2 Properties",
            valid_from="2024-02-14",
            share=0.25,
            buffer_days=12.0,
            ticker_hint="PLD",
            text="Prologis Item 2 Properties schedule details 18 million square feet of automated fulfillment logistics centers leased to Amazon near major ports.",
            query_prompt="Prologis Item 2 automated port fulfillment logistics warehouses leased to Amazon",
        ),
        dict(
            src="Verizon Communications Inc.",
            tgt="Prologis, Inc.",
            rel_type="PROVIDES_NETWORK",
            form_type="10-K",
            doc_id="0000732712-24-000064",
            cik="0000732712",
            section="Item 1C Cybersecurity",
            valid_from="2024-02-09",
            share=0.15,
            buffer_days=10.0,
            ticker_hint="VZ",
            text="Verizon Item 1C Cybersecurity and private 5G enterprise network infrastructure connects automated port warehouse robotics and telemetry.",
            query_prompt="Verizon private 5G network and Item 1C cybersecurity warehouse telemetry",
        ),
        dict(
            src="The Procter & Gamble Company",
            tgt="Amazon.com, Inc.",
            rel_type="SUPPLIES_TO",
            form_type="10-Q",
            doc_id="0000080424-24-000072",
            cik="0000080424",
            section="Part I Item 2 MDA",
            valid_from="2024-10-22",
            share=0.19,
            buffer_days=26.0,
            ticker_hint="PG",
            text="Procter and Gamble e-commerce channel inventory replenishment relies on dedicated direct-ship fulfillment pallets across North America.",
            query_prompt="Procter and Gamble North America e-commerce direct-ship inventory replenishment",
        ),
        dict(
            src="JPMorgan Chase & Co.",
            tgt="Amazon.com, Inc.",
            rel_type="FINANCES",
            form_type="10-K",
            doc_id="0000019617-24-000081",
            cik="0000019617",
            section="Item 7 MDA",
            valid_from="2024-02-16",
            share=0.14,
            buffer_days=5.0,
            ticker_hint="JPM",
            text="JPMorgan Chase Item 7 MD&A co-branded card issuing and merchant treasury settlement agreement supports Prime retail checkout volume.",
            query_prompt="JPMorgan Chase Item 7 co-branded card issuing and treasury settlement for Amazon",
        ),
        dict(
            src="JPMorgan Chase & Co.",
            tgt="GE Aerospace",
            rel_type="BOARD_INTERLOCK",
            form_type="DEF 14A",
            doc_id="0000019617-24-000144",
            cik="0000019617",
            section="Governance Board Interlocks",
            valid_from="2024-04-08",
            share=0.05,
            buffer_days=0.0,
            provenance="DEFAULT_CONSERVATIVE_BOUND",
            ticker_hint="JPM",
            text="DEF 14A Board of Directors biography notes shared independent directorship and Item 404 credit facility review with GE Aerospace.",
            query_prompt="JPMorgan DEF 14A board of directors interlock with GE Aerospace",
        ),
        dict(
            src="Amazon.com, Inc.",
            tgt="Apple Inc.",
            rel_type="PROVIDES_CLOUD",
            form_type="10-K/A",
            doc_id="0001018724-24-000115",
            cik="0001018724",
            section="Item 1 Business",
            valid_from="2024-03-08",
            share=0.16,
            buffer_days=14.0,
            ticker_hint="AMZN",
            text="Amazon Web Services cloud infrastructure and Exhibit 21 subsidiary schedule detail global data center regions supporting device services.",
            query_prompt="Amazon 10-K/A AWS data center regions and Exhibit 21 subsidiary schedule",
        ),
        dict(
            src="Verizon Communications Inc.",
            tgt="Apple Inc.",
            rel_type="DISTRIBUTES_FOR",
            form_type="8-K",
            doc_id="0000732712-24-000150",
            cik="0000732712",
            section="Item 8.01 Other Events",
            valid_from="2024-09-18",
            share=0.22,
            buffer_days=15.0,
            ticker_hint="VZ",
            text="Verizon Form 8-K Exhibit 99.1 discloses smartphone supply allocation constraints delaying carrier fulfillment across 5G flagship tiers.",
            query_prompt="Verizon Form 8-K Exhibit 99.1 flagship smartphone supply allocation delay",
        ),
        dict(
            src="Exxon Mobil Corporation",
            tgt="Linde plc",
            rel_type="SUPPLIES_TO",
            form_type="S-4",
            doc_id="0000034088-24-000201",
            cik="0000034088",
            section="Merger Summary Exhibit 2",
            valid_from="2024-05-02",
            share=0.21,
            buffer_days=20.0,
            ticker_hint="XOM",
            text="Form S-4 and Exhibit 2 Plan of Merger outline FTC antitrust divestiture of Permian carbon dioxide pipeline spurs and hydrogen off-take.",
            query_prompt="Exxon Mobil Form S-4 Exhibit 2 FTC antitrust pipeline divestiture",
        ),
        dict(
            src="UnitedHealth Group Incorporated",
            tgt="Novo Nordisk A/S",
            rel_type="CONTRACTS_WITH",
            form_type="8-K",
            doc_id="0000731766-24-000190",
            cik="0000731766",
            section="Item 1.05 Cybersecurity",
            valid_from="2024-02-21",
            share=0.27,
            buffer_days=7.0,
            ticker_hint="UNH",
            text="UnitedHealth Form 8-K Item 1.05 Material Cybersecurity Incident disrupted Change Healthcare pharmacy claims clearinghouse routing.",
            query_prompt="UnitedHealth Form 8-K Item 1.05 Change Healthcare cybersecurity outage",
        ),
        dict(
            src="Apple Inc.",
            tgt="Verizon Communications Inc.",
            rel_type="SUPPLIES_TO",
            form_type="8-K/A",
            doc_id="0000320193-24-000202",
            cik="0000320193",
            section="Item 1.01 Material Agreement",
            valid_from="2024-09-25",
            share=0.24,
            buffer_days=20.0,
            ticker_hint="AAPL",
            text="Apple Form 8-K/A Item 1.01 amendment updates carrier modem chipset launch volume commitments and North American allocation schedules.",
            query_prompt="Apple Form 8-K/A amended carrier launch volume commitment schedule",
        ),
        dict(
            src="The Procter & Gamble Company",
            tgt="Prologis, Inc.",
            rel_type="CONTRACTS_WITH",
            form_type="10-Q/A",
            doc_id="0000080424-24-000199",
            cik="0000080424",
            section="Part II Item 1A Risk Factors",
            valid_from="2024-11-05",
            share=0.17,
            buffer_days=18.0,
            ticker_hint="PG",
            text="Procter and Gamble Form 10-Q/A clarifies East Coast port strike warehouse drayage bottlenecks affecting imported surfactant feedstocks.",
            query_prompt="Procter and Gamble 10-Q/A East Coast port drayage bottleneck surfactants",
        ),
        dict(
            src="NextEra Energy, Inc.",
            tgt="Prologis, Inc.",
            rel_type="SUPPLIES_TO",
            form_type="10-Q",
            doc_id="0000753308-24-000160",
            cik="0000753308",
            section="Part I Item 2 MDA",
            valid_from="2024-07-26",
            share=0.15,
            buffer_days=14.0,
            ticker_hint="NEE",
            text="NextEra Energy rooftop microgrid solar installations power Prologis cold-storage distribution depots in Florida and Texas.",
            query_prompt="NextEra Energy microgrid solar supply for Prologis cold-storage depots",
        ),
        dict(
            src="GE Aerospace",
            tgt="NextEra Energy, Inc.",
            rel_type="SUPPLIES_TO",
            form_type="10-K/A",
            doc_id="0000040545-24-000171",
            cik="0000040545",
            section="Item 1A Risk Factors",
            valid_from="2024-03-29",
            share=0.31,
            buffer_days=22.0,
            ticker_hint="GE",
            text="GE Form 10-K/A highlights specialized high-voltage transformer lead-time delays and turbine blade nickel alloy bottlenecks.",
            query_prompt="GE 10-K/A high-voltage transformer lead times and nickel alloy bottleneck",
        ),
        dict(
            src="ASML Holding N.V.",
            tgt="Linde plc",
            rel_type="PURCHASES_FROM",
            form_type="6-K",
            doc_id="0000937966-24-000131",
            cik="0000937966",
            section="Exhibit 99.1",
            valid_from="2024-07-17",
            share=0.23,
            buffer_days=30.0,
            ticker_hint="ASML",
            text="ASML Form 6-K operational update notes cleanroom laser gas purification commissioning and high-NA EUV tool delivery milestones.",
            query_prompt="ASML Form 6-K high-NA EUV tool delivery and laser gas purification",
        ),
        dict(
            src="Linde plc",
            tgt="The Procter & Gamble Company",
            rel_type="SUPPLIES_TO",
            form_type="NT 10-K",
            doc_id="0001707925-24-000250",
            cik="0001707925",
            section="Part III Narrative",
            valid_from="2024-03-04",
            share=0.11,
            buffer_days=12.0,
            ticker_hint="LIN",
            text="Linde NT 10-K Part III Narrative notes temporary ERP reconciliation delay at European specialty-gas subsidiary without halting deliveries.",
            query_prompt="NT 10-K late filing ERP reconciliation narrative at European gas subsidiary",
        ),
        dict(
            src="GE Aerospace",
            tgt="Exxon Mobil Corporation",
            rel_type="SUPPLIES_TO",
            form_type="25",
            doc_id="0000040545-24-000299",
            cik="0000040545",
            section="Form 25 Delisting",
            valid_from="2024-04-02",
            share=0.10,
            buffer_days=10.0,
            ticker_hint="GE",
            text="Form 25 statutory exchange notice removes legacy preferred debt class under Rule 12d2-2(a) upon spin-off completion while GE Aerospace remains listed.",
            query_prompt="Form 25 Rule 12d2-2(a) statutory delisting notice upon spin-off reorganization",
        ),
    ]

    for rec in records_spec:
        _add_record(**rec)

    if include_stress_controls:
        # Synthetic 13F-HR / Form 4 hub-collapse stress control inside CAPITAL_OWNERSHIP layer
        hub_name = "Vanguard Institutional Holdings Trust"
        nodes.append(
            {
                "id": hub_name,
                "label": "Company",
                "ticker": "VANG",
                "source_hash": None,
                "properties_json": json.dumps({"role": "institutional_hub_control"}),
            }
        )
        for idx, member in enumerate(PHASE4_STRATIFIED_COHORT_15[:11]):
            _add_record(
                src=hub_name,
                tgt=member.company_name,
                rel_type="HOLDS_EQUITY",
                form_type="13F-HR",
                doc_id=f"0009000000-24-000{idx + 1:03d}",
                cik="0000102909",
                section="13F Information Table",
                valid_from="2024-05-15",
                share=0.08,
                buffer_days=0.0,
                provenance="DEFAULT_CONSERVATIVE_BOUND",
                text=f"Form 13F-HR institutional ownership position holding common stock in {member.company_name} ({member.ticker}).",
            )
        _add_record(
            src="Insider Executive Officer",
            tgt="Apple Inc.",
            rel_type="INSIDER_TRADE",
            form_type="4",
            doc_id="0000320193-24-000901",
            cik="0000320193",
            section="Form 4 XML",
            valid_from="2024-06-03",
            share=0.01,
            buffer_days=0.0,
            provenance="DEFAULT_CONSERVATIVE_BOUND",
            text="Form 4 statement of beneficial ownership sale under Rule 10b5-1 trading plan.",
        )

    q_path = Path(queries_out_path)
    q_path.parent.mkdir(parents=True, exist_ok=True)
    q_path.write_text(
        "\n".join(json.dumps(r) for r in gold_rows) + "\n",
        encoding="utf-8",
    )

    parsed_gold = [
        GoldQueryCase(
            query_id=r["query_id"],
            query=r["query"],
            relevant_chunk_ids=tuple(r["relevant_chunk_ids"]),
            target_ticker=r["target_ticker"],
            form_types=tuple(r["form_types"]),
        )
        for r in gold_rows
    ]
    validation = validate_gold_queries_against_chunks(parsed_gold, chunks)
    manifest = write_phase4_parquet_snapshot(
        snapshot_dir,
        nodes,
        edges,
        chunks,
        metadata={
            "as_of": as_of,
            "cohort_size": len(PHASE4_STRATIFIED_COHORT_15),
            "include_stress_controls": include_stress_controls,
            "mode": "mock_extract",
            "gold_query_validation": validation,
        },
    )
    return {
        "status": "ok",
        "snapshot_dir": str(snapshot_dir),
        "queries_out": str(q_path),
        "manifest": manifest,
        "gold_query_validation": validation,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build Phase 4 Stratified 15-Issuer KG Ablation Snapshot (ADR-00052)."
    )
    parser.add_argument(
        "--stage-only",
        action="store_true",
        help="Harvest SEC EDGAR filings for the 15-issuer cohort into --raw-dir without extraction.",
    )
    parser.add_argument(
        "--extract-from-staged",
        action="store_true",
        help="Run single-pass local extraction over staged filings in --raw-dir into Parquet.",
    )
    parser.add_argument(
        "--mock-extract",
        action="store_true",
        help="Deterministically build a 15-issuer multi-form Parquet snapshot & 30 gold queries offline.",
    )
    parser.add_argument(
        "--include-stress-controls",
        action="store_true",
        help="Include Form 4 / 13F-HR ownership hub-collapse controls in the snapshot.",
    )
    parser.add_argument(
        "--raw-dir",
        type=str,
        default=str(DEFAULT_RAW_DIR),
        help="Directory for staged SEC filings and stage_checkpoint.json.",
    )
    parser.add_argument(
        "--snapshot-dir",
        type=str,
        default=str(DEFAULT_SNAPSHOT_DIR),
        help="Output directory for nodes.parquet, edges.parquet, chunks.parquet.",
    )
    parser.add_argument(
        "--queries-out",
        type=str,
        default=str(DEFAULT_QUERIES_OUT),
        help="Output JSONL path for verified gold queries (used by --mock-extract).",
    )
    parser.add_argument(
        "--year",
        type=int,
        default=PHASE4_FISCAL_YEAR_DEFAULT,
        help="Target fiscal year for cohort harvesting (default: 2024).",
    )
    parser.add_argument(
        "--as-of",
        type=str,
        default=PHASE4_AS_OF_DEFAULT,
        help="Point-in-Time historical evaluation cutoff date YYYY-MM-DD (default: 2025-06-30).",
    )
    parser.add_argument(
        "--tickers",
        type=str,
        default=None,
        help="Optional comma-separated subset of cohort tickers to run.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    selected_tickers = [t.strip() for t in args.tickers.split(",") if t.strip()] if args.tickers else None
    cohort = _select_cohort(selected_tickers)
    out: Dict[str, Any] = {}

    if args.mock_extract:
        out = build_mock_phase4_snapshot(
            Path(args.snapshot_dir),
            Path(args.queries_out),
            as_of=args.as_of,
            include_stress_controls=bool(args.include_stress_controls),
        )
    else:
        run_stage = bool(args.stage_only) or not bool(args.extract_from_staged)
        run_extract = bool(args.extract_from_staged) or not bool(args.stage_only)
        if run_stage:
            out["stage"] = stage_phase4_cohort(
                Path(args.raw_dir),
                year=int(args.year),
                cohort=cohort,
                include_stress_controls=bool(args.include_stress_controls),
            )
        if run_extract:
            out["extract"] = extract_phase4_from_staged(
                Path(args.raw_dir),
                Path(args.snapshot_dir),
                year=int(args.year),
                as_of=args.as_of,
                cohort=cohort,
                include_stress_controls=bool(args.include_stress_controls),
            )

    print(json.dumps(out, indent=2))
    return 0


__all__ = [
    "CohortIssuer",
    "PHASE4_AS_OF_DEFAULT",
    "PHASE4_FISCAL_YEAR_DEFAULT",
    "PHASE4_STRATIFIED_COHORT_15",
    "build_mock_phase4_snapshot",
    "extract_phase4_from_staged",
    "main",
    "stage_phase4_cohort",
    "write_phase4_parquet_snapshot",
]


if __name__ == "__main__":
    raise SystemExit(main())
