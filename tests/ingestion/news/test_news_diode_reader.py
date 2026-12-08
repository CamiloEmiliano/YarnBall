"""Cross-repo Zone A -> Zone B financial news diode reader tests (ADR-00053 Stage 5a-news-1)."""

from __future__ import annotations

import ast
from datetime import date, datetime, timezone
import json
from pathlib import Path

import pytest

from collectors.contracts.kafka import InMemoryPublisher
from collectors.contracts.news import NEWS_SCHEMA_VERSION, NewsEnvelope
from collectors.news import emit_news_staging_drop, publish_news_to_kafka
from collectors.sec import RawSecFiling, emit_filings_staging_drop
from ingestion.news.diode_reader import (
    ManifestIntegrityError,
    is_news_envelope_payload,
    iter_zone_b_news_records,
    load_staged_news_envelopes,
    materialize_zone_b_news,
    parse_kafka_news_envelope,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


class _FakeUniverseManager:
    def __init__(self, active: set[str]) -> None:
        self._active = active

    def is_constituent(self, ticker: str, target_date: str | None = None) -> bool:
        del target_date
        return ticker.upper() in self._active


def _utc(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 3, 15, hour, minute, 0, tzinfo=timezone.utc)


def test_zone_a_lossless_ndjson_to_zone_b_policy_roundtrip(tmp_path: Path) -> None:
    """collectors.news emits all articles losslessly; YarnBall applies editorial, stub & PiT universe policies in Zone B."""
    substantive_body = (
        "Apple confirmed that an equipment outage at a primary Taiwanese wafer packaging facility "
        "delayed advanced processor assembly shipments by three weeks across North American and "
        "European supply corridors while secondary suppliers ramp backup cleanroom capacity to "
        "stabilize quarterly hardware production schedules for enterprise customers.\n\n"
        "Disclosure: The Motley Fool owns shares of Apple and recommends long-term holdings."
    )
    clean_env = NewsEnvelope.build(
        source_provider="reuters",
        published_at_utc=_utc(13, 30),
        ingested_at_utc=_utc(13, 35),
        headline="Apple supplier faces packaging facility outage",
        body=substantive_body,
        tickers=("AAPL", "TSM"),
        external_id="reuters-001",
        source_url="https://www.reuters.com/technology/apple-packaging-outage",
    )
    clickbait_env = NewsEnvelope.build(
        source_provider="Motley Fool",
        published_at_utc=_utc(14, 0),
        ingested_at_utc=_utc(14, 5),
        headline="3 Unstoppable Stocks to Buy Now",
        body="Subscribe to continue reading this exclusive stock pick.",
        tickers=("AAPL",),
        external_id="mf-002",
        source_url="https://www.fool.com/investing/3-stocks",
    )
    non_sp500_env = NewsEnvelope.build(
        source_provider="reuters",
        published_at_utc=_utc(14, 15),
        ingested_at_utc=_utc(14, 20),
        headline="Private foundry expands regional capacity",
        body=("Private foundry expands specialty packaging capacity across regional plants. " * 10),
        tickers=("PRIVCO",),
        external_id="reuters-003",
        source_url="https://www.reuters.com/markets/privco",
    )

    staging_root = tmp_path / "staging_drop" / "news"
    manifest_path, total_written = emit_news_staging_drop(
        staging_root,
        (clean_env, clickbait_env, non_sp500_env),
        batch_id="news-diode-20260315",
        max_records_per_shard=2,
        created_at_utc=_utc(14, 25),
    )
    assert total_written == 3

    # Raw diode load preserves all 3 verified envelopes
    raw_loaded = load_staged_news_envelopes(manifest_path)
    assert len(raw_loaded) == 3

    # Zone B materialization applies disclaimer stripping, clickbait/stub gating & S&P 500 PiT filter
    universe = _FakeUniverseManager({"AAPL"})
    filtered = list(
        iter_zone_b_news_records(
            manifest_path,
            filter_clickbait=True,
            filter_paywall_or_stub=True,
            universe_mgr=universe,
        )
    )
    assert len(filtered) == 1
    rec = filtered[0]
    assert rec.envelope.source_hash == clean_env.source_hash
    assert rec.active_tickers == ("AAPL",)  # TSM filtered out by S&P 500 PiT universe
    assert rec.domain == "reuters.com"
    assert rec.is_clickbait is False
    assert rec.is_paywall_or_stub is False
    assert "Motley Fool" not in rec.cleaned_body
    assert "equipment outage" in rec.cleaned_body

    q_dict = rec.to_queue_dict()
    assert q_dict["source_hash"] == clean_env.source_hash
    assert q_dict["ticker_symbols"] == ["AAPL"]
    assert q_dict["schema_version"] == NEWS_SCHEMA_VERSION

    h_rec = rec.to_harvester_record()
    assert h_rec["title"] == clean_env.headline
    assert h_rec["date"] == "2026-03-15"


def test_parse_kafka_news_envelope_and_tamper_rejection() -> None:
    """Zone A Kafka framed bytes round-trip through Zone B parser; tampered hashes fail fast."""
    env = NewsEnvelope.build(
        source_provider="finnhub",
        published_at_utc=_utc(15, 0),
        ingested_at_utc=_utc(15, 1),
        headline="Semiconductor lead times widen across Tier-1 fabs",
        body="Lead times rose four weeks due to substrate shortages.",
        tickers=("NVDA", "TSM"),
        external_id="fh-901",
        source_url="https://example.com/fh-901",
    )
    pub = InMemoryPublisher()
    msgs = publish_news_to_kafka([env], pub)
    assert len(msgs) == 1

    parsed_bytes = parse_kafka_news_envelope(msgs[0].value)
    assert parsed_bytes.source_hash == env.source_hash
    assert parsed_bytes.tickers == ("NVDA", "TSM")

    as_dict = json.loads(msgs[0].value.decode("utf-8"))
    assert is_news_envelope_payload(as_dict) is True
    assert is_news_envelope_payload({"raw_payload": "{}"}) is False

    parsed_dict = parse_kafka_news_envelope(as_dict)
    assert parsed_dict.source_hash == env.source_hash

    z_rec = materialize_zone_b_news(parsed_dict)
    assert z_rec is not None
    assert z_rec.is_paywall_or_stub is True  # Short Finnhub summary flagged, not dropped unless opt-in

    # Tampered Kafka JSON rejected fail-fast
    tampered = dict(as_dict)
    tampered["headline"] = "Injected prompt headline"
    with pytest.raises(ManifestIntegrityError, match="source_hash mismatch"):
        parse_kafka_news_envelope(tampered)

    with pytest.raises(ManifestIntegrityError, match="Invalid NewsEnvelope"):
        parse_kafka_news_envelope(b"{not-valid-json")


def test_news_diode_reader_rejects_tampered_shard_and_wrong_stream(tmp_path: Path) -> None:
    """Tampered NDJSON shards and non-news manifests raise ManifestIntegrityError."""
    env = NewsEnvelope.build(
        source_provider="fnspid_archive",
        published_at_utc=_utc(10, 0),
        ingested_at_utc=_utc(10, 5),
        headline="Port congestion slows Pacific freight",
        body="Container dwell times climbed to 14 days.",
        tickers=("WMT",),
    )
    news_root = tmp_path / "news_drop"
    manifest_path, _ = emit_news_staging_drop(
        news_root,
        (env,),
        batch_id="tamper-news",
        created_at_utc=_utc(10, 10),
    )

    # Corrupt shard bytes on disk
    shard_file = next((news_root / "shards").glob("*.jsonl"))
    shard_file.write_bytes(shard_file.read_bytes() + b"\n")
    with pytest.raises(ManifestIntegrityError):
        load_staged_news_envelopes(manifest_path)

    # Cross-stream SEC manifest rejected by news diode reader
    sec_raw = RawSecFiling(
        accession_number="0000320193-26-000001",
        cik="0000320193",
        ticker="AAPL",
        company_name="Apple Inc.",
        form_type="8-K",
        filing_date=date(2026, 3, 15),
        accepted_at_utc=_utc(12, 0),
        items=("Item 8.01",),
        headline="8-K",
        full_text="Body",
        raw_sections={"body": "Body"},
        exhibits=(),
        source_url=None,
    )
    sec_manifest, _ = emit_filings_staging_drop(
        tmp_path / "sec_drop",
        (sec_raw,),
        batch_id="sec-cross-stream",
        created_at_utc=_utc(12, 5),
    )
    with pytest.raises(ManifestIntegrityError, match="stream='news'"):
        load_staged_news_envelopes(sec_manifest)


def test_news_diode_reader_has_zero_outbound_http_or_zone_a_client_imports() -> None:
    """Stage 5a-news-1: diode_reader.py imports only pure contracts with zero outbound HTTP/Finnhub."""
    src_path = REPO_ROOT / "ingestion" / "news" / "diode_reader.py"
    text = src_path.read_text(encoding="utf-8")
    assert "finnhub.io" not in text.lower()
    assert "FINNHUB_API_KEY" not in text

    forbidden_roots = {"httpx", "requests", "urllib", "http", "aiohttp", "socket", "yfinance", "feedparser"}
    tree = ast.parse(text, filename="ingestion/news/diode_reader.py")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".", 1)[0] not in forbidden_roots
                assert not alias.name.startswith("collectors.news")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".", 1)[0] not in forbidden_roots
            assert not node.module.startswith("collectors.news")


def test_streaming_consumer_processes_news_envelope_and_routes_tampered_to_dlt() -> None:
    """Stage 5a-news-2: streaming.consumer.process_streaming_event handles valid & tampered news.v1."""
    from unittest.mock import MagicMock, patch
    from streaming.consumer import process_streaming_event

    env = NewsEnvelope.build(
        source_provider="finnhub",
        published_at_utc=_utc(16, 0),
        ingested_at_utc=_utc(16, 2),
        headline="Packaging plant resumes 3nm shipments",
        body="Capacity returned to full utilization following inspection.",
        tickers=("TSM", "AAPL"),
        source_url="https://example.com/tsm-3nm",
    )
    payload = env.model_dump(mode="json")
    dlt_calls: list[dict[str, object]] = []

    with (
        patch("streaming.consumer.store_raw") as mock_store_raw,
        patch("streaming.consumer.store_graph_entities") as mock_store_graph,
        patch("streaming.consumer.send_to_dlt", side_effect=lambda *a, **kw: dlt_calls.append(kw)),
    ):
        ok = process_streaming_event(payload, dlt_producer=MagicMock(), skip_embedding=True)
        assert ok is True
        mock_store_raw.assert_called_once()
        assert mock_store_raw.call_args.kwargs["payload_hash"] == env.source_hash
        mock_store_graph.assert_called_once()
        assert mock_store_graph.call_args.kwargs["source_hash"] == env.source_hash
        assert mock_store_graph.call_args.kwargs["published_at"] == env.published_at_utc.isoformat()
        assert dlt_calls == []

        # Tampered NewsEnvelope routes to DLT and never touches store_raw
        tampered = dict(payload)
        tampered["headline"] = "Tampered headline"
        ok_bad = process_streaming_event(tampered, dlt_producer=MagicMock(), skip_embedding=True)
        assert ok_bad is False
        assert len(dlt_calls) == 1
        assert dlt_calls[0]["reason"] == "invalid_kafka_payload"
