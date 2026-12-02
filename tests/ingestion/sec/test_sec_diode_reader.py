"""Cross-repo Zone A -> Zone B SEC diode reader & offline loader tests (ADR-00053 Stage 5a-sec-2)."""

from __future__ import annotations

import ast
from datetime import date, datetime, timezone
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from collectors.sec import (
    INLINE_EXHIBIT_MAX_BYTES,
    RawSecExhibit,
    RawSecFiling,
    emit_company_tickers_drop,
    emit_companyfacts_drop,
    emit_filings_staging_drop,
)
from ingestion.sec.diode_reader import (
    ManifestIntegrityError,
    apply_zone_b_window,
    load_staged_sec_filings,
    materialize_zone_b_filing,
)
from ingestion.sec.disruption_gating import DEFAULT_MAX_FILING_CHARS
from ingestion.sec.parser import sync_sec_companies_from_sec
from ingestion.sec.xbrl import fetch_companyfacts_json


REPO_ROOT = Path(__file__).resolve().parents[3]


def _utc(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 1, 15, hour, minute, 0, tzinfo=timezone.utc)


def test_zone_a_lossless_to_zone_b_50k_window_roundtrip(tmp_path: Path) -> None:
    """collectors emits untruncated >120k sections & >150 KiB sidecars; YarnBall windows to 50k in Zone B."""
    long_section = "Supply chain manufacturing capacity and wafer procurement details. " * 2_000  # ~134k chars
    small_exhibit = "Compact Form 8-K press release under 100 KiB."
    large_exhibit = "Unabridged long-term supply agreement clause text. " * 3_200  # ~163 KiB

    assert len(long_section) > 120_000
    assert len(large_exhibit.encode("utf-8")) > INLINE_EXHIBIT_MAX_BYTES

    raw = RawSecFiling(
        accession_number="0000320193-26-000099",
        cik="0000320193",
        ticker="AAPL",
        company_name="Apple Inc.",
        form_type="10-K",
        filing_date=date(2026, 1, 15),
        accepted_at_utc=_utc(21, 5),
        items=(),
        headline=None,
        full_text=long_section,
        raw_sections={"Item 1 - Business": long_section, "Item 1C - Cybersecurity": "Short cyber note."},
        exhibits=(
            RawSecExhibit("EX-99.1", "Press Release", "ex99_1.htm", small_exhibit),
            RawSecExhibit("EX-10.1", "Wafer Supply Contract", "ex10_1.htm", large_exhibit),
        ),
        source_url="https://www.sec.gov/Archives/edgar/data/320193/000032019326000099/index.htm",
    )

    staging_root = tmp_path / "staging_drop" / "sec"
    manifest_path, emitted = emit_filings_staging_drop(
        staging_root,
        (raw,),
        batch_id="sec-diode-20260115",
        created_at_utc=_utc(21, 10),
    )

    # Confirm Zone A emitted lossless full data on disk
    assert len(emitted[0].raw_sections["Item 1 - Business"]) == len(long_section)
    sidecar_rel = emitted[0].exhibits[1].artifact_relative_path
    assert sidecar_rel is not None
    assert len((staging_root / sidecar_rel).read_text(encoding="utf-8")) == len(large_exhibit)

    # Read across read-only diode inside Zone B (applying YarnBall's 50k window)
    loaded = load_staged_sec_filings(manifest_path)
    assert len(loaded) == 1
    z_filing = loaded[0]

    assert len(z_filing.sections["Item 1 - Business"]) == DEFAULT_MAX_FILING_CHARS
    assert z_filing.sections["Item 1C - Cybersecurity"] == "Short cyber note."
    assert z_filing.truncated_sections == ("Item 1 - Business",)

    assert len(z_filing.exhibits) == 2
    ex_inline, ex_sidecar = z_filing.exhibits
    assert ex_inline.source_mode == "inline"
    assert ex_inline.was_truncated is False
    assert ex_inline.text == small_exhibit

    assert ex_sidecar.source_mode == "sidecar"
    assert ex_sidecar.was_truncated is True
    assert ex_sidecar.original_char_count == len(large_exhibit)
    assert len(ex_sidecar.text) == DEFAULT_MAX_FILING_CHARS


def test_diode_reader_rejects_tampered_sidecar_and_tampered_envelope(tmp_path: Path) -> None:
    large_exhibit = "Contract text " * 10_000  # >100 KiB
    raw = RawSecFiling(
        accession_number="0000320193-26-000100",
        cik="0000320193",
        ticker="AAPL",
        company_name="Apple Inc.",
        form_type="8-K",
        filing_date=date(2026, 1, 15),
        accepted_at_utc=_utc(21, 5),
        items=("Item 1.01",),
        headline="Contract signed",
        full_text="Signed",
        raw_sections={"body": "Signed"},
        exhibits=(RawSecExhibit("EX-10.1", "Supply", "ex10.txt", large_exhibit),),
        source_url=None,
    )
    staging_root = tmp_path / "drop"
    manifest_path, emitted = emit_filings_staging_drop(
        staging_root,
        (raw,),
        batch_id="tamper-test",
        created_at_utc=_utc(21, 10),
    )

    # Tamper envelope payload_sha256 in memory
    tampered_env = emitted[0].model_copy(update={"headline": "Injected headline"})
    with pytest.raises(ManifestIntegrityError, match="payload_sha256 mismatch"):
        materialize_zone_b_filing(tampered_env, staging_root=staging_root)

    # Tamper sidecar file on disk
    sidecar_rel = emitted[0].exhibits[0].artifact_relative_path
    assert sidecar_rel is not None
    sidecar_file = staging_root / sidecar_rel
    raw_bytes = bytearray(sidecar_file.read_bytes())
    raw_bytes[0] = ord("Z") if raw_bytes[0] != ord("Z") else ord("A")
    sidecar_file.write_bytes(bytes(raw_bytes))

    with pytest.raises(ManifestIntegrityError, match="SHA-256 mismatch"):
        load_staged_sec_filings(manifest_path)


def test_offline_companyfacts_and_company_tickers_staged_loaders(tmp_path: Path) -> None:
    facts_root = tmp_path / "facts_drop"
    facts_payload = json.dumps({"cik": 320193, "entityName": "Apple Inc.", "facts": {}}).encode("utf-8")
    facts_manifest = emit_companyfacts_drop(
        facts_root,
        "320193",
        facts_payload,
        batch_id="facts-20260115",
        created_at_utc=_utc(22, 0),
    )

    loaded_via_manifest = fetch_companyfacts_json("320193", manifest_path=facts_manifest)
    assert loaded_via_manifest is not None and loaded_via_manifest["cik"] == 320193

    loaded_via_root = fetch_companyfacts_json("320193", staging_root=facts_root)
    assert loaded_via_root is not None and loaded_via_root["cik"] == 320193

    # Company tickers staged sync into Postgres (mock connection, zero HTTP)
    tickers_root = tmp_path / "tickers_drop"
    tickers_payload = json.dumps(
        {
            "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
            "1": {"cik_str": 789019, "ticker": "MSFT", "title": "Microsoft Corporation"},
        }
    ).encode("utf-8")
    tickers_manifest = emit_company_tickers_drop(
        tickers_root,
        tickers_payload,
        batch_id="tickers-20260115",
        created_at_utc=_utc(22, 5),
    )

    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_conn.cursor.return_value = mock_cur

    synced = sync_sec_companies_from_sec(
        mock_conn,
        sp500_tickers=["AAPL"],
        manifest_path=tickers_manifest,
    )
    assert synced == 2
    mock_cur.executemany.assert_called_once()
    mock_conn.commit.assert_called_once()
    inserted_rows = mock_cur.executemany.call_args[0][1]
    assert inserted_rows[0][0] == "0000320193"
    assert inserted_rows[0][4] is True
    assert inserted_rows[1][0] == "0000789019"
    assert inserted_rows[1][4] is False

    # Fail-fast when no staged path or SEC_STAGING_DIR is provided
    with pytest.raises(RuntimeError, match="Offline SEC company registry sync"):
        sync_sec_companies_from_sec(mock_conn)


def test_parser_and_xbrl_have_zero_outbound_http_or_sec_gov_urls() -> None:
    """ADR-00053 Stage 5a-sec-2: Neither parser.py nor xbrl.py may import httpx or call sec.gov."""
    for rel_path in ("ingestion/sec/parser.py", "ingestion/sec/xbrl.py", "ingestion/sec/diode_reader.py"):
        src_path = REPO_ROOT / rel_path
        text = src_path.read_text(encoding="utf-8")
        assert "sec.gov" not in text.lower(), f"Forbidden sec.gov URL found in {rel_path}"
        tree = ast.parse(text, filename=rel_path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".", 1)[0] not in {"httpx", "requests", "urllib", "edgar"}, (
                        f"Forbidden outbound HTTP/EDGAR import '{alias.name}' in {rel_path}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".", 1)[0] not in {"httpx", "requests", "urllib", "edgar"}, (
                    f"Forbidden outbound HTTP/EDGAR import '{node.module}' in {rel_path}"
                )


def test_apply_zone_b_window_validation() -> None:
    assert apply_zone_b_window("hello", max_chars=10) == ("hello", False)
    assert apply_zone_b_window("abcdef", max_chars=4) == ("abcd", True)
    with pytest.raises(ValueError, match="max_chars"):
        apply_zone_b_window("abc", max_chars=0)
