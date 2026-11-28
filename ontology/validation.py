"""
Ontological Axiom Validation & Quality Guardrails.

Academic Foundations:
- W3C Shapes Constraint Language (SHACL) / Semantic Web Integrity Axioms
- Studer, R., Benjamins, V. R., & Fensel, D. (1998): "Knowledge Engineering: Principles and Methods"

Implements the formal axiomatic guards ensuring knowledge graph integrity:
1. Ontological Specificity Guard: Abstract noun/pronoun stoplist (Company, Management, Customer)
2. Domain & Range Axiom Checking: Directional orientation correction
3. Multi-Source Provenance Weighting & Epistemic Confidence Calibration
4. Corporate Ownership Acyclicity: DFS Cycle Breaker enforcing DAG properties
5. Temporal Epistemic Validity: Interval consistency (valid_from <= valid_to) & terminal event state transitions
6. Degree Anomaly & Hallucination Circuit Breaker (Quarantine Queue)
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
import json
import logging
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Set, Tuple

from ontology.alignment import canonicalize_symmetric_edge
from ontology.schema import LABEL_NORMALIZATION_MAP, ONTOLOGY_SCHEMA, PREDICATE_ALIASES

logger = logging.getLogger("ontology_validation")

# ----------------------------------------------------------------------
# 1. Ontological Specificity Guard (Generic Noun Stoplist)
# ----------------------------------------------------------------------
GENERIC_NOUN_STOPLIST: Set[str] = {
    "the company", "the customer", "the customers", "our customer", "our customers",
    "the supplier", "the suppliers", "our supplier", "our suppliers",
    "management", "the registrant", "registrant", "the vendor", "the vendors",
    "third party", "third parties", "third-party supplier", "third-party vendor",
    "certain customers", "certain suppliers", "certain vendors",
    "the manufacturer", "the manufacturers", "our manufacturer",
    "our subsidiaries", "its subsidiaries", "certain subsidiaries", "unnamed counterparty",
    "competitors", "our competitors", "the industry", "the market",
    "foreign governments", "regulatory bodies", "various clients",
    "all customers", "key suppliers", "major customer", "sole source",
    "its affiliates", "our affiliates", "this company",
}

_PRONOUN_PLACEHOLDERS: Set[str] = {
    "it", "they", "them", "their", "theirs", "we", "us", "its", "our", "ours",
}

_ANONYMIZED_COUNTERPARTY_RE = re.compile(
    r"^(?:customer|supplier|vendor|client|partner|manufacturer|distributor|counterparty|oem|buyer|seller|competitor)"
    r"\s+(?:#|no\.?\s*)?(?:[a-z]|\d{1,2}|[a-z]\d|\d[a-z])$",
    re.IGNORECASE,
)

_INDEFINITE_ROLE_DESCRIPTOR_RE = re.compile(
    r"^(?:a|an|the|our|one|one\s+of\s+our|several|various|certain|unnamed|multiple|other|"
    r"leading|major|primary|principal|sole|key|largest|significant|external|third[- ]party)\s+"
    r".*\b(?:supplier|customer|vendor|partner|manufacturer|foundry|distributor|client|competitor|counterparty)s?$",
    re.IGNORECASE,
)

_ROLE_CORPORATE_SUFFIX_RE = re.compile(
    r"\b(?:inc|corp|corporation|co|company|ltd|limited|llc|lp|llp|plc|gmbh|ag|sa|nv|bv|holdings|group)\b",
    re.IGNORECASE,
)

_TICKER_OR_CIK_SIGNAL_RE = re.compile(
    r"(?:\([A-Z]{1,5}\)|\bCIK\s*[:#]?\s*\d{6,10}\b)",
)


def is_generic_placeholder(name: Optional[str]) -> bool:
    """
    Check if an entity name is an abstract pronoun, SEC ASC 280 anonymized counterparty,
    or indefinite role descriptor rather than a discrete instantiable entity.
    """
    if not name or not str(name).strip():
        return False
    raw = str(name).strip()
    norm = raw.lower()
    norm_clean = " ".join("".join(c for c in norm if c.isalnum() or c.isspace()).split())
    if not norm_clean:
        return False

    if norm_clean in GENERIC_NOUN_STOPLIST or norm in GENERIC_NOUN_STOPLIST:
        return True

    # Pronouns (preserve uppercase 2-letter equity tickers like 'IT')
    if norm_clean in _PRONOUN_PLACEHOLDERS and not (len(raw) <= 3 and raw.isupper()):
        return True

    if norm_clean.startswith("certain ") or norm_clean.startswith("various ") or norm_clean.startswith("unnamed "):
        return True

    # SEC ASC 280 anonymized designations (e.g. 'Customer A', 'Supplier X', 'Vendor 1', 'Client #2')
    if _ANONYMIZED_COUNTERPARTY_RE.match(norm_clean) or _ANONYMIZED_COUNTERPARTY_RE.match(raw):
        return True

    # Indefinite / possessive role phrases lacking corporate suffix or ticker/CIK signal
    if (
        _INDEFINITE_ROLE_DESCRIPTOR_RE.match(norm_clean)
        and not _ROLE_CORPORATE_SUFFIX_RE.search(norm_clean)
        and not _TICKER_OR_CIK_SIGNAL_RE.search(raw)
    ):
        return True

    return False


# ----------------------------------------------------------------------
# 2. Domain & Range Axiom Validator with Auto-Orientation
# ----------------------------------------------------------------------
def validate_and_orient_triple(
    src_id: str,
    src_label: str,
    tgt_id: str,
    tgt_label: str,
    rel_type: str,
    *,
    strict: bool = True,
) -> Optional[Tuple[str, str, str, str, str]]:
    """
    Validate relationship schema against domain and range ontology axioms.
    Maps PREDICATE_ALIASES first, auto-orients inverted triples where unambiguous,
    and rejects off-ontology predicates when strict=True.

    Returns:
        (canonical_src, canonical_src_label, canonical_tgt, canonical_tgt_label, canonical_rel)
        or None if the triple is fundamentally incompatible with the ontology schema.
    """
    clean_rel = rel_type.strip().upper()
    raw_src_lbl = (src_label or "ENTITY").strip().upper()
    raw_tgt_lbl = (tgt_label or "ENTITY").strip().upper()
    src_lbl = LABEL_NORMALIZATION_MAP.get(raw_src_lbl, raw_src_lbl)
    tgt_lbl = LABEL_NORMALIZATION_MAP.get(raw_tgt_lbl, raw_tgt_lbl)

    if clean_rel in PREDICATE_ALIASES:
        canonical_rel, should_swap = PREDICATE_ALIASES[clean_rel]
        clean_rel = canonical_rel
        if should_swap:
            src_id, tgt_id = tgt_id, src_id
            src_lbl, tgt_lbl = tgt_lbl, src_lbl

    if clean_rel not in ONTOLOGY_SCHEMA:
        if strict:
            logger.debug(
                "Rejecting off-ontology predicate under strict gate: (%s:%s)-[:%s]->(%s:%s)",
                src_id,
                src_lbl,
                clean_rel,
                tgt_id,
                tgt_lbl,
            )
            return None
        return (src_id, src_lbl, tgt_id, tgt_lbl, clean_rel)

    valid_srcs, valid_tgts, is_symmetric = ONTOLOGY_SCHEMA[clean_rel]

    # Check forward validity
    is_src_valid = src_lbl in valid_srcs
    is_tgt_valid = tgt_lbl in valid_tgts

    if is_src_valid and is_tgt_valid:
        return (src_id, src_lbl, tgt_id, tgt_lbl, clean_rel)

    # Check if triple is inverted (e.g. Company -> CEO_OF -> Person)
    is_inverted_src_valid = tgt_lbl in valid_srcs
    is_inverted_tgt_valid = src_lbl in valid_tgts

    if is_inverted_src_valid and is_inverted_tgt_valid:
        logger.debug(f"Auto-orienting inverted triple: ({src_id}:{src_lbl})-[:{clean_rel}]->({tgt_id}:{tgt_lbl})")
        return (tgt_id, tgt_lbl, src_id, src_lbl, clean_rel)

    # Handle unresolved generic ENTITY typologies for asymmetric relations
    person_relations = {"CEO_OF", "EXECUTIVE_OF", "DIRECTOR_OF", "INSIDER_OF"}
    if src_lbl == "ENTITY" and tgt_lbl == "ENTITY":
        if clean_rel in person_relations:
            return (src_id, "Person", tgt_id, "Company", clean_rel)
        inferred_src = next(iter(valid_srcs)).title()
        inferred_tgt = next(iter(valid_tgts)).title()
        return (src_id, inferred_src, tgt_id, inferred_tgt, clean_rel)

    if clean_rel in person_relations:
        if src_lbl == "ENTITY" and tgt_lbl in valid_tgts:
            return (src_id, "Person", tgt_id, tgt_lbl, clean_rel)
        if tgt_lbl == "ENTITY" and src_lbl in valid_tgts:
            return (tgt_id, "Person", src_id, src_lbl, clean_rel)

    if src_lbl == "ENTITY" and is_tgt_valid:
        inferred_src = next(iter(valid_srcs))
        return (src_id, inferred_src.title(), tgt_id, tgt_lbl, clean_rel)

    if tgt_lbl == "ENTITY" and is_src_valid:
        inferred_tgt = next(iter(valid_tgts))
        return (src_id, src_lbl, tgt_id, inferred_tgt.title(), clean_rel)

    if src_lbl == "ENTITY" and tgt_lbl == "ENTITY" and is_symmetric:
        return (src_id, "Company", tgt_id, "Company", clean_rel)

    # Incompatible with ontology schema
    logger.debug(f"Rejecting invalid ontology triple: ({src_id}:{src_lbl})-[:{clean_rel}]->({tgt_id}:{tgt_lbl})")
    return None


# ----------------------------------------------------------------------
# 3. Multi-Source Evidence Weighting & Epistemic Confidence Calibration
# ----------------------------------------------------------------------
PROVENANCE_CONFIDENCE_MAP: Dict[str, float] = {
    "SEC_EXHIBIT_21": 1.00,          # Sworn statutory subsidiary disclosure (Ground Truth)
    "SEC_EXHIBIT_8": 1.00,           # Foreign Private Issuer Exhibit 8 subsidiaries (ADR-00049)
    "SEC_FORM_4": 1.00,              # Official SEC insider transaction XML
    "SEC_XBRL_COMPANYFACTS": 1.00,   # Structured US-GAAP/IFRS XBRL companyfacts (DIO & ASC 280)
    "SEC_FORM_25": 1.00,             # Statutory exchange delisting notification Form 25 (ADR-00051)
    "SEC_10K_ITEM1": 0.98,           # Form 10-K Item 1 Business
    "SEC_20F": 0.98,                 # Foreign Private Issuer Form 20-F / 20-F/A (ADR-00049)
    "SEC_40F": 0.98,                 # Canadian MJDS Form 40-F annual report (ADR-00049)
    "SEC_FORM_10": 0.98,             # Form 10 Spin-Off Registration / Information Statement (ADR-00050)
    "SEC_S1": 0.98,                  # Domestic IPO Form S-1 Registration Statement (ADR-00050)
    "SEC_F1": 0.98,                  # Foreign IPO Form F-1 Registration Statement (ADR-00050)
    "SEC_EXHIBIT_10": 0.98,          # Operational Exhibit 10 material contracts (ADR-00048)
    "SEC_EXHIBIT_2": 0.98,           # Exhibit 2 Plan of Acquisition, Merger or Divestiture (ADR-00050)
    "SEC_EXHIBIT_95": 0.98,          # Exhibit 95 Dodd-Frank 1503 Mine Safety Disclosures (ADR-00051)
    "SEC_10Q": 0.95,                 # Form 10-Q Segment & supply disclosure
    "SEC_8K": 0.95,                  # Form 8-K Material Event Disclosure
    "SEC_6K": 0.95,                  # Foreign Private Issuer Form 6-K current report (ADR-00049)
    "SEC_S4_F4": 0.95,               # Form S-4 / F-4 Merger Registration Statement (ADR-00050)
    "SEC_DEFM14A": 0.95,             # Definitive Merger Proxy DEFM14A (ADR-00050)
    "SEC_TENDER_OFFER": 0.95,        # Tender Offer SC TO-T / SC 14D-9 (ADR-00050)
    "SEC_DEF14A": 0.95,              # Definitive Proxy DEF 14A Governance Interlocks (ADR-00051)
    "SEC_FORM_SD": 0.95,             # Specialized Disclosure Form SD 3TG Conflict Minerals (ADR-00051)
    "SEC_NT_FILING": 0.95,           # Rule 12b-25 Late Filing Notice NT 10-K / NT 10-Q (ADR-00051)
    "SEC_EXHIBIT_96": 0.95,          # Exhibit 96 Mining Technical Report Summary (ADR-00051)
    "MULTI_TEACHER_CONSENSUS": 0.85, # 2-of-3 Frontier LLM Consensus
    "FINANCIAL_NEWS_VERIFIED": 0.75, # News article corroboration
    "NEWS_EXTRACTION": 0.60,         # Single news article extraction
    "UNVERIFIED_RUMOR": 0.40,        # Speculative / social media mention
}


def compute_edge_confidence(
    provenance: Optional[str],
    mention_count: int = 1,
    distinct_sources_count: Optional[int] = None,
    base_confidence: Optional[float] = None,
) -> float:
    """Calculate calibrated confidence score based on provenance and corroborating sources."""
    if base_confidence is not None:
        raw_conf = base_confidence
    else:
        prov_key = (provenance or "NEWS_EXTRACTION").strip().upper()
        raw_conf = PROVENANCE_CONFIDENCE_MAP.get(prov_key, 0.60)

    effective_sources = distinct_sources_count if distinct_sources_count is not None else mention_count
    if effective_sources > 1:
        raw_conf = min(1.0, raw_conf + (0.05 * min(4, effective_sources - 1)))

    return round(raw_conf, 3)


# ----------------------------------------------------------------------
# 4. Corporate Ownership DAG & Circular Reference Guard (Anti-Reflexive Axiom)
# ----------------------------------------------------------------------
def detect_and_break_ownership_cycles(edges: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Run iterative DFS cycle detection on corporate ownership edges (SUBSIDIARY_OF, PARENT_OF).
    Enforces that corporate ownership constitutes a strict Directed Acyclic Graph (DAG).
    Prunes the edge with the lowest confidence strictly within the detected cycle path.
    """
    ownership_rel_types = {"SUBSIDIARY_OF", "PARENT_OF"}
    ownership_edges = [e for e in edges if str(e.get("rel_type", "")).upper() in ownership_rel_types]
    other_edges = [e for e in edges if str(e.get("rel_type", "")).upper() not in ownership_rel_types]

    if not ownership_edges:
        return edges

    adj: Dict[str, List[Tuple[str, Dict[str, Any]]]] = defaultdict(list)
    for edge in ownership_edges:
        src = str(edge.get("source_id", "")).strip()
        tgt = str(edge.get("target_id", "")).strip()
        rel = str(edge.get("rel_type", "")).upper()

        if rel == "SUBSIDIARY_OF":
            adj[src].append((tgt, edge))
        elif rel == "PARENT_OF":
            adj[tgt].append((src, edge))

    culprit_edges_to_drop: Set[int] = set()

    while True:
        cycle_found = False
        visited_global: Set[str] = set()

        all_nodes = list(adj.keys())
        for start_node in all_nodes:
            if start_node in visited_global:
                continue

            stack: List[Tuple[str, int, List[str], List[Dict[str, Any]]]] = [
                (start_node, 0, [start_node], [])
            ]
            in_stack: Set[str] = {start_node}

            while stack:
                curr_node, edge_idx, path_nodes, path_edges = stack.pop()
                neighbors = adj.get(curr_node, [])

                if edge_idx < len(neighbors):
                    stack.append((curr_node, edge_idx + 1, path_nodes, path_edges))

                    neighbor, edge_obj = neighbors[edge_idx]
                    edge_id = id(edge_obj)

                    if edge_id in culprit_edges_to_drop:
                        continue

                    if neighbor in in_stack:
                        try:
                            start_idx = path_nodes.index(neighbor)
                        except ValueError:
                            start_idx = 0

                        cycle_edges = path_edges[start_idx:] + [edge_obj]

                        def edge_score(e: Dict[str, Any]) -> float:
                            return float(e.get("confidence", 0.5))

                        weakest_edge = min(cycle_edges, key=edge_score)
                        logger.warning(
                            f"Ownership cycle detected: {' -> '.join(path_nodes[start_idx:])} -> {neighbor}. "
                            f"Pruning weakest cycle edge: {weakest_edge.get('source_id')} -[:{weakest_edge.get('rel_type')}]-> {weakest_edge.get('target_id')}"
                        )
                        culprit_edges_to_drop.add(id(weakest_edge))
                        cycle_found = True
                        break
                    elif neighbor not in visited_global:
                        in_stack.add(neighbor)
                        visited_global.add(neighbor)
                        stack.append((neighbor, 0, path_nodes + [neighbor], path_edges + [edge_obj]))
                else:
                    in_stack.discard(curr_node)
                    visited_global.add(curr_node)

            if cycle_found:
                break

        if not cycle_found:
            break

    surviving_ownership_edges = [e for e in ownership_edges if id(e) not in culprit_edges_to_drop]
    return other_edges + surviving_ownership_edges


# ----------------------------------------------------------------------
# 5. Temporal Epistemic Consistency & State Transition Guard
# ----------------------------------------------------------------------
def parse_iso_date(date_val: Any) -> Optional[date]:
    """Parse date string or object into datetime.date."""
    if not date_val:
        return None
    if isinstance(date_val, date) and not isinstance(date_val, datetime):
        return date_val
    if isinstance(date_val, datetime):
        return date_val.date()
    try:
        clean_str = str(date_val).strip()[:10]
        return datetime.strptime(clean_str, "%Y-%m-%d").date()
    except Exception:
        return None


def validate_temporal_consistency(edge: Dict[str, Any]) -> bool:
    """
    Validate that temporal bounds are physically and logically consistent:
    valid_from <= valid_to (if both present).
    """
    v_from = parse_iso_date(edge.get("valid_from"))
    v_to = parse_iso_date(edge.get("valid_to"))

    if v_from and v_to and v_from > v_to:
        logger.debug(f"Dropping edge with invalid temporal bounds: valid_from ({v_from}) > valid_to ({v_to})")
        return False

    return True


def resolve_edge_state_transitions(
    existing_edges: List[Dict[str, Any]],
    new_event_edges: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Auto-close active predecessor edges when a terminal event (TERMINATED, ACQUIRED_BY, DEFAULTED_ON) occurs.
    """
    terminal_types = {"TERMINATED", "ACQUIRED_BY", "DEFAULTED_ON", "CONTRACT_TERMINATION"}
    updated_existing = list(existing_edges)

    for new_edge in new_event_edges:
        rel_type = str(new_edge.get("rel_type", "")).upper()
        event_status = str(new_edge.get("status", "")).upper()
        event_date = str(new_edge.get("valid_from") or new_edge.get("event_date") or datetime.now().strftime("%Y-%m-%d"))[:10]

        if rel_type in terminal_types or event_status == "TERMINATED":
            src = new_edge.get("source_id")
            tgt = new_edge.get("target_id")

            for ex_edge in updated_existing:
                ex_src = ex_edge.get("source_id")
                ex_tgt = ex_edge.get("target_id")
                if (ex_src == src and ex_tgt == tgt) or (ex_src == tgt and ex_tgt == src):
                    ex_valid_to = ex_edge.get("valid_to")
                    if not ex_valid_to or (event_date is not None and ex_valid_to > event_date):
                        ex_edge["valid_to"] = event_date
                        ex_edge["status"] = "TERMINATED"
                        logger.info(f"Closed predecessor edge ({ex_src}->{ex_tgt}) at {event_date} due to terminal event.")

    return updated_existing


# ----------------------------------------------------------------------
# 6. Degree Anomaly Quarantine Gate (Hallucination Circuit Breaker)
# ----------------------------------------------------------------------
BENCHMARK_TOP_COMPANIES: Set[str] = {
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "GOOG", "META", "TSLA",
    "BRK.A", "BRK.B", "UNH", "JNJ", "JPM", "V", "PG", "MA", "HD", "CVX",
    "MRK", "ABBV", "PEP", "KO", "BAC", "COST", "AVGO", "TMO", "CSCO", "MCD",
    "WMT", "ABT", "DIS", "LIN", "ADBE", "NFLX", "TXN", "PM", "AMD", "QCOM",
}


def check_degree_anomaly_quarantine(
    nodes: List[Dict[str, Any]],
    edges: List[Dict[str, Any]],
    degree_burst_threshold: int = 25,
    quarantine_queue_path: Optional[Path] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Monitor node degree bursts per batch. If a non-benchmark node acquires
    more than `degree_burst_threshold` edges in a single batch, quarantine it.
    """
    degree_counts: Dict[str, int] = defaultdict(int)
    for edge in edges:
        src = str(edge.get("source_id", "")).strip()
        tgt = str(edge.get("target_id", "")).strip()
        if src:
            degree_counts[src] += 1
        if tgt:
            degree_counts[tgt] += 1

    quarantined_ids: Set[str] = set()
    quarantined_records: List[Dict[str, Any]] = []

    for nid, count in degree_counts.items():
        if count >= degree_burst_threshold:
            ticker = nid.upper()
            if ticker not in BENCHMARK_TOP_COMPANIES:
                quarantined_ids.add(nid)
                record = {
                    "entity_id": nid,
                    "degree": count,
                    "degree_count": count,
                    "threshold": degree_burst_threshold,
                    "quarantined_at": datetime.now().isoformat(),
                    "timestamp": datetime.now().isoformat(),
                    "reason": "DEGREE_BURST_HALLUCINATION_ANOMALY",
                }
                quarantined_records.append(record)
                logger.warning(f"Quarantined node {nid}: Degree {count} exceeds burst threshold {degree_burst_threshold}")

    if quarantined_records and quarantine_queue_path:
        quarantine_queue_path.parent.mkdir(parents=True, exist_ok=True)
        with open(quarantine_queue_path, "a", encoding="utf-8") as f:
            for rec in quarantined_records:
                f.write(json.dumps(rec) + "\n")

    clean_nodes = [n for n in nodes if str(n.get("id", "")).strip() not in quarantined_ids]
    clean_edges = [
        e for e in edges
        if str(e.get("source_id", "")).strip() not in quarantined_ids
        and str(e.get("target_id", "")).strip() not in quarantined_ids
    ]

    return clean_nodes, clean_edges, quarantined_records


def _record_ontology_rejection(
    *,
    rejection_queue: Optional[Any],
    reason: str,
    detail: str,
    payload: Dict[str, Any],
    source_id: Optional[str] = None,
) -> None:
    """Best-effort logging of rejected nodes or triples to RuntimeRejectionQueue."""
    try:
        from sft_pipeline.rejection_queue import ErrorStage, RuntimeRejectionQueue

        queue = rejection_queue or RuntimeRejectionQueue()
        queue.record_failure(
            task_id="LIVE_ONTOLOGY_GATE",
            prompt=f"source_id={source_id or 'unknown'}",
            completion=json.dumps(payload, default=str),
            error_stage=ErrorStage.ONTOLOGY_PRUNING,
            error_message=f"{reason}: {detail}",
            metadata={"source_id": source_id, "reason": reason, **payload},
            sample_id=source_id,
        )
    except Exception as exc:
        logger.warning("Failed to persist ontology gate rejection: %s", exc)


def validate_graph_payload(
    graph_data: Dict[str, Any],
    *,
    source_id: Optional[str] = None,
    rejection_queue: Optional[Any] = None,
    strict: bool = True,
    default_node_type: str = "Entity",
    source_text: Optional[str] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Enforce inline write-time ontology validation across candidate nodes and edges.

    Applies Tier-4 guardrails (`gate_json_payload` for CIK rollup, noise pruning, clause-scoped
    hedge suppression, and context-aware termination repair), placeholder pruning
    (`is_generic_placeholder`), strict SHACL domain/range + alias checks
    (`validate_and_orient_triple`), symmetric edge canonicalization
    (`canonicalize_symmetric_edge`), and ownership DAG cycle breaking.
    """
    from ontology.guardrails import DEFAULT_ONTOLOGY_GATE, LIFECYCLE_TERMINATION_PREDICATES

    raw_nodes_input: List[Dict[str, Any]] = graph_data.get("nodes", []) or []
    raw_edges_input: List[Dict[str, Any]] = graph_data.get("edges", []) or []
    gated_payload = DEFAULT_ONTOLOGY_GATE.gate_json_payload(
        {"nodes": raw_nodes_input, "edges": raw_edges_input},
        source_text=source_text,
    )
    raw_nodes: List[Dict[str, Any]] = gated_payload.get("nodes", []) or []
    raw_edges: List[Dict[str, Any]] = gated_payload.get("edges", []) or []
    if len(raw_edges) < len(raw_edges_input):
        from ontology.guardrails import LIFECYCLE_TERMINATION_PREDICATES as _TERM_PREDS

        raw_type_by_id = {
            str(n.get("id", "")).strip(): (str(n.get("type", default_node_type)).strip() or default_node_type)
            for n in raw_nodes_input
            if str(n.get("id", "")).strip()
        }
        remaining = [
            (
                str(e.get("source", "")).strip(),
                str(e.get("target", "")).strip(),
                str(e.get("type", "")).strip().upper(),
                bool(dict(e.get("properties", {}) or {}).get("status") == "TERMINATED"),
            )
            for e in raw_edges
        ]
        snippet = source_text[:300] if source_text else None
        for dropped in raw_edges_input:
            src_k = str(dropped.get("source", "")).strip()
            tgt_k = str(dropped.get("target", "")).strip()
            rel_k = str(dropped.get("type", "")).strip().upper()
            matched_idx = None
            for idx, (r_src, r_tgt, r_rel, r_term) in enumerate(remaining):
                if r_src == src_k and r_tgt == tgt_k and (
                    r_rel == rel_k or (rel_k in _TERM_PREDS and r_term)
                ):
                    matched_idx = idx
                    break
            if matched_idx is not None:
                remaining.pop(matched_idx)
                continue

            gate_payload_meta: Dict[str, Any] = {
                "edge": dropped,
                "predicate": rel_k,
                "source_type": raw_type_by_id.get(src_k, default_node_type),
                "target_type": raw_type_by_id.get(tgt_k, default_node_type),
            }
            if snippet:
                gate_payload_meta["snippet"] = snippet
            _record_ontology_rejection(
                rejection_queue=rejection_queue,
                reason="ONTOLOGY_GATE_FILTERED",
                detail=f"Filtered noise or hedged edge {src_k} -[:{rel_k}]-> {tgt_k}",
                payload=gate_payload_meta,
                source_id=source_id,
            )

    clean_nodes: List[Dict[str, Any]] = []
    node_type_by_id: Dict[str, str] = {}
    dropped_placeholders: Set[str] = set()

    for node in raw_nodes:
        nid = str(node.get("id", "")).strip()
        if not nid:
            continue
        props = dict(node.get("properties", {}) or {})
        name_val = str(props.get("name", "")).strip()
        if is_generic_placeholder(nid) or (name_val and is_generic_placeholder(name_val)):
            dropped_placeholders.add(nid)
            _record_ontology_rejection(
                rejection_queue=rejection_queue,
                reason="GENERIC_PLACEHOLDER_NODE",
                detail=f"Rejected abstract placeholder node '{nid}'",
                payload={"node": node},
                source_id=source_id,
            )
            continue

        raw_type = str(node.get("type", default_node_type)).strip() or default_node_type
        node_type_by_id[nid] = raw_type
        clean_nodes.append({"id": nid, "type": raw_type, "properties": props})

    candidate_edges: List[Dict[str, Any]] = []
    for edge in raw_edges:
        src = str(edge.get("source", "")).strip()
        tgt = str(edge.get("target", "")).strip()
        if not src or not tgt:
            continue
        if (
            src in dropped_placeholders
            or tgt in dropped_placeholders
            or is_generic_placeholder(src)
            or is_generic_placeholder(tgt)
        ):
            _record_ontology_rejection(
                rejection_queue=rejection_queue,
                reason="GENERIC_PLACEHOLDER_EDGE",
                detail=f"Rejected edge referencing generic placeholder: {src} -> {tgt}",
                payload={"edge": edge},
                source_id=source_id,
            )
            continue

        raw_rel = str(edge.get("type", "RELATED_TO")).strip().upper()
        props = dict(edge.get("properties", {}) or {})

        if raw_rel in LIFECYCLE_TERMINATION_PREDICATES:
            raw_rel = "SUPPLIES_TO"
            props.setdefault("status", "TERMINATED")
            props.setdefault("is_active", False)

        src_lbl = node_type_by_id.get(src, default_node_type)
        tgt_lbl = node_type_by_id.get(tgt, default_node_type)

        oriented = validate_and_orient_triple(
            src,
            src_lbl,
            tgt,
            tgt_lbl,
            raw_rel,
            strict=strict,
        )
        if oriented is None:
            canonical_rel = PREDICATE_ALIASES.get(raw_rel, (raw_rel, False))[0]
            rej_payload: Dict[str, Any] = {
                "edge": edge,
                "predicate": raw_rel,
                "canonical_predicate": canonical_rel,
                "source_type": src_lbl,
                "target_type": tgt_lbl,
            }
            if source_text:
                rej_payload["snippet"] = source_text[:300]
            _record_ontology_rejection(
                rejection_queue=rejection_queue,
                reason="SCHEMA_OR_DOMAIN_RANGE_REJECTED",
                detail=f"Rejected triple ({src}:{src_lbl})-[:{raw_rel}]->({tgt}:{tgt_lbl})",
                payload=rej_payload,
                source_id=source_id,
            )
            continue

        v_src, _v_src_lbl, v_tgt, _v_tgt_lbl, v_rel = oriented
        final_src, final_tgt = canonicalize_symmetric_edge(v_src, v_tgt, v_rel)
        candidate_edges.append(
            {
                "source_id": final_src,
                "target_id": final_tgt,
                "rel_type": v_rel,
                "confidence": float(props.get("confidence", 0.75) or 0.75),
                "source": final_src,
                "target": final_tgt,
                "type": v_rel,
                "properties": props,
            }
        )

    dag_checked = detect_and_break_ownership_cycles(candidate_edges)
    clean_edges = [
        {
            "source": e["source"],
            "target": e["target"],
            "type": e["type"],
            "properties": e["properties"],
        }
        for e in dag_checked
    ]
    return {"nodes": clean_nodes, "edges": clean_edges}
