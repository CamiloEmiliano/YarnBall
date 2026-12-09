# tests/test_market_context.py
# -*- coding: utf-8 -*-
"""Unit tests for ingestion/market/harvester.py and ingestion/transcripts/harvester.py."""

from datetime import date, datetime, timezone
from pathlib import Path
import pytest
from unittest.mock import MagicMock

from collectors.market import RawDailyOhlcvRow, stage_yfinance_reference
from ingestion.market import MarketContextIntegrator
from ingestion.transcripts import EarningsTranscriptIngestor


@pytest.fixture
def mock_universe_mgr():
    mgr = MagicMock()
    mgr.is_constituent.side_effect = lambda ticker, target_date=None: ticker in {"AAPL", "MSFT", "NVDA"}
    return mgr


def test_transcript_parsing_prepared_and_qa(mock_universe_mgr, tmp_path: Path):
    ingestor = EarningsTranscriptIngestor(output_dir=tmp_path, universe_mgr=mock_universe_mgr)

    raw_text = (
        "Good morning. Today we report quarterly earnings with revenue of $50 billion. "
        "We are expanding our partnership with OpenAI. "
        "\n\nQuestion and Answer Session\n"
        "Brad Sills -- Bank of America: Can you comment on Azure AI revenue growth?\n"
        "Satya Nadella -- Chief Executive Officer: Azure AI grew over 30% driven by Enterprise LLM demand.\n"
        "Amy Hood -- Chief Financial Officer: Operating margins expanded 200 bps."
    )

    parsed = ingestor.parse_transcript_text(raw_text)
    assert "revenue of $50 billion" in parsed["prepared_remarks"]
    assert len(parsed["qa_dialogues"]) == 3
    assert "Satya Nadella" in parsed["executives"]
    assert "Amy Hood" in parsed["executives"]
    assert "Brad Sills" in parsed["analysts"]


def test_compute_event_window_metrics(mock_universe_mgr, tmp_path: Path):
    integrator = MarketContextIntegrator(output_dir=tmp_path, universe_mgr=mock_universe_mgr)

    price_history = [
        {"date": "2024-01-10", "close": 100.0},
        {"date": "2024-01-11", "close": 102.0},
        {"date": "2024-01-12", "close": 110.0}, # Event date: big jump (+10%)
        {"date": "2024-01-15", "close": 112.0},
        {"date": "2024-01-16", "close": 114.0},
    ]

    benchmark_history = [
        {"date": "2024-01-10", "close": 500.0},
        {"date": "2024-01-11", "close": 501.0},
        {"date": "2024-01-12", "close": 502.0},
        {"date": "2024-01-15", "close": 503.0},
        {"date": "2024-01-16", "close": 504.0}, # Benchmark only moved ~0.8%
    ]

    metrics = integrator.compute_event_window_metrics(
        ticker="NVDA",
        event_date_str="2024-01-12",
        price_history=price_history,
        benchmark_history=benchmark_history,
        window_days=2,
    )

    assert metrics["ticker"] == "NVDA"
    assert metrics["window_truncated"] is False
    assert metrics["event_return_pct"] > 0
    assert metrics["car_abnormal_return_pct"] > 5.0
    assert metrics["volatility_zscore"] > 0
    assert metrics["polarity_sentiment"] == "EXPANDING_BULLISH"

    # Test truncated window
    trunc_metrics = integrator.compute_event_window_metrics(
        ticker="NVDA",
        event_date_str="2024-01-10",
        price_history=price_history,
        window_days=2,
    )
    assert trunc_metrics["window_truncated"] is True

    # Test parquet serialization
    p_path = integrator.stage_market_context_to_parquet([metrics, trunc_metrics])
    assert p_path.exists()
    import pyarrow.parquet as pq
    read_table = pq.read_table(p_path)
    assert "window_truncated" in read_table.column_names
    assert "volatility_zscore" in read_table.column_names
    assert len(read_table) == 2


def test_market_integrator_reads_offline_staged_diode_and_blocks_unconfigured_fetch(
    mock_universe_mgr,
    tmp_path: Path,
):
    unconfigured = MarketContextIntegrator(output_dir=tmp_path / "unconfigured", universe_mgr=mock_universe_mgr)
    with pytest.raises(RuntimeError, match="Zone B"):
        unconfigured.fetch_historical_ohlcv("NVDA", "2024-01-10", "2024-01-16")

    ref_staging = tmp_path / "market_drop"
    rows = [
        RawDailyOhlcvRow("NVDA", date(2024, 1, 10), 100.0, 101.0, 99.0, 100.0, 10_000_000),
        RawDailyOhlcvRow("NVDA", date(2024, 1, 11), 100.0, 103.0, 99.5, 102.0, 11_000_000),
        RawDailyOhlcvRow("NVDA", date(2024, 1, 12), 102.0, 111.0, 101.5, 110.0, 25_000_000),
        RawDailyOhlcvRow("NVDA", date(2024, 1, 15), 110.0, 113.0, 109.0, 112.0, 18_000_000),
        RawDailyOhlcvRow("NVDA", date(2024, 1, 16), 112.0, 115.0, 111.0, 114.0, 16_000_000),
        RawDailyOhlcvRow("SPY", date(2024, 1, 10), 500.0, 501.0, 499.0, 500.0, 40_000_000),
        RawDailyOhlcvRow("SPY", date(2024, 1, 11), 500.0, 502.0, 499.5, 501.0, 41_000_000),
        RawDailyOhlcvRow("SPY", date(2024, 1, 12), 501.0, 503.0, 500.0, 502.0, 42_000_000),
        RawDailyOhlcvRow("SPY", date(2024, 1, 15), 502.0, 504.0, 501.0, 503.0, 43_000_000),
        RawDailyOhlcvRow("SPY", date(2024, 1, 16), 503.0, 505.0, 502.0, 504.0, 44_000_000),
    ]
    ref_res = stage_yfinance_reference(
        ref_staging,
        symbols=("NVDA", "SPY"),
        start_date=date(2024, 1, 10),
        end_date=date(2024, 1, 16),
        batch_id="ctx-test",
        fetcher=lambda syms, s, e, adj: rows,
        created_at_utc=datetime(2024, 1, 17, 1, 0, tzinfo=timezone.utc),
    )

    integrator = MarketContextIntegrator(
        output_dir=tmp_path / "out",
        universe_mgr=mock_universe_mgr,
        market_manifest_path=ref_res.manifest_path,
    )
    nvda_prices = integrator.fetch_historical_ohlcv("NVDA", "2024-01-10", "2024-01-16")
    spy_prices = integrator.fetch_benchmark_ohlcv("2024-01-10", "2024-01-16")
    metrics = integrator.compute_event_window_metrics("NVDA", "2024-01-12", nvda_prices, spy_prices, window_days=2)
    assert metrics["ticker"] == "NVDA"
    assert metrics["car_abnormal_return_pct"] > 5.0
    assert metrics["polarity_sentiment"] == "EXPANDING_BULLISH"
