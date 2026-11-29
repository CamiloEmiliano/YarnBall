"""Unit & integration tests for Phase 4 Cohort Builder, Dual-Reranker Sweep & Query Validator (ADR-00052)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from embedding import embedder
from embedding.reranker import DEFAULT_RERANKER_MODEL, QWEN3_SEQ_CLS_RERANKER_MODEL
from ingestion.sec.canon import get_default_harvest_forms
from knowledge_graph.ablation import (
    DEFAULT_EMBEDDER_ARMS,
    GoldQueryCase,
    validate_gold_queries_against_chunks,
)
from tools.build_phase4_ablation_snapshot import (
    PHASE4_STRATIFIED_COHORT_15,
    main as build_phase4_main,
)
from tools.eval_kg_form_ablation import main as eval_ablation_main


ALL_11_GICS_SECTORS = {
    "Information Technology",
    "Health Care",
    "Financials",
    "Energy",
    "Industrials",
    "Materials",
    "Consumer Staples",
    "Consumer Discretionary",
    "Communication Services",
    "Utilities",
    "Real Estate",
}


def test_phase4_cohort_covers_all_11_gics_sectors_and_4_foreign() -> None:
    """PHASE4_STRATIFIED_COHORT_15 spans all 11 domestic GICS sectors + 4 foreign upstream suppliers."""
    assert len(PHASE4_STRATIFIED_COHORT_15) == 15
    tickers = [c.ticker for c in PHASE4_STRATIFIED_COHORT_15]
    ciks = [c.cik for c in PHASE4_STRATIFIED_COHORT_15]
    assert len(set(tickers)) == 15
    assert len(set(ciks)) == 15

    domestic = [c for c in PHASE4_STRATIFIED_COHORT_15 if not c.is_foreign]
    foreign = [c for c in PHASE4_STRATIFIED_COHORT_15 if c.is_foreign]
    assert len(domestic) == 11
    assert {c.gics_sector for c in domestic} == ALL_11_GICS_SECTORS
    assert {c.ticker for c in foreign} == {"TSM", "ASML", "NVO", "ENB"}


def test_dual_reranker_arms_and_no_unmeasured_default_mutations() -> None:
    """Dual reranker arms E3a/E3b are wired cleanly and production defaults remain untouched."""
    assert DEFAULT_RERANKER_MODEL == "BAAI/bge-reranker-v2-m3"
    assert QWEN3_SEQ_CLS_RERANKER_MODEL == "tomaarsen/Qwen3-Reranker-0.6B-seq-cls"

    for required_arm in ("E1", "E2", "E2b", "E3", "E3a", "E3b"):
        assert required_arm in DEFAULT_EMBEDDER_ARMS

    assert DEFAULT_EMBEDDER_ARMS["E3a"].reranker_model == "BAAI/bge-reranker-v2-m3"
    assert DEFAULT_EMBEDDER_ARMS["E3a"].live_deployable is True
    assert DEFAULT_EMBEDDER_ARMS["E3b"].reranker_model == "tomaarsen/Qwen3-Reranker-0.6B-seq-cls"
    assert DEFAULT_EMBEDDER_ARMS["E3b"].live_deployable is True
    assert DEFAULT_EMBEDDER_ARMS["E2b"].live_deployable is False

    # ADR-00047 Invariant #5: production defaults must NOT be mutated prior to scorecard review
    assert get_default_harvest_forms() == ("10-K", "10-K/A", "10-Q", "10-Q/A", "8-K", "8-K/A")
    assert embedder._DEFAULT_MODEL == "qwen3-embedding:0.6b"


def test_validate_gold_queries_against_chunks_fail_closed() -> None:
    """validate_gold_queries_against_chunks passes valid queries and rejects missing chunk IDs or duplicates."""
    chunks = [
        {"chunk_id": "doc1#item1:c001", "text": "TSMC supplies 3nm wafers."},
        {"chunk_id": "doc2#ex10:c001", "text": "Linde supplies ultra-pure nitrogen."},
    ]
    valid = [
        GoldQueryCase(
            query_id="Q001",
            query="TSMC 3nm wafers",
            relevant_chunk_ids=("doc1#item1:c001",),
            form_types=("10-K",),
        ),
        GoldQueryCase(
            query_id="Q002",
            query="Linde nitrogen plant",
            relevant_chunk_ids=("doc2#ex10:c001",),
            form_types=("Exhibit 10",),
        ),
    ]
    summary = validate_gold_queries_against_chunks(valid, chunks)
    assert summary["valid"] is True
    assert summary["query_count"] == 2
    assert summary["unique_relevant_chunks"] == 2

    with pytest.raises(ValueError, match="missing chunk_id"):
        validate_gold_queries_against_chunks(
            [
                GoldQueryCase(
                    query_id="Q_BAD",
                    query="Missing chunk",
                    relevant_chunk_ids=("nonexistent#chunk:c999",),
                )
            ],
            chunks,
        )

    with pytest.raises(ValueError, match="Duplicate query_id"):
        validate_gold_queries_against_chunks(
            [valid[0], valid[0]],
            chunks,
        )


def test_end_to_end_phase4_mock_snapshot_and_5_arm_ablation_sweep(tmp_path: Path) -> None:
    """build_phase4_ablation_snapshot --mock-extract + eval_kg_form_ablation --mock runs all 5 arms end-to-end."""
    snap_dir = tmp_path / "snap"
    queries_path = tmp_path / "queries_gold.jsonl"
    out_dir = tmp_path / "eval_out"

    rc_build = build_phase4_main(
        [
            "--mock-extract",
            "--include-stress-controls",
            "--snapshot-dir",
            str(snap_dir),
            "--queries-out",
            str(queries_path),
            "--as-of",
            "2025-06-30",
        ]
    )
    assert rc_build == 0
    assert (snap_dir / "nodes.parquet").is_file()
    assert (snap_dir / "edges.parquet").is_file()
    assert (snap_dir / "chunks.parquet").is_file()
    assert queries_path.is_file()
    assert len(queries_path.read_text(encoding="utf-8").splitlines()) == 30

    rc_eval = eval_ablation_main(
        [
            "--snapshot-dir",
            str(snap_dir),
            "--as-of",
            "2025-06-30",
            "--queries-jsonl",
            str(queries_path),
            "--output-dir",
            str(out_dir),
            "--layers",
            "layered,flat",
            "--arms",
            "E1,E2,E2b,E3a,E3b",
            "--no-lofo",
            "--bootstrap-resamples",
            "50",
            "--mock",
        ]
    )
    assert rc_eval == 0
    assert (out_dir / "ablation_scorecard.json").is_file()
    assert (out_dir / "ablation_report.md").is_file()
    assert (out_dir / "lofo_delta_heatmap.png").is_file()
    assert (out_dir / "modularity_vs_dropped_impact.png").is_file()
    assert (out_dir / "embedder_recall_vs_latency.png").is_file()

    scorecard = json.loads((out_dir / "ablation_scorecard.json").read_text(encoding="utf-8"))
    assert set(scorecard["arm_promotion_verdicts"].keys()) == {"E1", "E2", "E2b", "E3a", "E3b"}

    # Verify layered isolation excludes DEF 14A (GOVERNANCE_INTERLOCK) + 13F-HR / Form 4 (CAPITAL_OWNERSHIP)
    layered_topo = scorecard["cells"]["full__layered"]["topology"]
    flat_topo = scorecard["cells"]["full__flat"]["topology"]
    assert flat_topo["edge_count"] > layered_topo["edge_count"]
    assert flat_topo["max_degree"] >= layered_topo["max_degree"]
