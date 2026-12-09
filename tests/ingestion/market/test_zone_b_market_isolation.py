"""Zone B market air-gap isolation invariants & staged diode E2E tests (ADR-00053 Stage 5a-market-4)."""

from __future__ import annotations

import ast
from datetime import date, datetime, timezone
import gzip
from pathlib import Path
import re
import struct
import subprocess
import sys

import pyarrow.parquet as pq
import pytest

from collectors.market import (
    IEX_PRICE_SCALE,
    IEX_TOPS_MSG_QUOTE_UPDATE,
    IEX_TOPS_MSG_TRADE_REPORT,
    IEX_TOPS_MSG_TRADING_STATUS,
    RawDailyOhlcvRow,
    ingest_iex_pcap,
    stage_yfinance_reference,
)
from ingestion.market import (
    MarketContextIntegrator,
    load_staged_market_bars,
)


REPO_ROOT = Path(__file__).resolve().parents[3]
MARKET_PKG_DIR = REPO_ROOT / "ingestion" / "market"

FORBIDDEN_ROOT_IMPORTS = frozenset(
    {
        "aiohttp",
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
    "collectors.market",
)
FORBIDDEN_TEXT_PATTERNS = (
    re.compile(r"iextrading\.com", re.IGNORECASE),
    re.compile(r"finance\.yahoo\.com", re.IGNORECASE),
    re.compile(r"\byf\.download\b"),
)


def _iter_market_python_files() -> list[Path]:
    files = sorted(MARKET_PKG_DIR.rglob("*.py"))
    assert files, "Expected Python modules under ingestion/market/"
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


def _build_synthetic_iex_pcap_gz(dest: Path) -> Path:
    dt = datetime(2026, 1, 15, 14, 30, 5, tzinfo=timezone.utc)
    t0 = int(dt.timestamp() * 1_000_000_000)
    msgs = [
        struct.pack(
            "<BBq8sIqqI",
            IEX_TOPS_MSG_QUOTE_UPDATE,
            0,
            t0,
            b"AAPL    ",
            100,
            int(185.00 * IEX_PRICE_SCALE),
            int(185.10 * IEX_PRICE_SCALE),
            100,
        ),
        struct.pack(
            "<BBq8sIqq",
            IEX_TOPS_MSG_TRADE_REPORT,
            0,
            t0 + 1_000_000_000,
            b"AAPL    ",
            250,
            int(185.05 * IEX_PRICE_SCALE),
            101,
        ),
        struct.pack(
            "<BBq8s4s",
            IEX_TOPS_MSG_TRADING_STATUS,
            ord("H"),
            t0 + 2_000_000_000,
            b"AAPL    ",
            b"LULD",
        ),
    ]
    payload = b"".join(struct.pack("<H", len(m)) + m for m in msgs)
    iextp = struct.pack("<BBHIIHHqqq", 1, 0, 0x8003, 1, 1, len(payload), len(msgs), 0, 1, t0)
    udp_payload = iextp + payload
    udp_hdr = struct.pack("!HHHH", 10377, 10378, 8 + len(udp_payload), 0)
    ip_hdr = struct.pack(
        "!BBHHHBBH4s4s",
        0x45,
        0,
        20 + len(udp_hdr) + len(udp_payload),
        1,
        0,
        64,
        17,
        0,
        b"\x7f\x00\x00\x01",
        b"\xe9\xd7\x15\x01",
    )
    eth_hdr = struct.pack("!6s6sH", b"\x01" * 6, b"\x02" * 6, 0x0800)
    pkt = eth_hdr + ip_hdr + udp_hdr + udp_payload
    raw_pcap = (
        struct.pack("<IHHIIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1)
        + struct.pack("<IIII", 1_700_000_000, 0, len(pkt), len(pkt))
        + pkt
    )
    dest.write_bytes(gzip.compress(raw_pcap))
    return dest


def test_ingestion_market_zero_outbound_http_yfinance_or_zone_a_imports() -> None:
    """ADR-00053 Stage 5a-market-4: Zero outbound HTTP, yfinance, or Zone A collectors.market imports."""
    assert not (MARKET_PKG_DIR / "client.py").exists(), (
        "Legacy Zone A fetcher ingestion/market/client.py must remain deleted"
    )

    for path in _iter_market_python_files():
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


def test_ingestion_market_zero_iex_or_yahoo_urls() -> None:
    """ADR-00053 Stage 5a-market-4: Zero IEX HIST or Yahoo Finance URLs/calls in ingestion/market/."""
    for path in _iter_market_python_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        content = path.read_text(encoding="utf-8")
        for pat in FORBIDDEN_TEXT_PATTERNS:
            match = pat.search(content)
            assert match is None, f"Forbidden Zone A token '{match.group(0)}' found in {rel}"


def test_zone_b_manifests_exclude_yfinance_and_declare_collectors() -> None:
    """Zone B packaging excludes yfinance and declares standalone collectors."""
    pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    requirements_text = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "yfinance" not in pyproject_text.lower()
    assert "yfinance" not in requirements_text.lower()
    assert "collectors @" in pyproject_text


def test_importing_ingestion_market_never_loads_zone_a_or_yfinance() -> None:
    """Clean import of `ingestion.market` must never load yfinance, httpx, requests, or collectors.market."""
    probe = (
        "import sys, ingestion.market; "
        "forbidden = ('yfinance', 'httpx', 'requests', 'collectors.market', "
        "'collectors.market.iex_tops', 'collectors.market.yfinance_ref'); "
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
    assert proc.returncode == 0, f"Subprocess market isolation check failed: {proc.stderr}"


def test_zone_b_market_integrator_forbids_unconfigured_outbound_fetch(tmp_path: Path) -> None:
    """Zone B MarketContextIntegrator rejects unconfigured OHLCV fetches fail-fast."""
    integrator = MarketContextIntegrator(output_dir=tmp_path / "market_out")
    with pytest.raises(RuntimeError, match="Zone B"):
        integrator.fetch_historical_ohlcv("AAPL", "2026-01-01", "2026-01-31")
    with pytest.raises(RuntimeError, match="Zone B"):
        integrator.fetch_benchmark_ohlcv("2026-01-01", "2026-01-31")


def test_end_to_end_zone_a_iex_pcap_and_yfinance_drop_to_zone_b_car_parity(
    tmp_path: Path,
) -> None:
    """End-to-end Zone A (`collectors.market`) -> Zstd Parquet diode -> Zone B MarketContextIntegrator."""
    # 1. Zone A IEX TOPS 1.6 PCAP ingest -> verify raw cleanup -> Zone B diode read preserves halts
    pcap_gz = _build_synthetic_iex_pcap_gz(tmp_path / "iex_20260115.pcap.gz")
    iex_staging = tmp_path / "staging_iex"
    iex_res = ingest_iex_pcap(
        pcap_gz,
        iex_staging,
        batch_id="e2e-iex-20260115",
        trading_date=date(2026, 1, 15),
        bar_intervals=("1m", "1d"),
        symbols=("AAPL",),
        delete_raw_after_verify=True,
        created_at_utc=datetime(2026, 1, 15, 22, 5, tzinfo=timezone.utc),
    )
    assert iex_res.manifest_path is not None
    assert iex_res.raw_deleted is True
    assert not pcap_gz.exists()

    iex_bars = load_staged_market_bars(iex_res.manifest_path, symbols=("AAPL",))
    assert {(b.bar_interval, b.halt_count) for b in iex_bars} == {("1m", 1), ("1d", 1)}

    # 2. Zone A daily reference drop -> Zone B MarketContextIntegrator CAR + Snappy Parquet export
    ref_staging = tmp_path / "staging_ref"
    ref_rows = [
        RawDailyOhlcvRow("AAPL", date(2026, 1, 12), 100.0, 101.0, 99.0, 100.0, 10_000_000),
        RawDailyOhlcvRow("AAPL", date(2026, 1, 13), 100.0, 103.0, 99.5, 102.0, 12_000_000),
        RawDailyOhlcvRow("AAPL", date(2026, 1, 14), 102.0, 111.0, 101.5, 110.0, 28_000_000),
        RawDailyOhlcvRow("AAPL", date(2026, 1, 15), 110.0, 113.0, 109.0, 112.0, 20_000_000),
        RawDailyOhlcvRow("AAPL", date(2026, 1, 16), 112.0, 115.0, 111.0, 114.0, 18_000_000),
        RawDailyOhlcvRow("SPY", date(2026, 1, 12), 500.0, 501.0, 499.0, 500.0, 40_000_000),
        RawDailyOhlcvRow("SPY", date(2026, 1, 13), 500.0, 502.0, 499.5, 501.0, 41_000_000),
        RawDailyOhlcvRow("SPY", date(2026, 1, 14), 501.0, 503.0, 500.0, 502.0, 42_000_000),
        RawDailyOhlcvRow("SPY", date(2026, 1, 15), 502.0, 504.0, 501.0, 503.0, 43_000_000),
        RawDailyOhlcvRow("SPY", date(2026, 1, 16), 503.0, 505.0, 502.0, 504.0, 44_000_000),
    ]
    ref_res = stage_yfinance_reference(
        ref_staging,
        symbols=("AAPL", "SPY"),
        start_date=date(2026, 1, 12),
        end_date=date(2026, 1, 16),
        batch_id="e2e-ref-20260116",
        fetcher=lambda syms, s, e, adj: ref_rows,
        created_at_utc=datetime(2026, 1, 17, 1, 0, tzinfo=timezone.utc),
    )

    zone_b_out = tmp_path / "zone_b_context"
    integrator = MarketContextIntegrator(
        output_dir=zone_b_out,
        market_manifest_path=ref_res.manifest_path,
    )
    aapl_prices = integrator.fetch_historical_ohlcv("AAPL", "2026-01-12", "2026-01-16")
    spy_prices = integrator.fetch_benchmark_ohlcv("2026-01-12", "2026-01-16")
    metrics = integrator.compute_event_window_metrics(
        ticker="AAPL",
        event_date_str="2026-01-14",
        price_history=aapl_prices,
        benchmark_history=spy_prices,
        window_days=2,
    )
    assert metrics["ticker"] == "AAPL"
    assert metrics["car_abnormal_return_pct"] > 5.0
    assert metrics["volatility_zscore"] >= 2.0
    assert metrics["polarity_sentiment"] == "EXPANDING_BULLISH"

    out_parquet = integrator.stage_market_context_to_parquet([metrics])
    table = pq.read_table(out_parquet)
    assert table.num_rows == 1
    assert table.column("polarity_sentiment").to_pylist() == ["EXPANDING_BULLISH"]
