"""
Market Pricing, Volatility, and Event Returns Ingestion Subpackage.

Modules:
- `diode_reader`: `StagedMarketDiodeClient` & verified `market_bar.v1` Parquet diode loaders
- `parser`: `MarketMetricsCalculator` (CAR, volatility z-scores, return shocks)
- `harvester`: `MarketContextIntegrator` (constituent staging and Parquet export)
"""

from .diode_reader import (
    StagedMarketDiodeClient,
    ZoneBMarketBar,
    load_daily_ohlcv_series,
    load_staged_market_bars,
    load_verified_market_manifest,
    parse_kafka_market_bar,
)
from .harvester import DEFAULT_MARKET_DIR, MarketContextIntegrator
from .parser import MarketMetricsCalculator

__all__ = [
    "StagedMarketDiodeClient",
    "ZoneBMarketBar",
    "load_daily_ohlcv_series",
    "load_staged_market_bars",
    "load_verified_market_manifest",
    "parse_kafka_market_bar",
    "MarketMetricsCalculator",
    "MarketContextIntegrator",
    "DEFAULT_MARKET_DIR",
]
