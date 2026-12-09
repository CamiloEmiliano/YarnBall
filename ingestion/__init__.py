"""
Unified Data Ingestion Subsystem for YarnBall.

Provides tripartite (client -> parser -> harvester) ingestion engines across four core financial domains:
- `sec`: Regulatory filings (Form 10-K, 10-Q, 8-K, Exhibit 21) via SEC EDGAR
- `news`: Live streaming news (Finnhub) & historical archives (FNSPID, Form 8-K releases)
- `transcripts`: Corporate quarterly earnings call transcripts & Form 8-K Item 2.02
- `market`: Offline staged `market_bar.v1` Parquet bars, CAR metrics, and volatility z-scores
"""

from typing import Callable, Dict

# Central task registry mapping task names to fetch functions
registry: Dict[str, Callable] = {}


def ingest_task(name: str):
    """Decorator that registers an ingestion function in the central registry."""
    def wrapper(fn: Callable) -> Callable:
        registry[name] = fn
        return fn
    return wrapper


from .sec import (
    DEFAULT_SP500_BENCHMARK,
    EdgarEntityLinker,
    EdgarWorker,
    HistoricalSECHarvester,
    StagedSecDiodeClient,
    ZoneBSecFilingExtractor,
    normalize_company_name,
)
from .news import (
    HistoricalNewsIngestor,
    MultiSourceNewsHarvester,
    compute_source_hash,
    load_staged_news_envelopes,
    parse_kafka_news_envelope,
    strip_publisher_boilerplates,
)
from .transcripts import (
    EarningsTranscriptIngestor,
    EarningsTranscriptParser,
    TranscriptSourceClient,
)
from .market import (
    MarketContextIntegrator,
    MarketMetricsCalculator,
    StagedMarketDiodeClient,
    load_daily_ohlcv_series,
    load_staged_market_bars,
    parse_kafka_market_bar,
)

__all__ = [
    "registry",
    "ingest_task",
    # SEC
    "DEFAULT_SP500_BENCHMARK",
    "EdgarEntityLinker",
    "EdgarWorker",
    "HistoricalSECHarvester",
    "StagedSecDiodeClient",
    "ZoneBSecFilingExtractor",
    "normalize_company_name",
    # News
    "MultiSourceNewsHarvester",
    "HistoricalNewsIngestor",
    "load_staged_news_envelopes",
    "parse_kafka_news_envelope",
    "strip_publisher_boilerplates",
    "compute_source_hash",
    # Transcripts
    "EarningsTranscriptIngestor",
    "EarningsTranscriptParser",
    "TranscriptSourceClient",
    # Market
    "StagedMarketDiodeClient",
    "load_daily_ohlcv_series",
    "load_staged_market_bars",
    "parse_kafka_market_bar",
    "MarketMetricsCalculator",
    "MarketContextIntegrator",
]
