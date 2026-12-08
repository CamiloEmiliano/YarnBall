"""Zone B offline financial news diode reader & YarnBall policy adapter (ADR-00053 Stage 5a-news-1).

Consumes lossless, SHA-256-verified `NewsEnvelope` (`news.v1`) payloads across the one-way
data diode with ZERO outbound HTTP and ZERO Zone A collector client imports:
1. Cryptographically verifies `StagingManifest` (`stream == 'news'`) and every referenced
   NDJSON shard under strict path/symlink confinement (`staging_drop/news/`).
2. Parses and verifies live Kafka `financial_news_raw` `NewsEnvelope` payloads.
3. Applies YarnBall's Zone B analytical policies strictly downstream of collection:
   publisher boilerplate stripping, paywall/stub classification, clickbait classification,
   and optional Point-in-Time S&P 500 constituent filtering.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, Mapping, Optional, Tuple, Union

from pydantic import ValidationError

from collectors.contracts.news import NEWS_SCHEMA_VERSION, NewsEnvelope
from collectors.contracts.sec import validate_relative_artifact_path
from collectors.contracts.staging import (
    ManifestIntegrityError,
    StagingManifest,
    verify_staging_manifest,
)
from knowledge_graph.entity_resolver import is_clickbait_article_source

from .parser import (
    get_domain_from_url,
    is_paywall_or_stub,
    strip_publisher_boilerplates,
)

DEFAULT_MIN_NEWS_WORD_COUNT: int = 40


@dataclass(frozen=True)
class ZoneBNewsRecord:
    """Zone B verified news item enriched with YarnBall editorial & PiT universe metadata."""

    envelope: NewsEnvelope
    cleaned_body: str
    combined_text: str
    domain: str
    published_date: str
    active_tickers: Tuple[str, ...]
    is_clickbait: bool
    is_paywall_or_stub: bool

    def to_queue_dict(self, *, status: str = "pending", category: str = "financial_news") -> Dict[str, Any]:
        """Serialize to YarnBall's PostgreSQL `financial_news_queue` / Parquet staging record shape."""
        source_url = self.envelope.source_url or f"urn:news:{self.envelope.source_provider}:{self.envelope.source_hash}"
        return {
            "source_hash": self.envelope.source_hash,
            "source_url": source_url,
            "title": self.envelope.headline,
            "raw_text": self.cleaned_body or self.envelope.headline,
            "published_at": self.envelope.published_at_utc.isoformat(),
            "fetched_at": self.envelope.ingested_at_utc.isoformat(),
            "ticker_symbols": list(self.active_tickers),
            "provider": self.envelope.source_provider,
            "category": category,
            "status": status,
            "external_id": self.envelope.external_id,
            "schema_version": self.envelope.schema_version,
        }

    def to_harvester_record(self) -> Dict[str, Any]:
        """Convert to the input mapping expected by `HistoricalNewsIngestor.process_news_record`."""
        return {
            "title": self.envelope.headline,
            "body": self.envelope.body,
            "date": self.published_date,
            "published_at": self.envelope.published_at_utc.isoformat(),
            "tickers": list(self.envelope.tickers),
            "url": self.envelope.source_url or "",
            "provider": self.envelope.source_provider,
            "external_id": self.envelope.external_id,
            "source_hash": self.envelope.source_hash,
        }


def _resolve_confined_artifact(staging_root: Path, relative_path: str) -> Path:
    normalized = validate_relative_artifact_path(relative_path)
    root_resolved = staging_root.resolve()
    current = root_resolved
    for part in Path(normalized).parts:
        current = current / part
        if current.is_symlink():
            raise ManifestIntegrityError(
                f"Symlink rejected in Zone B news diode artifact path: {relative_path!r}"
            )
    resolved = (root_resolved / normalized).resolve()
    if not resolved.is_relative_to(root_resolved):
        raise ManifestIntegrityError(
            f"News artifact path escapes staging root: {relative_path!r}"
        )
    return resolved


def load_verified_news_manifest(
    manifest_path: Union[str, Path],
    *,
    staging_root: Optional[Union[str, Path]] = None,
) -> StagingManifest:
    """Verify a `collectors.news` staging manifest (`stream == 'news'`) and all shard hashes."""
    mpath = Path(manifest_path)
    root = Path(staging_root) if staging_root is not None else None
    manifest = verify_staging_manifest(mpath, staging_root=root)
    if manifest.stream != "news":
        raise ManifestIntegrityError(
            f"Expected news staging manifest (stream='news'), found stream={manifest.stream!r}"
        )
    return manifest


def is_news_envelope_payload(payload: Any) -> bool:
    """Return True when `payload` declares the canonical `news.v1` diode schema version."""
    return isinstance(payload, Mapping) and payload.get("schema_version") == NEWS_SCHEMA_VERSION


def parse_kafka_news_envelope(
    raw_message: Union[bytes, bytearray, str, Mapping[str, Any]],
) -> NewsEnvelope:
    """Parse and cryptographically verify a `NewsEnvelope` (`news.v1`) from Kafka bytes/JSON/dict."""
    try:
        if isinstance(raw_message, (bytes, bytearray)):
            envelope = NewsEnvelope.model_validate_json(bytes(raw_message).decode("utf-8"))
        elif isinstance(raw_message, str):
            envelope = NewsEnvelope.model_validate_json(raw_message)
        elif isinstance(raw_message, Mapping):
            envelope = NewsEnvelope.model_validate(dict(raw_message))
        else:
            raise ManifestIntegrityError(
                f"Unsupported Kafka news payload type: {type(raw_message).__name__}"
            )
    except (UnicodeDecodeError, ValidationError, ValueError) as exc:
        raise ManifestIntegrityError(f"Invalid NewsEnvelope payload: {exc}") from exc

    if not envelope.verify_source_hash():
        raise ManifestIntegrityError(
            f"NewsEnvelope source_hash mismatch for provider={envelope.source_provider!r} "
            f"headline={envelope.headline[:60]!r}"
        )
    return envelope


def iter_staged_news_envelopes(
    manifest_path: Union[str, Path],
    *,
    staging_root: Optional[Union[str, Path]] = None,
) -> Iterator[NewsEnvelope]:
    """Stream cryptographically verified `NewsEnvelope`s from a staged NDJSON manifest drop."""
    mpath = Path(manifest_path)
    root = Path(staging_root) if staging_root is not None else mpath.parent
    manifest = load_verified_news_manifest(mpath, staging_root=root)

    for entry in manifest.artifacts:
        if entry.envelope_schema_version != NEWS_SCHEMA_VERSION:
            continue
        shard_path = _resolve_confined_artifact(root, entry.relative_path)
        if not shard_path.is_file():
            raise ManifestIntegrityError(
                f"Missing verified news shard artifact: {entry.relative_path!r}"
            )
        parsed_count = 0
        with shard_path.open("r", encoding="utf-8") as handle:
            for line_no, raw_line in enumerate(handle, start=1):
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    env = parse_kafka_news_envelope(stripped)
                except ManifestIntegrityError as exc:
                    raise ManifestIntegrityError(
                        f"Integrity failure in {entry.relative_path}:{line_no}: {exc}"
                    ) from exc
                parsed_count += 1
                yield env

        if parsed_count != entry.record_count:
            raise ManifestIntegrityError(
                f"Record count mismatch in {entry.relative_path!r}: "
                f"manifest declared {entry.record_count}, found {parsed_count}"
            )


def load_staged_news_envelopes(
    manifest_path: Union[str, Path],
    *,
    staging_root: Optional[Union[str, Path]] = None,
) -> Tuple[NewsEnvelope, ...]:
    """Eagerly load all verified `NewsEnvelope`s from a staged `collectors.news` manifest."""
    return tuple(iter_staged_news_envelopes(manifest_path, staging_root=staging_root))


def materialize_zone_b_news(
    envelope: NewsEnvelope,
    *,
    min_word_count: int = DEFAULT_MIN_NEWS_WORD_COUNT,
    filter_clickbait: bool = False,
    filter_paywall_or_stub: bool = False,
    universe_mgr: Optional[Any] = None,
) -> Optional[ZoneBNewsRecord]:
    """Verify `envelope` and apply YarnBall Zone B editorial, paywall, and PiT universe policies."""
    if not envelope.verify_source_hash():
        raise ManifestIntegrityError(
            f"NewsEnvelope source_hash mismatch for source_hash={envelope.source_hash!r}"
        )

    published_date = envelope.published_at_utc.date().isoformat()
    cleaned_body = strip_publisher_boilerplates(envelope.body) if envelope.body else ""
    combined_text = (
        f"{envelope.headline}\n\n{cleaned_body}".strip() if cleaned_body else envelope.headline
    )
    domain = get_domain_from_url(envelope.source_url or "")

    clickbait_flag = bool(
        is_clickbait_article_source(envelope.source_provider)
        or is_clickbait_article_source(envelope.headline)
    )
    if filter_clickbait and clickbait_flag:
        return None

    body_for_stub_check = cleaned_body if cleaned_body else envelope.headline
    paywall_or_stub_flag = is_paywall_or_stub(body_for_stub_check, min_word_count=min_word_count)
    if filter_paywall_or_stub and paywall_or_stub_flag:
        return None

    active_tickers: Tuple[str, ...] = envelope.tickers
    if universe_mgr is not None:
        filtered = tuple(
            ticker
            for ticker in envelope.tickers
            if universe_mgr.is_constituent(ticker, target_date=published_date)
        )
        if not filtered:
            return None
        active_tickers = filtered

    return ZoneBNewsRecord(
        envelope=envelope,
        cleaned_body=cleaned_body,
        combined_text=combined_text,
        domain=domain,
        published_date=published_date,
        active_tickers=active_tickers,
        is_clickbait=clickbait_flag,
        is_paywall_or_stub=paywall_or_stub_flag,
    )


def iter_zone_b_news_records(
    manifest_path: Union[str, Path],
    *,
    staging_root: Optional[Union[str, Path]] = None,
    min_word_count: int = DEFAULT_MIN_NEWS_WORD_COUNT,
    filter_clickbait: bool = False,
    filter_paywall_or_stub: bool = False,
    universe_mgr: Optional[Any] = None,
) -> Iterator[ZoneBNewsRecord]:
    """Stream verified staged `NewsEnvelope`s through YarnBall Zone B editorial & PiT filters."""
    for env in iter_staged_news_envelopes(manifest_path, staging_root=staging_root):
        record = materialize_zone_b_news(
            env,
            min_word_count=min_word_count,
            filter_clickbait=filter_clickbait,
            filter_paywall_or_stub=filter_paywall_or_stub,
            universe_mgr=universe_mgr,
        )
        if record is not None:
            yield record


__all__ = [
    "DEFAULT_MIN_NEWS_WORD_COUNT",
    "ManifestIntegrityError",
    "ZoneBNewsRecord",
    "is_news_envelope_payload",
    "iter_staged_news_envelopes",
    "iter_zone_b_news_records",
    "load_staged_news_envelopes",
    "load_verified_news_manifest",
    "materialize_zone_b_news",
    "parse_kafka_news_envelope",
]
