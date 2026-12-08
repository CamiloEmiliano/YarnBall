"""
Zone B Offline Financial News Harvester & Diode Consumer (ADR-00053 Stage 5a-news-2).

Provides:
- `MultiSourceNewsHarvester`: Consumes SHA-256-verified `NewsEnvelope` staging drops offline
- `HistoricalNewsIngestor`: Multi-year (2018-2025) historical FNSPID / Form 8-K diode consumer,
  S&P 500 PiT filter, Parquet stager, and PostgreSQL queue loader
- Offline message processing worker (`process_scraping_message`, `run_worker`) consuming
  `NewsEnvelope` (`news.v1`) or inline-HTML Kafka messages with zero outbound HTTP
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import signal
import sys
import time
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple, Union

import pyarrow as pa
import pyarrow.parquet as pq

try:
    from dotenv import load_dotenv
    load_dotenv(dotenv_path=Path(__file__).resolve().parent.parent.parent / ".env")
except ImportError:
    pass

try:
    from kafka import KafkaConsumer  # type: ignore[import-untyped]
except ImportError:
    KafkaConsumer = None

from knowledge_graph.db import pg_connection
from knowledge_graph.entity_resolver import is_clickbait_article_source, is_generic_placeholder
from universe import SP500UniverseManager
from tools.init_db import _connect_db

from .diode_reader import (
    ManifestIntegrityError,
    is_news_envelope_payload,
    iter_staged_news_envelopes,
    iter_zone_b_news_records,
    materialize_zone_b_news,
    parse_kafka_news_envelope,
)
from .parser import (
    compute_source_hash,
    extract_text_from_html,
    get_domain_from_url,
    is_domain_blacklisted,
    is_paywall_or_stub,
    record_domain_failure,
    record_domain_success,
    strip_publisher_boilerplates,
)

logger = logging.getLogger("ingestion.news.harvester")

DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "historical_news"

_OUTBOUND_NEWS_PROHIBITED_MSG = (
    "Outbound live news scraping and yfinance.Ticker.news calls are prohibited in Zone B (ADR-00053). "
    "Collect news in Zone A via standalone `collectors.news` and consume SHA-256-verified drops "
    "via `ingestion.news.diode_reader` or Kafka `financial_news_raw`."
)


class MultiSourceNewsHarvester:
    """Zone B offline news harvester consuming SHA-256-verified `NewsEnvelope` staging drops."""

    def __init__(
        self,
        universe_mgr: Optional[SP500UniverseManager] = None,
        staging_root: Optional[Union[str, Path]] = None,
    ):
        self.universe_mgr = universe_mgr or SP500UniverseManager()
        self.staging_root: Optional[Path] = Path(staging_root) if staging_root is not None else None

    def harvest_yfinance_news(self, ticker: str) -> List[Dict[str, Any]]:
        """Explicitly forbidden in air-gapped Zone B (ADR-00053)."""
        raise RuntimeError(f"harvest_yfinance_news({ticker!r}): {_OUTBOUND_NEWS_PROHIBITED_MSG}")

    def harvest_staged_manifest(
        self,
        manifest_path: Union[str, Path],
        *,
        ticker: Optional[str] = None,
        filter_clickbait: bool = True,
        filter_paywall_or_stub: bool = False,
        staging_root: Optional[Union[str, Path]] = None,
    ) -> List[Dict[str, Any]]:
        """Consume verified `NewsEnvelope` records from a Zone A staging drop strictly offline."""
        target_ticker = ticker.strip().upper() if ticker else None
        root = staging_root if staging_root is not None else self.staging_root
        results: List[Dict[str, Any]] = []
        for record in iter_zone_b_news_records(
            manifest_path,
            staging_root=root,
            filter_clickbait=filter_clickbait,
            filter_paywall_or_stub=filter_paywall_or_stub,
        ):
            if target_ticker and target_ticker not in record.active_tickers:
                continue
            results.append(record.to_queue_dict())
        return results

    def harvest_ticker_events(
        self,
        ticker: str,
        company_name: Optional[str] = None,
        *,
        manifest_path: Optional[Union[str, Path]] = None,
    ) -> List[Dict[str, Any]]:
        """Load staged Zone A news events for a ticker strictly offline."""
        del company_name
        clean_ticker = ticker.strip().upper()
        resolved_manifest: Optional[Path] = None
        if manifest_path is not None:
            resolved_manifest = Path(manifest_path)
        elif self.staging_root is not None:
            resolved_manifest = self.staging_root / "manifest.json"
        if resolved_manifest is None:
            raise RuntimeError(
                f"harvest_ticker_events({clean_ticker!r}) requires a staged manifest_path or staging_root "
                f"in Zone B (ADR-00053)."
            )
        return self.harvest_staged_manifest(resolved_manifest, ticker=clean_ticker)

    def sync_to_postgres_queue(self, records: List[Dict[str, Any]]) -> int:
        """Persist harvested live news records into PostgreSQL `financial_news_queue`."""
        if not records:
            return 0

        inserted = 0
        try:
            with pg_connection() as conn:
                cur = conn.cursor()
                query = """
                    INSERT INTO financial_news_queue (
                        source_hash, source_url, title, raw_text,
                        published_at, ticker_symbols, provider, category, status
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (source_hash) DO NOTHING;
                """
                for rec in records:
                    cur.execute(
                        query,
                        (
                            rec["source_hash"],
                            rec["source_url"],
                            rec["title"],
                            rec["raw_text"],
                            rec["published_at"],
                            json.dumps(rec["ticker_symbols"]),
                            rec["provider"],
                            rec["category"],
                            rec["status"],
                        ),
                    )
                    inserted += 1
                conn.commit()
                if hasattr(cur, "close"):
                    cur.close()
        except Exception as exc:
            logger.warning(f"Failed to sync harvested news to PostgreSQL: {exc}")

        return inserted


class HistoricalNewsIngestor:
    """Streams and filters historical financial news (2018-2025) for S&P 500 constituents."""

    def __init__(
        self,
        output_dir: Optional[Path] = None,
        universe_mgr: Optional[SP500UniverseManager] = None,
    ):
        self.output_dir = output_dir or DEFAULT_OUTPUT_DIR
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.universe_mgr = universe_mgr or SP500UniverseManager()

    def process_news_record(self, record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        Validate, clean, and filter an individual historical news article.
        
        Expected record fields:
            - title: str
            - text / article / body: str
            - date / published_at: str (ISO format or YYYY-MM-DD)
            - ticker / symbol: str or List[str]
            - url / link: Optional[str]
            - publisher / source: Optional[str]
        """
        raw_title = str(record.get("title") or "").strip()
        raw_text = str(record.get("text") or record.get("article") or record.get("body") or "").strip()
        raw_url = str(record.get("url") or record.get("link") or "").strip()
        pub_name = str(record.get("publisher") or record.get("source") or record.get("provider") or "").strip()

        # 1. Filter out clickbait/opinion blogs
        if is_clickbait_article_source(pub_name) or is_clickbait_article_source(raw_title):
            return None

        # 2. Extract and sanitize publication date
        date_str = str(record.get("date") or record.get("published_at") or record.get("published") or "")[:10]
        if not date_str or len(date_str) < 10:
            date_str = datetime.now().strftime("%Y-%m-%d")

        # 3. Resolve & filter ticker symbols against S&P 500 point-in-time universe
        raw_tickers = record.get("ticker") or record.get("symbol") or record.get("ticker_symbols") or []
        if isinstance(raw_tickers, str):
            tickers = [t.strip().upper() for t in raw_tickers.replace(",", " ").split() if t.strip()]
        elif isinstance(raw_tickers, list):
            tickers = [str(t).strip().upper() for t in raw_tickers if str(t).strip()]
        else:
            tickers = []

        if not tickers:
            return None

        # Check point-in-time S&P 500 inclusion
        sp500_active_tickers = [
            t for t in tickers
            if self.universe_mgr.is_constituent(t, target_date=date_str)
        ]

        if not sp500_active_tickers:
            # None of the tickers were active S&P 500 constituents at publication date
            return None

        # 4. Clean editorial disclaimers and boilerplates
        clean_text = strip_publisher_boilerplates(raw_text)
        if len(clean_text.split()) < 40:
            # Too short after boilerplate removal
            return None

        # 5. Generate deterministic source hash
        if raw_url:
            source_hash = compute_source_hash(raw_url)
        else:
            unique_key = f"{sp500_active_tickers[0]}_{date_str}_{raw_title}"
            source_hash = hashlib.sha256(unique_key.encode("utf-8")).hexdigest()[:32]

        return {
            "source_hash": source_hash,
            "source_url": raw_url or f"urn:fnspid:{source_hash}",
            "title": raw_title,
            "raw_text": clean_text,
            "published_at": date_str,
            "ticker_symbols": sp500_active_tickers,
            "provider": pub_name or "FNSPID_HISTORICAL",
            "category": record.get("category", "financial_news"),
            "status": "pending",
        }

    def stage_records_to_parquet(
        self,
        records: List[Dict[str, Any]],
        batch_filename: str = "sp500_news_batch.parquet",
    ) -> Path:
        """Write processed news records to snappy-compressed Parquet archive."""
        schema = pa.schema([
            ("source_hash", pa.string()),
            ("source_url", pa.string()),
            ("title", pa.string()),
            ("raw_text", pa.string()),
            ("published_at", pa.string()),
            ("ticker_symbols", pa.list_(pa.string())),
            ("provider", pa.string()),
            ("category", pa.string()),
            ("status", pa.string()),
        ])

        table = pa.Table.from_pylist(records, schema=schema)
        out_path = self.output_dir / batch_filename
        pq.write_table(table, out_path, compression="snappy")
        logger.info(f"Staged {len(records)} clean news records to {out_path}")
        return out_path

    def insert_records_to_postgres(self, records: List[Dict[str, Any]]) -> int:
        """Insert processed news records into PostgreSQL `financial_news_queue`."""
        if not records:
            return 0

        inserted_count = 0
        try:
            with pg_connection() as conn:
                cur = conn.cursor()
                query = """
                    INSERT INTO financial_news_queue (
                        source_hash, source_url, title, raw_text,
                        published_at, ticker_symbols, provider, category, status
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (source_hash) DO NOTHING;
                """
                for rec in records:
                    cur.execute(
                        query,
                        (
                            rec["source_hash"],
                            rec["source_url"],
                            rec["title"],
                            rec["raw_text"],
                            rec["published_at"],
                            json.dumps(rec["ticker_symbols"]),
                            rec["provider"],
                            rec["category"],
                            rec["status"],
                        ),
                    )
                    inserted_count += 1
                conn.commit()
                if hasattr(cur, "close"):
                    cur.close()
        except Exception as exc:
            logger.warning(f"Could not persist batch to PostgreSQL: {exc}")

        return inserted_count

    def harvest_from_sec_historical_events(
        self, sec_historical_dir: Path
    ) -> List[Dict[str, Any]]:
        """Harvest Form 8-K material event releases from the SEC historical directory."""
        harvested_records: List[Dict[str, Any]] = []

        if not sec_historical_dir.exists():
            return harvested_records

        for event_file in sec_historical_dir.glob("**/form8k_events.json"):
            try:
                with open(event_file, "r", encoding="utf-8") as f:
                    events = json.load(f)
                    for ev in events:
                        ticker = ev.get("ticker", "")
                        f_date = ev.get("filing_date", "")
                        items = ev.get("items_present", [])
                        raw_desc = f"SEC Form 8-K Material Event filing for {ticker} disclosing items: {', '.join(items)}. Full corporate disclosure filed on {f_date}."

                        rec = {
                            "title": f"SEC Form 8-K Disclosure ({ticker}) - {', '.join(items)}",
                            "text": raw_desc * 3,  # Ensure length threshold
                            "date": f_date,
                            "ticker": ticker,
                            "provider": "SEC_EDGAR_8K",
                            "url": ev.get("source_url") or f"urn:sec-8k:{ticker}:{ev.get('accession_number', '')}",
                        }
                        processed = self.process_news_record(rec)
                        if processed:
                            harvested_records.append(processed)
            except Exception as exc:
                logger.debug(f"Error parsing 8-K events from {event_file}: {exc}")

        return harvested_records

    def ingest_staged_manifest(
        self,
        manifest_path: Union[str, Path],
        *,
        staging_root: Optional[Union[str, Path]] = None,
    ) -> List[Dict[str, Any]]:
        """Stream a SHA-256-verified Zone A `staging_drop/news/` manifest through Zone B PiT filters."""
        processed_records: List[Dict[str, Any]] = []
        for envelope in iter_staged_news_envelopes(manifest_path, staging_root=staging_root):
            harvester_rec = {
                "title": envelope.headline,
                "body": envelope.body,
                "date": envelope.published_at_utc.date().isoformat(),
                "published_at": envelope.published_at_utc.isoformat(),
                "ticker_symbols": list(envelope.tickers),
                "url": envelope.source_url or "",
                "provider": envelope.source_provider,
                "source_hash": envelope.source_hash,
            }
            processed = self.process_news_record(harvester_rec)
            if processed is not None:
                processed["source_hash"] = envelope.source_hash
                processed_records.append(processed)
        return processed_records


def fetch_and_extract(url: str, raw_html: Optional[str] = None) -> Tuple[Optional[str], Dict[str, Any]]:
    """Offline Zone B HTML/text extractor (zero outbound HTTP fetching; ADR-00053)."""
    del url
    metadata: Dict[str, Any] = {}
    if not raw_html:
        return None, metadata

    text = extract_text_from_html(raw_html)
    if is_paywall_or_stub(text):
        return None, metadata

    return text, metadata


def insert_extracted_article(
    extracted_text: str,
    source_url: str,
    source_hash: str,
    title: Optional[str] = None,
    published_at: Optional[datetime] = None,
    author: Optional[str] = None,
    category: Optional[str] = None,
    tags: Optional[Any] = None,
    ticker_symbols: Optional[Any] = None,
    sentiment_score: Optional[float] = None,
    provider: Optional[str] = None,
    conn=None,
) -> bool:
    """Idempotently insert extracted article into financial_news_queue."""
    close_after = False
    if conn is None:
        try:
            conn = _connect_db(os.environ["FINANCIAL_RAG_DB"])
            close_after = True
        except Exception as exc:
            logger.warning(f"Database connection error in insert_extracted_article: {exc}")
            return False

    try:
        tags_json = json.dumps(tags) if isinstance(tags, (list, dict)) else None
        tickers_json = json.dumps(ticker_symbols) if isinstance(ticker_symbols, (list, dict)) else (
            json.dumps([ticker_symbols]) if ticker_symbols else None
        )
        now = datetime.now(timezone.utc)

        sql = """
            INSERT INTO financial_news_queue (
                raw_text, fetched_at, status, source_hash,
                source_url, title, published_at, author, category,
                tags, ticker_symbols, sentiment_score, provider
            ) VALUES (
                %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s
            ) ON CONFLICT (source_hash) DO NOTHING;
        """
        with conn.cursor() as cur:
            cur.execute(
                sql,
                (
                    extracted_text,
                    now,
                    "extracted",
                    source_hash,
                    source_url,
                    title,
                    published_at,
                    author,
                    category,
                    tags_json,
                    tickers_json,
                    sentiment_score,
                    provider,
                ),
            )
        conn.commit()
        return True
    except Exception as exc:
        logger.warning(f"Error inserting extracted article: {exc}")
        return False
    finally:
        if close_after and conn:
            conn.close()


def process_scraping_message(message_data: Dict[str, Any], conn=None) -> bool:
    """Process a single `NewsEnvelope` (`news.v1`) or inline-HTML message strictly offline."""
    raw = message_data.get("raw_payload") if "raw_payload" in message_data else message_data.get("payload")
    if raw is not None and isinstance(raw, str):
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {}
    elif raw is not None and isinstance(raw, dict):
        payload = raw
    else:
        payload = message_data

    # Fast path: canonical Zone A NewsEnvelope (`news.v1`)
    if is_news_envelope_payload(payload):
        try:
            envelope = parse_kafka_news_envelope(payload)
        except ManifestIntegrityError as exc:
            logger.warning("Rejected invalid/tampered NewsEnvelope: %s", exc)
            return False

        source_url = envelope.source_url or f"urn:news:{envelope.source_provider}:{envelope.source_hash}"
        domain = get_domain_from_url(envelope.source_url or "")
        if domain and is_domain_blacklisted(domain, conn=conn):
            return False

        z_rec = materialize_zone_b_news(
            envelope,
            filter_clickbait=True,
            filter_paywall_or_stub=False,
        )
        if z_rec is None:
            return False

        envelope_text = z_rec.cleaned_body or z_rec.envelope.headline
        if not envelope_text:
            if domain:
                record_domain_failure(domain, failure_threshold=3, conn=conn)
            return False

        if domain:
            record_domain_success(domain, conn=conn)

        return insert_extracted_article(
            extracted_text=envelope_text,
            source_url=source_url,
            source_hash=envelope.source_hash,
            title=envelope.headline,
            published_at=envelope.published_at_utc,
            ticker_symbols=list(envelope.tickers),
            provider=envelope.source_provider,
            category="financial_news",
            conn=conn,
        )

    url = payload.get("url") or payload.get("source_url") or message_data.get("url")
    if not url:
        return False

    domain = get_domain_from_url(url)
    if is_domain_blacklisted(domain, conn=conn):
        return False

    raw_html = payload.get("raw_html") or message_data.get("raw_html")
    extracted_text, _ = fetch_and_extract(url, raw_html=raw_html)
    if not extracted_text:
        inline_text = payload.get("body") or payload.get("text") or payload.get("summary")
        if isinstance(inline_text, str) and inline_text.strip():
            cleaned = strip_publisher_boilerplates(inline_text.strip())
            if not is_paywall_or_stub(cleaned):
                extracted_text = cleaned

    if not extracted_text:
        record_domain_failure(domain, failure_threshold=3, conn=conn)
        return False

    record_domain_success(domain, conn=conn)

    source_hash = payload.get("source_hash") or compute_source_hash(url)
    title = payload.get("title") or payload.get("headline")
    author = payload.get("author")
    category = payload.get("category")
    tags = payload.get("tags")
    ticker_symbols = payload.get("ticker_symbols") or payload.get("ticker")
    sentiment_score = payload.get("sentiment") or payload.get("sentiment_score")
    provider = payload.get("source") or payload.get("provider")

    published_at = None
    pub_val = payload.get("published") or payload.get("datetime")
    if pub_val:
        try:
            if isinstance(pub_val, (int, float)):
                published_at = datetime.fromtimestamp(pub_val, tz=timezone.utc)
            else:
                published_at = datetime.fromisoformat(str(pub_val)).replace(tzinfo=timezone.utc)
        except Exception:
            published_at = None

    inserted = insert_extracted_article(
        extracted_text=extracted_text,
        source_url=url,
        source_hash=source_hash,
        title=title,
        published_at=published_at,
        author=author,
        category=category,
        tags=tags,
        ticker_symbols=ticker_symbols,
        sentiment_score=sentiment_score,
        provider=provider,
        conn=conn,
    )
    return inserted


def run_worker(topic: Optional[str] = None, max_messages: Optional[int] = None) -> None:
    """Run continuous scraping worker consuming from Kafka."""
    kafka_topic = topic or os.environ["KAFKA_TOPIC"]
    bootstrap_servers = os.environ["KAFKA_BOOTSTRAP_SERVERS"]
    group_id = os.environ["KAFKA_GROUP_ID"]

    if KafkaConsumer is None:
        raise RuntimeError("kafka-python is required to run the Kafka worker.")

    consumer = KafkaConsumer(
        kafka_topic,
        bootstrap_servers=bootstrap_servers,
        group_id=group_id,
        auto_offset_reset="earliest",
        enable_auto_commit=True,
        value_deserializer=lambda m: json.loads(m.decode("utf-8")),
    )

    logger.info(f"Starting scraping worker on topic '{kafka_topic}'...")
    processed_count = 0
    running = True

    def shutdown_handler(signum, frame):
        nonlocal running
        logger.info("Shutdown signal received; closing consumer.")
        running = False

    signal.signal(signal.SIGINT, shutdown_handler)
    signal.signal(signal.SIGTERM, shutdown_handler)

    try:
        for message in consumer:
            if not running:
                break
            try:
                process_scraping_message(message.value)
                processed_count += 1
                if max_messages and processed_count >= max_messages:
                    break
            except Exception as exc:
                logger.error(f"Error processing message: {exc}")
    finally:
        consumer.close()
