"""Cross-repo Zone A -> Zone B market bar diode reader tests (ADR-00053 Stage 5a-market-1)."""

from __future__ import annotations

import ast
from datetime import date, datetime, timezone
import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from collectors.contracts.kafka import InMemoryPublisher
from collectors.contracts.market import MARKET_BAR_SCHEMA_VERSION, MarketBarEnvelope
from collectors.market import (
    RawDailyOhlcvRow,
    emit_market_staging_drop,
    fetch_yfinance_daily_bars,
    publish_market_bars_to_kafka,
)
from collectors.news import emit_news_staging_drop
from collectors.contracts.news import NewsEnvelope
from ingestion.market.diode_reader import (
    ManifestIntegrityError,
    is_market_bar_payload,
    iter_zone_b_market_bars,
    load_daily_ohlcv_series,
    load_staged_market_bars,
    materialize_zone_b_market_bar,
    parse_kafka_market_bar,
)
from ingestion.market.parser import MarketMetricsCalculator


REPO_ROOT = Path(__file__).resolve().parents[3]


def _utc(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 1, day, hour, minute, 0, tzinfo=timezone.utc)


def test_zone_a_parquet_drop_to_zone_b_market_diode_roundtrip(tmp_path: Path) -> None:
    """Zone A collectors.market Parquet staging drops round-trip cleanly into Zone B daily OHLCV & intraday views."""
    yf_bars = fetch_yfinance_daily_bars(
        ("AAPL", "SPY", "BRK-B"),
        start_date=date(2026, 1, 12),
        end_date=date(2026, 1, 16),
        ingested_at_utc=_utc(17, 1, 0),
        fetcher=lambda syms, s, e, adj: [
            RawDailyOhlcvRow("AAPL", date(2026, 1, 13), 184.0, 185.5, 183.5, 185.0, 40_000_000),
            RawDailyOhlcvRow("AAPL", date(2026, 1, 14), 185.0, 186.0, 184.0, 184.5, 42_000_000),
            RawDailyOhlcvRow("AAPL", date(2026, 1, 15), 184.5, 189.0, 184.0, 188.5, 55_000_000),
            RawDailyOhlcvRow("SPY", date(2026, 1, 13), 500.0, 502.0, 499.0, 501.0, 60_000_000),
            RawDailyOhlcvRow("SPY", date(2026, 1, 14), 501.0, 502.5, 500.0, 501.5, 58_000_000),
            RawDailyOhlcvRow("SPY", date(2026, 1, 15), 501.5, 503.0, 501.0, 502.5, 62_000_000),
            RawDailyOhlcvRow("BRK-B", date(2026, 1, 15), 420.0, 425.0, 419.0, 424.0, 3_000_000),
        ],
    )
    iex_bars = (
        # IEX 1d bar for AAPL on same day (lower priority than yfinance in load_daily_ohlcv_series)
        MarketBarEnvelope(
            symbol="AAPL",
            bar_interval="1d",
            ts_utc=_utc(15, 13, 0),
            ts_close_utc=_utc(15, 22, 0),
            open=184.6,
            high=188.9,
            low=184.1,
            close=188.4,
            volume=1_200_000,
            vwap=186.5,
            trade_count=4_500,
            twap_bid=186.45,
            twap_ask=186.55,
            mean_spread_bps=5.36,
            halt_count=1,
            feed_venue="iex_tops",
            ingested_at_utc=_utc(17, 1, 0),
        ),
        # IEX 1m quote-only zero-trade bar (OHLC = None)
        MarketBarEnvelope(
            symbol="AAPL",
            bar_interval="1m",
            ts_utc=_utc(15, 14, 30),
            ts_close_utc=_utc(15, 14, 31),
            volume=0,
            trade_count=0,
            twap_bid=185.00,
            twap_ask=185.10,
            mean_spread_bps=5.40,
            halt_count=0,
            feed_venue="iex_tops",
            ingested_at_utc=_utc(17, 1, 0),
        ),
    )

    staging_root = tmp_path / "staging_drop" / "market"
    manifest_path, total_rows = emit_market_staging_drop(
        staging_root,
        (*yf_bars, *iex_bars),
        batch_id="market-2026-01-15",
        created_at_utc=_utc(17, 2, 0),
    )
    assert total_rows == 9

    all_loaded = load_staged_market_bars(manifest_path)
    assert len(all_loaded) == 9

    # Quote-only 1m bar preserves midpoint and returns None from to_ohlcv_dict()
    intraday = list(
        iter_zone_b_market_bars(manifest_path, symbols=("AAPL",), bar_intervals=("1m",))
    )
    assert len(intraday) == 1
    assert intraday[0].has_trades is False
    assert intraday[0].midpoint == pytest.approx(185.05)
    assert intraday[0].to_ohlcv_dict() is None
    assert list(
        iter_zone_b_market_bars(
            manifest_path, symbols=("AAPL",), bar_intervals=("1m",), require_trades=True
        )
    ) == []

    # Daily OHLCV loader prefers yfinance over iex_tops on overlapping dates and plugs straight into MarketMetricsCalculator
    aapl_daily = load_daily_ohlcv_series(
        manifest_path, "AAPL", start_date="2026-01-13", end_date="2026-01-15"
    )
    spy_daily = load_daily_ohlcv_series(
        manifest_path, "SPY", start_date="2026-01-13", end_date="2026-01-15"
    )
    assert [row["date"] for row in aapl_daily] == ["2026-01-13", "2026-01-14", "2026-01-15"]
    assert aapl_daily[-1]["feed_venue"] == "yfinance"
    assert aapl_daily[-1]["close"] == pytest.approx(188.5)

    # Dot/hyphen ticker equivalence (BRK.B finds BRK-B)
    brk_daily = load_daily_ohlcv_series(manifest_path, "BRK.B")
    assert len(brk_daily) == 1 and brk_daily[0]["close"] == pytest.approx(424.0)

    # Preferring iex_tops exposes IEX halt_count
    aapl_iex = load_daily_ohlcv_series(
        manifest_path, "AAPL", preferred_venues=("iex_tops", "yfinance")
    )
    assert aapl_iex[-1]["feed_venue"] == "iex_tops"
    assert aapl_iex[-1]["halt_count"] == 1

    calc = MarketMetricsCalculator()
    metrics = calc.compute_event_window_metrics("AAPL", "2026-01-14", aapl_daily, spy_daily, window_days=1)
    assert metrics["ticker"] == "AAPL"
    assert metrics["car_abnormal_return_pct"] > 0.0


def test_parse_kafka_market_bar_and_validation_errors() -> None:
    bar = MarketBarEnvelope(
        symbol="NVDA",
        bar_interval="1m",
        ts_utc=_utc(15, 14, 30),
        ts_close_utc=_utc(15, 14, 31),
        open=140.0,
        high=141.0,
        low=139.5,
        close=140.8,
        volume=15_000,
        vwap=140.4,
        trade_count=85,
        halt_count=0,
        feed_venue="iex_tops",
        ingested_at_utc=_utc(15, 14, 32),
    )
    pub = InMemoryPublisher()
    msgs = publish_market_bars_to_kafka([bar], pub)
    assert len(msgs) == 1

    parsed = parse_kafka_market_bar(msgs[0].value)
    assert parsed == bar
    as_dict = json.loads(msgs[0].value.decode("utf-8"))
    assert is_market_bar_payload(as_dict) is True
    assert is_market_bar_payload({"schema_version": "news.v1"}) is False
    assert materialize_zone_b_market_bar(parsed).trading_date == "2026-01-15"

    with pytest.raises(ManifestIntegrityError, match="Invalid MarketBarEnvelope"):
        parse_kafka_market_bar(b"{bad-json")

    bad_ohlc = dict(as_dict)
    bad_ohlc["low"] = 999.0
    with pytest.raises(ManifestIntegrityError, match="Invalid MarketBarEnvelope"):
        parse_kafka_market_bar(bad_ohlc)


def test_market_diode_reader_rejects_tampered_parquet_wrong_stream_and_schema_drift(
    tmp_path: Path,
) -> None:
    bar = MarketBarEnvelope(
        symbol="AAPL",
        bar_interval="1d",
        ts_utc=_utc(15, 14, 30),
        ts_close_utc=_utc(15, 21, 0),
        open=185.0,
        high=186.0,
        low=184.0,
        close=185.5,
        volume=1_000_000,
        feed_venue="yfinance",
        ingested_at_utc=_utc(15, 22, 0),
    )
    market_root = tmp_path / "market_drop"
    manifest_path, _ = emit_market_staging_drop(
        market_root,
        (bar,),
        batch_id="tamper-market",
        created_at_utc=_utc(15, 22, 5),
    )

    # Corrupt Parquet file bytes -> SHA-256 mismatch
    parquet_file = next((market_root / "bars_1d").glob("*.parquet"))
    parquet_file.write_bytes(parquet_file.read_bytes() + b"corrupt")
    with pytest.raises(ManifestIntegrityError):
        load_staged_market_bars(manifest_path)

    # Wrong Parquet schema even if manifest hash updated -> rejected cleanly
    bad_table = pa.table({"symbol": ["AAPL"]})
    pq.write_table(bad_table, parquet_file)
    manifest_obj = json.loads(manifest_path.read_text(encoding="utf-8"))
    from collectors.contracts.base import sha256_file

    manifest_obj["artifacts"][0]["sha256"] = sha256_file(parquet_file)
    manifest_obj["artifacts"][0]["byte_size"] = parquet_file.stat().st_size
    manifest_path.write_text(json.dumps(manifest_obj), encoding="utf-8")
    with pytest.raises(ManifestIntegrityError, match="schema mismatch"):
        load_staged_market_bars(manifest_path)

    # Cross-stream news manifest rejected
    news_env = NewsEnvelope.build(
        source_provider="fnspid",
        published_at_utc=_utc(15, 10, 0),
        ingested_at_utc=_utc(15, 10, 5),
        headline="News headline",
    )
    news_manifest, _ = emit_news_staging_drop(
        tmp_path / "news_drop",
        (news_env,),
        batch_id="news-cross",
        created_at_utc=_utc(15, 10, 10),
    )
    with pytest.raises(ManifestIntegrityError, match="stream='market'"):
        load_staged_market_bars(news_manifest)


def test_market_diode_reader_has_zero_outbound_http_yfinance_or_zone_a_imports() -> None:
    """Stage 5a-market-1: diode_reader.py imports only pure contracts + pyarrow, zero yfinance/HTTP/collectors.market."""
    src_path = REPO_ROOT / "ingestion" / "market" / "diode_reader.py"
    text = src_path.read_text(encoding="utf-8")
    assert "iextrading.com" not in text.lower()
    assert "yahoo" not in text.lower()

    forbidden_roots = {"httpx", "requests", "urllib", "http", "aiohttp", "socket", "yfinance"}
    tree = ast.parse(text, filename="ingestion/market/diode_reader.py")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".", 1)[0] not in forbidden_roots
                assert not alias.name.startswith("collectors.market")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".", 1)[0] not in forbidden_roots
            assert not node.module.startswith("collectors.market")
