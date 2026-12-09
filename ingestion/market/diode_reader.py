"""Zone B offline market bar diode reader & YarnBall policy adapter (ADR-00053 Stage 5a-market-1).

Consumes lossless, SHA-256-verified `MarketBarEnvelope` (`market_bar.v1`) Zstd Parquet drops
and Kafka `market_bars_raw` messages across the one-way data diode with ZERO outbound HTTP,
ZERO `yfinance` imports, and ZERO Zone A `collectors.market` imports:
1. Cryptographically verifies `StagingManifest` (`stream == 'market'`) and every referenced
   Parquet artifact under strict path/symlink confinement (`staging_drop/market/`).
2. Validates Parquet columns 1-to-1 against `MARKET_BAR_PARQUET_COLUMNS` and enforces exact
   manifest `record_count` parity.
3. Materializes `ZoneBMarketBar` records preserving `halt_count`, `feed_venue`,
   `adjustment_basis`, nullable quote/halt-only OHLC, and NY trading-date projection for
   `MarketMetricsCalculator`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Collection, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple, Union
from zoneinfo import ZoneInfo

import pyarrow.parquet as pq
from pydantic import ValidationError

from collectors.contracts.market import (
    MARKET_BAR_PARQUET_COLUMNS,
    MARKET_BAR_SCHEMA_VERSION,
    BarInterval,
    MarketBarEnvelope,
)
from collectors.contracts.sec import validate_relative_artifact_path
from collectors.contracts.staging import (
    ManifestIntegrityError,
    StagingManifest,
    verify_staging_manifest,
)


_NY_TZ = ZoneInfo("America/New_York")
_EXPECTED_PARQUET_COLUMNS: Tuple[str, ...] = tuple(name for name, _ in MARKET_BAR_PARQUET_COLUMNS)
DEFAULT_PREFERRED_DAILY_VENUES: Tuple[str, ...] = ("yfinance", "sip", "iex_tops")


@dataclass(frozen=True)
class ZoneBMarketBar:
    """Zone B verified market bar enriched with NY trading-date and quote-midpoint helpers."""

    envelope: MarketBarEnvelope
    trading_date: str
    has_trades: bool
    has_halt: bool
    midpoint: Optional[float]

    def to_ohlcv_dict(self) -> Optional[Dict[str, Any]]:
        """Serialize a trade bar to the dict shape consumed by `MarketMetricsCalculator`.

        Returns `None` for zero-trade quote/halt-only intervals (`open`/`close` are `None`)
        so trade-OHLC event-study calculators never consume synthetic or missing prices.
        """
        if not self.has_trades:
            return None
        assert (
            self.envelope.open is not None
            and self.envelope.high is not None
            and self.envelope.low is not None
            and self.envelope.close is not None
        )
        return {
            "date": self.trading_date,
            "open": round(self.envelope.open, 4),
            "high": round(self.envelope.high, 4),
            "low": round(self.envelope.low, 4),
            "close": round(self.envelope.close, 4),
            "volume": float(self.envelope.volume),
            "feed_venue": self.envelope.feed_venue,
            "adjustment_basis": self.envelope.adjustment_basis,
            "halt_count": self.envelope.halt_count,
            "bar_interval": self.envelope.bar_interval,
        }


def _resolve_confined_artifact(staging_root: Path, relative_path: str) -> Path:
    normalized = validate_relative_artifact_path(relative_path)
    root_resolved = staging_root.resolve()
    current = root_resolved
    for part in Path(normalized).parts:
        current = current / part
        if current.is_symlink():
            raise ManifestIntegrityError(
                f"Symlink rejected in Zone B market diode artifact path: {relative_path!r}"
            )
    resolved = (root_resolved / normalized).resolve()
    if not resolved.is_relative_to(root_resolved):
        raise ManifestIntegrityError(
            f"Market artifact path escapes staging root: {relative_path!r}"
        )
    return resolved


def _symbol_variants(ticker: str) -> Tuple[str, ...]:
    cleaned = ticker.strip().upper()
    if not cleaned:
        return ()
    variants = [cleaned]
    if "." in cleaned:
        variants.append(cleaned.replace(".", "-"))
    if "-" in cleaned:
        variants.append(cleaned.replace("-", "."))
    return tuple(dict.fromkeys(variants))


def _coerce_utc_value(raw: Any) -> Any:
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            return raw.replace(tzinfo=timezone.utc)
        return raw.astimezone(timezone.utc)
    return raw


def load_verified_market_manifest(
    manifest_path: Union[str, Path],
    *,
    staging_root: Optional[Union[str, Path]] = None,
) -> StagingManifest:
    """Verify a `collectors.market` staging manifest (`stream == 'market'`) and all Parquet hashes."""
    mpath = Path(manifest_path)
    root = Path(staging_root) if staging_root is not None else None
    manifest = verify_staging_manifest(mpath, staging_root=root)
    if manifest.stream != "market":
        raise ManifestIntegrityError(
            f"Expected market staging manifest (stream='market'), found stream={manifest.stream!r}"
        )
    return manifest


def is_market_bar_payload(payload: Any) -> bool:
    """Return True when `payload` declares the canonical `market_bar.v1` diode schema version."""
    return isinstance(payload, Mapping) and payload.get("schema_version") == MARKET_BAR_SCHEMA_VERSION


def parse_kafka_market_bar(
    raw_message: Union[bytes, bytearray, str, Mapping[str, Any]],
) -> MarketBarEnvelope:
    """Parse and validate a `MarketBarEnvelope` (`market_bar.v1`) from Kafka bytes/JSON/dict."""
    try:
        if isinstance(raw_message, (bytes, bytearray)):
            return MarketBarEnvelope.model_validate_json(bytes(raw_message).decode("utf-8"))
        if isinstance(raw_message, str):
            return MarketBarEnvelope.model_validate_json(raw_message)
        if isinstance(raw_message, Mapping):
            return MarketBarEnvelope.model_validate(dict(raw_message))
        raise ManifestIntegrityError(
            f"Unsupported Kafka market payload type: {type(raw_message).__name__}"
        )
    except (UnicodeDecodeError, ValidationError, ValueError) as exc:
        raise ManifestIntegrityError(f"Invalid MarketBarEnvelope payload: {exc}") from exc


def iter_staged_market_bars(
    manifest_path: Union[str, Path],
    *,
    staging_root: Optional[Union[str, Path]] = None,
    symbols: Optional[Collection[str]] = None,
    bar_intervals: Optional[Collection[BarInterval]] = None,
    feed_venues: Optional[Collection[str]] = None,
) -> Iterator[MarketBarEnvelope]:
    """Stream cryptographically verified `MarketBarEnvelope`s from staged Zstd Parquet artifacts."""
    mpath = Path(manifest_path)
    root = Path(staging_root) if staging_root is not None else mpath.parent
    manifest = load_verified_market_manifest(mpath, staging_root=root)

    symbol_filter: Optional[frozenset[str]] = None
    if symbols is not None:
        expanded: List[str] = []
        for sym in symbols:
            expanded.extend(_symbol_variants(sym))
        symbol_filter = frozenset(expanded)

    interval_filter = frozenset(bar_intervals) if bar_intervals is not None else None
    venue_filter = (
        frozenset(v.strip().lower() for v in feed_venues if v.strip())
        if feed_venues is not None
        else None
    )

    for entry in manifest.artifacts:
        if entry.envelope_schema_version != MARKET_BAR_SCHEMA_VERSION:
            continue
        artifact_path = _resolve_confined_artifact(root, entry.relative_path)
        if not artifact_path.is_file():
            raise ManifestIntegrityError(
                f"Missing verified market Parquet artifact: {entry.relative_path!r}"
            )

        try:
            table = pq.read_table(artifact_path)
        except Exception as exc:
            raise ManifestIntegrityError(
                f"Failed to read market Parquet artifact {entry.relative_path!r}: {exc}"
            ) from exc

        actual_cols = tuple(table.schema.names)
        if actual_cols != _EXPECTED_PARQUET_COLUMNS:
            raise ManifestIntegrityError(
                f"Market Parquet schema mismatch in {entry.relative_path!r}: "
                f"expected {_EXPECTED_PARQUET_COLUMNS}, found {actual_cols}"
            )

        if table.num_rows != entry.record_count:
            raise ManifestIntegrityError(
                f"Record count mismatch in {entry.relative_path!r}: "
                f"manifest declared {entry.record_count}, found {table.num_rows}"
            )

        for row_idx, row in enumerate(table.to_pylist()):
            row["ts_utc"] = _coerce_utc_value(row.get("ts_utc"))
            if row.get("ts_close_utc") is not None:
                row["ts_close_utc"] = _coerce_utc_value(row.get("ts_close_utc"))
            row["ingested_at_utc"] = _coerce_utc_value(row.get("ingested_at_utc"))

            try:
                env = MarketBarEnvelope.model_validate(row)
            except ValidationError as exc:
                raise ManifestIntegrityError(
                    f"Invalid MarketBarEnvelope in {entry.relative_path}[{row_idx}]: {exc}"
                ) from exc

            if symbol_filter is not None and env.symbol not in symbol_filter:
                continue
            if interval_filter is not None and env.bar_interval not in interval_filter:
                continue
            if venue_filter is not None and env.feed_venue not in venue_filter:
                continue
            yield env


def load_staged_market_bars(
    manifest_path: Union[str, Path],
    *,
    staging_root: Optional[Union[str, Path]] = None,
    symbols: Optional[Collection[str]] = None,
    bar_intervals: Optional[Collection[BarInterval]] = None,
    feed_venues: Optional[Collection[str]] = None,
) -> Tuple[MarketBarEnvelope, ...]:
    """Eagerly load all verified `MarketBarEnvelope`s matching optional filters."""
    return tuple(
        iter_staged_market_bars(
            manifest_path,
            staging_root=staging_root,
            symbols=symbols,
            bar_intervals=bar_intervals,
            feed_venues=feed_venues,
        )
    )


def materialize_zone_b_market_bar(envelope: MarketBarEnvelope) -> ZoneBMarketBar:
    """Project a verified `MarketBarEnvelope` into YarnBall's Zone B market bar view."""
    trading_date = envelope.ts_utc.astimezone(_NY_TZ).date().isoformat()
    has_trades = envelope.open is not None and envelope.close is not None
    has_halt = envelope.halt_count > 0
    midpoint: Optional[float] = None
    if envelope.twap_bid is not None and envelope.twap_ask is not None:
        midpoint = 0.5 * (envelope.twap_bid + envelope.twap_ask)
    return ZoneBMarketBar(
        envelope=envelope,
        trading_date=trading_date,
        has_trades=has_trades,
        has_halt=has_halt,
        midpoint=midpoint,
    )


def iter_zone_b_market_bars(
    manifest_path: Union[str, Path],
    *,
    staging_root: Optional[Union[str, Path]] = None,
    symbols: Optional[Collection[str]] = None,
    bar_intervals: Optional[Collection[BarInterval]] = None,
    feed_venues: Optional[Collection[str]] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    require_trades: bool = False,
) -> Iterator[ZoneBMarketBar]:
    """Stream verified `ZoneBMarketBar` records filtered by date range and trade availability."""
    for env in iter_staged_market_bars(
        manifest_path,
        staging_root=staging_root,
        symbols=symbols,
        bar_intervals=bar_intervals,
        feed_venues=feed_venues,
    ):
        bar = materialize_zone_b_market_bar(env)
        if start_date is not None and bar.trading_date < start_date:
            continue
        if end_date is not None and bar.trading_date > end_date:
            continue
        if require_trades and not bar.has_trades:
            continue
        yield bar


def load_daily_ohlcv_series(
    manifest_path: Union[str, Path],
    ticker: str,
    *,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    staging_root: Optional[Union[str, Path]] = None,
    preferred_venues: Sequence[str] = DEFAULT_PREFERRED_DAILY_VENUES,
) -> List[Dict[str, Any]]:
    """Load chronologically sorted daily OHLCV dicts for `ticker` from a verified staging drop.

    When multiple venues supply a `1d` trade bar for the same trading date (for example both
    `yfinance` consolidated reference and `iex_tops`), resolves deterministically using
    `preferred_venues` precedence (earliest listed venue wins).
    """
    variants = _symbol_variants(ticker)
    if not variants:
        return []

    venue_rank: Dict[str, int] = {
        venue.strip().lower(): idx for idx, venue in enumerate(preferred_venues) if venue.strip()
    }
    fallback_rank = len(venue_rank) + 1

    best_by_date: Dict[str, Tuple[int, Dict[str, Any]]] = {}
    daily_intervals: Tuple[BarInterval, ...] = ("1d",)
    for bar in iter_zone_b_market_bars(
        manifest_path,
        staging_root=staging_root,
        symbols=variants,
        bar_intervals=daily_intervals,
        start_date=start_date,
        end_date=end_date,
        require_trades=True,
    ):
        ohlcv = bar.to_ohlcv_dict()
        if ohlcv is None:
            continue
        rank = venue_rank.get(bar.envelope.feed_venue, fallback_rank)
        existing = best_by_date.get(bar.trading_date)
        if existing is None or rank < existing[0]:
            best_by_date[bar.trading_date] = (rank, ohlcv)

    return [best_by_date[d][1] for d in sorted(best_by_date.keys())]


class StagedMarketDiodeClient:
    """Offline Zone B market data reader replacing outbound market OHLCV clients."""

    def __init__(
        self,
        *,
        manifest_path: Optional[Union[str, Path]] = None,
        staging_root: Optional[Union[str, Path]] = None,
        benchmark_ticker: str = "SPY",
        preferred_venues: Sequence[str] = DEFAULT_PREFERRED_DAILY_VENUES,
    ) -> None:
        self.manifest_path: Optional[Path] = Path(manifest_path) if manifest_path is not None else None
        self.staging_root: Optional[Path] = Path(staging_root) if staging_root is not None else None
        self.benchmark_ticker = benchmark_ticker.strip().upper() or "SPY"
        self.preferred_venues: Tuple[str, ...] = tuple(preferred_venues)

    def fetch_historical_ohlcv(
        self,
        ticker: str,
        start_date: str,
        end_date: str,
    ) -> List[Dict[str, Any]]:
        """Read daily OHLCV history strictly from the configured Zone B staged manifest."""
        if self.manifest_path is None:
            raise RuntimeError(
                "Zone B StagedMarketDiodeClient requires an offline staged market manifest_path; "
                "outbound yfinance fetching is prohibited in Zone B (ADR-00053)."
            )
        return load_daily_ohlcv_series(
            self.manifest_path,
            ticker,
            start_date=start_date,
            end_date=end_date,
            staging_root=self.staging_root,
            preferred_venues=self.preferred_venues,
        )

    def fetch_benchmark_ohlcv(self, start_date: str, end_date: str) -> List[Dict[str, Any]]:
        """Read benchmark daily OHLCV history strictly from the configured staged manifest."""
        return self.fetch_historical_ohlcv(self.benchmark_ticker, start_date, end_date)


__all__ = [
    "DEFAULT_PREFERRED_DAILY_VENUES",
    "ManifestIntegrityError",
    "StagedMarketDiodeClient",
    "ZoneBMarketBar",
    "is_market_bar_payload",
    "iter_staged_market_bars",
    "iter_zone_b_market_bars",
    "load_daily_ohlcv_series",
    "load_staged_market_bars",
    "load_verified_market_manifest",
    "materialize_zone_b_market_bar",
    "parse_kafka_market_bar",
]
