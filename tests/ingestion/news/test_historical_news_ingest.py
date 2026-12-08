# tests/test_historical_news_ingest.py
# -*- coding: utf-8 -*-
"""Unit tests for ingestion/news/harvester.py (HistoricalNewsIngestor)."""

from pathlib import Path
import pytest
from unittest.mock import MagicMock, patch

from ingestion.news import HistoricalNewsIngestor


@pytest.fixture
def mock_universe_mgr():
    mgr = MagicMock()
    # Mock TSLA, AAPL as active constituents, FAKE as non-constituent
    mgr.is_constituent.side_effect = lambda ticker, target_date=None: ticker in {"AAPL", "TSLA", "NVDA", "MSFT"}
    return mgr


def test_process_news_record_valid(mock_universe_mgr, tmp_path: Path):
    ingestor = HistoricalNewsIngestor(output_dir=tmp_path, universe_mgr=mock_universe_mgr)

    raw_rec = {
        "title": "Apple Signs Long Term Foundry Agreement with TSMC",
        "text": (
            "Apple announced today that it has expanded its strategic supply chain agreement with TSMC. "
            "Under the multi-year deal, TSMC will supply leading-edge 3nm and 2nm semiconductor wafers. "
            "CEO Tim Cook highlighted that this secures chip supplies for upcoming iPhone and Mac lineups. "
            "Analysts view this as a major positive development for both technology leaders in Cupertino and Hsinchu."
        ),
        "date": "2024-03-15",
        "ticker": "AAPL",
        "publisher": "Reuters",
        "url": "https://reuters.com/technology/apple-tsmc-deal-2024",
    }

    processed = ingestor.process_news_record(raw_rec)
    assert processed is not None
    assert processed["title"] == raw_rec["title"]
    assert "AAPL" in processed["ticker_symbols"]
    assert processed["provider"] == "Reuters"
    assert len(processed["source_hash"]) == 32


def test_process_news_record_filters_blacklisted_publisher(mock_universe_mgr, tmp_path: Path):
    ingestor = HistoricalNewsIngestor(output_dir=tmp_path, universe_mgr=mock_universe_mgr)

    raw_rec = {
        "title": "Why You Should Buy Apple Stock Now",
        "text": "Apple is a great company with fantastic revenue and dividends. " * 10,
        "date": "2024-03-15",
        "ticker": "AAPL",
        "publisher": "The Motley Fool", # Blacklisted
    }

    processed = ingestor.process_news_record(raw_rec)
    assert processed is None


def test_process_news_record_filters_non_sp500_tickers(mock_universe_mgr, tmp_path: Path):
    ingestor = HistoricalNewsIngestor(output_dir=tmp_path, universe_mgr=mock_universe_mgr)

    raw_rec = {
        "title": "SmallCap Biotech Reports Phase 1 Results",
        "text": "SmallCap Biotech reported promising early phase clinical trial data today. " * 10,
        "date": "2024-03-15",
        "ticker": "NON_SP500_TICKER",
        "publisher": "PR Newswire",
    }

    processed = ingestor.process_news_record(raw_rec)
    assert processed is None


def test_stage_records_to_parquet(mock_universe_mgr, tmp_path: Path):
    ingestor = HistoricalNewsIngestor(output_dir=tmp_path, universe_mgr=mock_universe_mgr)

    records = [
        {
            "source_hash": "hash_12345678901234567890123456789012",
            "source_url": "https://example.com/article1",
            "title": "NVIDIA Q3 Earnings",
            "raw_text": "NVIDIA posted record quarterly revenue driven by data center AI demand. " * 10,
            "published_at": "2024-11-20",
            "ticker_symbols": ["NVDA"],
            "provider": "Bloomberg",
            "category": "financial_news",
            "status": "pending",
        }
    ]

    out_file = ingestor.stage_records_to_parquet(records, batch_filename="test_news.parquet")
    assert out_file.exists()


def test_ingest_staged_manifest_roundtrip(mock_universe_mgr, tmp_path: Path):
    from datetime import datetime, timezone
    from collectors.contracts.news import NewsEnvelope
    from collectors.news import emit_news_staging_drop

    valid_env = NewsEnvelope.build(
        source_provider="Reuters",
        published_at_utc=datetime(2024, 3, 15, 12, 0, 0, tzinfo=timezone.utc),
        ingested_at_utc=datetime(2024, 3, 15, 12, 5, 0, tzinfo=timezone.utc),
        headline="Apple Signs Long Term Foundry Agreement with TSMC",
        body=(
            "Apple announced today that it has expanded its strategic supply chain agreement with TSMC. "
            "Under the multi-year deal, TSMC will supply leading-edge 3nm and 2nm semiconductor wafers. "
            "CEO Tim Cook highlighted that this secures chip supplies for upcoming iPhone and Mac lineups. "
            "Analysts view this as a major positive development for both technology leaders in Cupertino and Hsinchu."
        ),
        tickers=("AAPL",),
        source_url="https://reuters.com/technology/apple-tsmc-deal-2024",
    )
    clickbait_env = NewsEnvelope.build(
        source_provider="The Motley Fool",
        published_at_utc=datetime(2024, 3, 15, 12, 10, 0, tzinfo=timezone.utc),
        ingested_at_utc=datetime(2024, 3, 15, 12, 15, 0, tzinfo=timezone.utc),
        headline="Why You Should Buy Apple Stock Now",
        body="Apple is a great company with fantastic revenue and dividends. " * 10,
        tickers=("AAPL",),
    )

    drop_root = tmp_path / "staging_drop" / "news"
    manifest_path, _ = emit_news_staging_drop(
        drop_root,
        (valid_env, clickbait_env),
        batch_id="hist-ingest-test",
        created_at_utc=datetime(2024, 3, 15, 12, 20, 0, tzinfo=timezone.utc),
    )

    ingestor = HistoricalNewsIngestor(output_dir=tmp_path / "out", universe_mgr=mock_universe_mgr)
    records = ingestor.ingest_staged_manifest(manifest_path)
    assert len(records) == 1
    assert records[0]["source_hash"] == valid_env.source_hash
    assert records[0]["ticker_symbols"] == ["AAPL"]
