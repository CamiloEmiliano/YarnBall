# tests/ingestion/news/test_news_harvester.py
# -*- coding: utf-8 -*-
"""Unit tests for Zone B offline MultiSourceNewsHarvester (ADR-00053 Stage 5a-news-2)."""

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from collectors.contracts.news import NewsEnvelope
from collectors.news import emit_news_staging_drop
from ingestion.news import MultiSourceNewsHarvester


@pytest.fixture
def mock_universe_mgr():
    mgr = MagicMock()
    mgr.is_constituent.side_effect = lambda ticker, target_date=None: ticker in {"AAPL", "NVDA", "MSFT"}
    return mgr


def test_harvest_yfinance_news_is_forbidden_in_zone_b(mock_universe_mgr):
    harvester = MultiSourceNewsHarvester(universe_mgr=mock_universe_mgr)
    with pytest.raises(RuntimeError, match="Zone B"):
        harvester.harvest_yfinance_news("NVDA")
    with pytest.raises(RuntimeError, match="Zone B"):
        harvester.harvest_ticker_events("NVDA")


def test_harvest_staged_manifest_filters_clickbait_and_by_ticker(mock_universe_mgr, tmp_path: Path):
    nvda_env = NewsEnvelope.build(
        source_provider="Reuters",
        published_at_utc=datetime(2024, 3, 15, 12, 0, 0, tzinfo=timezone.utc),
        ingested_at_utc=datetime(2024, 3, 15, 12, 5, 0, tzinfo=timezone.utc),
        headline="NVIDIA Unveils Next-Gen Blackwell Architecture",
        body="NVIDIA detailed Blackwell wafer packaging ramps with TSMC.",
        tickers=("NVDA", "TSM"),
        source_url="https://reuters.com/technology/nvidia-blackwell-2024",
    )
    clickbait_env = NewsEnvelope.build(
        source_provider="The Motley Fool",
        published_at_utc=datetime(2024, 3, 15, 12, 10, 0, tzinfo=timezone.utc),
        ingested_at_utc=datetime(2024, 3, 15, 12, 15, 0, tzinfo=timezone.utc),
        headline="1 Stock to Buy Right Now",
        body="Motley Fool promotional blurb.",
        tickers=("NVDA",),
        source_url="https://fool.com/buy-now",
    )
    aapl_env = NewsEnvelope.build(
        source_provider="Bloomberg",
        published_at_utc=datetime(2024, 3, 15, 13, 0, 0, tzinfo=timezone.utc),
        ingested_at_utc=datetime(2024, 3, 15, 13, 5, 0, tzinfo=timezone.utc),
        headline="Apple Signs Major Silicon Fabrication Expansion",
        body="Apple expanded multi-year wafer commitments.",
        tickers=("AAPL",),
        source_url="https://bloomberg.com/news/apple-silicon-expansion",
    )

    staging_root = tmp_path / "staging_drop" / "news"
    manifest_path, _ = emit_news_staging_drop(
        staging_root,
        (nvda_env, clickbait_env, aapl_env),
        batch_id="news-harvester-test",
        created_at_utc=datetime(2024, 3, 15, 13, 10, 0, tzinfo=timezone.utc),
    )

    harvester = MultiSourceNewsHarvester(universe_mgr=mock_universe_mgr, staging_root=staging_root)
    nvda_results = harvester.harvest_staged_manifest(manifest_path, ticker="NVDA")
    assert len(nvda_results) == 1
    assert nvda_results[0]["title"] == "NVIDIA Unveils Next-Gen Blackwell Architecture"
    assert nvda_results[0]["provider"] == "reuters"
    assert "NVDA" in nvda_results[0]["ticker_symbols"]

    aapl_results = harvester.harvest_ticker_events("AAPL", "Apple Inc.")
    assert len(aapl_results) == 1
    assert "Silicon Fabrication" in aapl_results[0]["title"]
    assert aapl_results[0]["provider"] == "bloomberg"
    assert aapl_results[0]["ticker_symbols"] == ["AAPL"]
