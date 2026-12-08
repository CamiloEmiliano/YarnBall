"""Zone B financial news air-gap isolation invariants & staged diode E2E tests (ADR-00053 Stage 5a-news-4)."""

from __future__ import annotations

import ast
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Mapping
from unittest.mock import MagicMock, patch

import pytest

from collectors.contracts.kafka import InMemoryPublisher
from collectors.news import (
    FinnhubNewsClient,
    poll_finnhub_once,
    stage_news_archive,
)
from ingestion.news import (
    HistoricalNewsIngestor,
    MultiSourceNewsHarvester,
    fetch_and_extract,
    parse_kafka_news_envelope,
    process_scraping_message,
)
from streaming.consumer import process_streaming_event

REPO_ROOT = Path(__file__).resolve().parents[3]
NEWS_PKG_DIR = REPO_ROOT / "ingestion" / "news"

FORBIDDEN_ROOT_IMPORTS = frozenset(
    {
        "aiohttp",
        "feedparser",
        "http",
        "httpx",
        "requests",
        "socket",
        "yfinance",
    }
)
FORBIDDEN_PREFIX_IMPORTS = (
    "urllib.request",
    "urllib.error",
    "collectors.news",
)
FORBIDDEN_TEXT_PATTERNS = (
    re.compile(r"finnhub\.io", re.IGNORECASE),
    re.compile(r"\bFINNHUB_API_KEY\b"),
    re.compile(r"\bFINNHUB_TICKERS\b"),
    re.compile(r"sec\.gov", re.IGNORECASE),
)


def _iter_news_python_files() -> list[Path]:
    files = sorted(NEWS_PKG_DIR.rglob("*.py"))
    assert files, "Expected Python modules under ingestion/news/"
    return files


def _matches_forbidden_import(module_name: str) -> bool:
    root = module_name.split(".", 1)[0]
    if root in FORBIDDEN_ROOT_IMPORTS:
        return True
    if module_name == "urllib":
        return True
    return any(
        module_name == prefix or module_name.startswith(f"{prefix}.")
        for prefix in FORBIDDEN_PREFIX_IMPORTS
    )


def test_ingestion_news_zero_outbound_http_finnhub_or_yfinance_imports() -> None:
    """ADR-00053 Stage 5a-news-4: Zero outbound HTTP, Finnhub, yfinance, or Zone A news client imports."""
    assert not (NEWS_PKG_DIR / "client.py").exists(), (
        "Legacy Zone A fetcher ingestion/news/client.py must remain deleted"
    )

    for path in _iter_news_python_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not _matches_forbidden_import(alias.name), (
                        f"Forbidden outbound import '{alias.name}' in {rel}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not _matches_forbidden_import(node.module), (
                    f"Forbidden outbound import 'from {node.module}' in {rel}"
                )
            elif isinstance(node, ast.Attribute) and node.attr == "fetch_url":
                raise AssertionError(f"Forbidden live scraper call '.fetch_url' found in {rel}")


def test_ingestion_news_zero_finnhub_urls_or_zone_a_env_keys() -> None:
    """ADR-00053 Stage 5a-news-4: Zero finnhub.io URLs, FINNHUB_* env keys, or sec.gov URLs in ingestion/news/."""
    for path in _iter_news_python_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        content = path.read_text(encoding="utf-8")
        for pat in FORBIDDEN_TEXT_PATTERNS:
            match = pat.search(content)
            assert match is None, (
                f"Forbidden Zone A token '{match.group(0)}' found in {rel}"
            )


def test_zone_b_manifests_exclude_feedparser_and_declare_collectors() -> None:
    """Zone B packaging excludes feedparser and declares standalone collectors."""
    pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    requirements_text = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "feedparser" not in pyproject_text.lower()
    assert "feedparser" not in requirements_text.lower()
    assert "collectors @" in pyproject_text


def test_importing_ingestion_news_never_loads_zone_a_clients_or_yfinance() -> None:
    """Clean import of `ingestion.news` must never load httpx, yfinance, feedparser, or collectors.news."""
    probe = (
        "import sys, ingestion.news; "
        "forbidden = ('httpx', 'yfinance', 'feedparser', 'collectors.news', 'collectors.news.finnhub'); "
        "loaded = [m for m in forbidden if m in sys.modules]; "
        "assert not loaded, f'Unexpected Zone A / network modules loaded: {loaded}'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Subprocess news isolation check failed: {proc.stderr}"


def test_zone_b_harvester_and_extractor_forbid_outbound_scraping() -> None:
    """Zone B harvester rejects yfinance.Ticker.news and missing manifests; fetch_and_extract stays offline."""
    harvester = MultiSourceNewsHarvester(universe_mgr=MagicMock())
    with pytest.raises(RuntimeError, match="Zone B"):
        harvester.harvest_yfinance_news("AAPL")
    with pytest.raises(RuntimeError, match="Zone B"):
        harvester.harvest_ticker_events("AAPL")

    text, meta = fetch_and_extract("https://example.com/blocked-in-zone-b")
    assert text is None
    assert meta == {}


def test_end_to_end_zone_a_news_archives_and_finnhub_to_zone_b_diode_parity(tmp_path: Path) -> None:
    """End-to-end Zone A (`collectors.news`) -> diode -> Zone B harvester, scraper & streaming consumer."""
    # 1. Historical FNSPID JSONL archive path: Zone A stages -> Zone B verifies & applies PiT/clickbait filters
    raw_fnspid = tmp_path / "fnspid_raw.jsonl"
    raw_fnspid.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "Date": "2024-04-04 13:00:00 UTC",
                        "Article_title": "Semiconductor wafer fabs resume full output after earthquake",
                        "Article": (
                            "Leading semiconductor foundries in Taiwan reported that advanced wafer fabrication "
                            "lines resumed full production following safety inspections after the Hualien earthquake. "
                            "Major U.S. technology customers confirmed that quarterly shipments remain on schedule "
                            "with minimal supply chain disruption across global assembly facilities.\n\n"
                            "Disclaimer: past performance is no guarantee of future results."
                        ),
                        "Stock_symbol": "NVDA, TSM",
                        "Publisher": "Reuters",
                        "Url": "https://reuters.com/tech/wafer-fabs-resume",
                    }
                ),
                json.dumps(
                    {
                        "Date": "2024-04-04 13:30:00 UTC",
                        "Article_title": "3 AI Stocks to Buy Hand Over Fist",
                        "Article": "Subscribe to continue reading this exclusive Motley Fool alert.",
                        "Stock_symbol": "NVDA",
                        "Publisher": "The Motley Fool",
                    }
                ),
                json.dumps(
                    {
                        "Date": "2024-04-04 14:00:00 UTC",
                        "Article_title": "Regional non-index fabricator updates tooling",
                        "Article": "Regional non-index fabricator completed annual equipment upgrades across plants. " * 8,
                        "Stock_symbol": "NONSP",
                        "Publisher": "Reuters",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    staging_root = tmp_path / "staging_drop" / "news"
    manifest_path, staged_total = stage_news_archive(
        raw_fnspid,
        staging_root,
        batch_id="zone-b-news-e2e",
        max_records_per_shard=2,
        created_at_utc=datetime(2026, 3, 15, 15, 0, 0, tzinfo=timezone.utc),
    )
    assert staged_total == 3  # Zone A stays lossless (zero editorial or S&P 500 filtering)

    universe_mgr = MagicMock()
    universe_mgr.is_constituent.side_effect = lambda t, target_date=None: t == "NVDA"

    ingestor = HistoricalNewsIngestor(output_dir=tmp_path / "out", universe_mgr=universe_mgr)
    hist_records = ingestor.ingest_staged_manifest(manifest_path)
    assert len(hist_records) == 1
    assert hist_records[0]["ticker_symbols"] == ["NVDA"]
    assert "past performance is no guarantee" not in hist_records[0]["raw_text"]

    harvester = MultiSourceNewsHarvester(universe_mgr=universe_mgr, staging_root=staging_root)
    nvda_items = harvester.harvest_ticker_events("NVDA")
    assert len(nvda_items) == 1
    assert nvda_items[0]["source_hash"] == hist_records[0]["source_hash"]

    # 2. Live Finnhub Kafka diode path: Zone A poll_finnhub_once -> Zone B consumer & offline message worker
    def _fake_finnhub(_url: str, _params: Mapping[str, str], _timeout: float) -> Any:
        return [
            {
                "id": 8801,
                "headline": "Container port congestion delays component deliveries",
                "summary": "West coast port throughput slowed 18% during terminal maintenance.",
                "url": "https://reuters.com/logistics/port-congestion",
                "datetime": 1773151200,
                "related": "AAPL,WMT",
            }
        ]

    client = FinnhubNewsClient(api_key="zone-a-key", http_get=_fake_finnhub)
    pub = InMemoryPublisher()
    stats = poll_finnhub_once(
        client,
        pub,
        ["AAPL"],
        as_of_utc=datetime(2026, 3, 10, 15, 0, 0, tzinfo=timezone.utc),
    )
    assert stats.published_count == 1
    assert len(pub.messages) == 1
    assert pub.messages[0].topic == "financial_news_raw"

    verified_env = parse_kafka_news_envelope(pub.messages[0].value)
    assert verified_env.tickers == ("AAPL", "WMT")

    kafka_dict = json.loads(pub.messages[0].value.decode("utf-8"))
    with (
        patch("streaming.consumer.store_raw") as mock_store_raw,
        patch("streaming.consumer.store_graph_entities") as mock_store_graph,
    ):
        assert process_streaming_event(kafka_dict, dlt_producer=MagicMock(), skip_embedding=True) is True
        assert mock_store_raw.call_args.kwargs["payload_hash"] == verified_env.source_hash
        assert mock_store_graph.call_args.kwargs["source_hash"] == verified_env.source_hash

    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur
    mock_cur.fetchone.return_value = None
    assert process_scraping_message(kafka_dict, conn=mock_conn) is True
