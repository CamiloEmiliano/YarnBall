"""Zone B SEC air-gap isolation invariants & staged diode E2E tests (ADR-00053 Stage 5a-sec-4)."""

from __future__ import annotations

import ast
from datetime import date, datetime, timezone
from pathlib import Path
import re
import subprocess
import sys
from unittest.mock import MagicMock

import pytest

from collectors.sec import (
    INLINE_EXHIBIT_MAX_BYTES,
    RawSecExhibit,
    RawSecFiling,
    emit_filings_staging_drop,
)
from ingestion.sec.disruption_gating import (
    DEFAULT_MAX_FILING_CHARS,
    assess_sec_8k_disruption,
)
from ingestion.sec.exhibit_filters import StagedSecDiodeClient
from ingestion.sec.harvester import EdgarWorker, HistoricalSECHarvester
from retrieval.reporting import OperationalDisruptionCategory

REPO_ROOT = Path(__file__).resolve().parents[3]
SEC_PKG_DIR = REPO_ROOT / "ingestion" / "sec"

FORBIDDEN_ROOT_IMPORTS = frozenset(
    {
        "aiohttp",
        "edgar",
        "edgartools",
        "http",
        "httpx",
        "requests",
        "socket",
        "urllib",
    }
)
FORBIDDEN_FULL_IMPORTS = frozenset(
    {
        "collectors.sec.client",
    }
)
FORBIDDEN_TEXT_PATTERNS = (
    re.compile(r"sec\.gov", re.IGNORECASE),
    re.compile(r"\bedgartools\b", re.IGNORECASE),
    re.compile(r"\bSEC_EDGAR_USER_AGENT\b"),
)


def _iter_sec_python_files() -> list[Path]:
    files = sorted(SEC_PKG_DIR.rglob("*.py"))
    assert files, "Expected Python modules under ingestion/sec/"
    return files


def test_ingestion_sec_zero_outbound_edgar_or_http_imports() -> None:
    """ADR-00053 Stage 5a-sec-4: Zero edgar/edgartools, HTTP, or Zone A client imports in ingestion/sec/."""
    assert not (SEC_PKG_DIR / "client.py").exists(), (
        "Legacy Zone A fetcher ingestion/sec/client.py must remain deleted"
    )

    for path in _iter_sec_python_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", 1)[0]
                    assert root not in FORBIDDEN_ROOT_IMPORTS, (
                        f"Forbidden outbound import '{alias.name}' in {rel}"
                    )
                    assert alias.name not in FORBIDDEN_FULL_IMPORTS, (
                        f"Forbidden Zone A client import '{alias.name}' in {rel}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                root = node.module.split(".", 1)[0]
                assert root not in FORBIDDEN_ROOT_IMPORTS, (
                    f"Forbidden outbound import 'from {node.module}' in {rel}"
                )
                assert node.module not in FORBIDDEN_FULL_IMPORTS, (
                    f"Forbidden Zone A client import 'from {node.module}' in {rel}"
                )


def test_ingestion_sec_zero_sec_gov_urls_or_edgartools_references() -> None:
    """ADR-00053 Stage 5a-sec-4: No sec.gov URLs, edgartools references, or SEC_EDGAR_USER_AGENT reads."""
    for path in _iter_sec_python_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        content = path.read_text(encoding="utf-8")
        for pat in FORBIDDEN_TEXT_PATTERNS:
            match = pat.search(content)
            assert match is None, (
                f"Forbidden Zone A token '{match.group(0)}' found in {rel}"
            )


def test_zone_b_manifests_exclude_edgartools_and_declare_collectors() -> None:
    """Zone B packaging excludes edgartools and declares standalone collectors."""
    pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    requirements_text = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "edgartools" not in pyproject_text.lower()
    assert "edgartools" not in requirements_text.lower()
    assert "collectors @" in pyproject_text


def test_importing_ingestion_sec_never_loads_edgar_module() -> None:
    """Clean import of `ingestion.sec` must never transitively load `edgar` into sys.modules."""
    probe = (
        "import sys, ingestion.sec; "
        "assert 'edgar' not in sys.modules, 'edgar unexpectedly loaded'; "
        "assert 'edgartools' not in sys.modules, 'edgartools unexpectedly loaded'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Subprocess isolation check failed: {proc.stderr}"


def test_staged_diode_client_and_default_workers_forbid_all_outbound_fetches() -> None:
    """Default Harvester and Worker clients must reject every outbound EDGAR fetch method."""
    clients = [
        StagedSecDiodeClient(),
        HistoricalSECHarvester(rate_limit_delay_sec=0.0).client,
        EdgarWorker(pg_conn=None, memgraph_driver=MagicMock()).client,
    ]
    outbound_methods = (
        "get_company",
        "fetch_10k_filings",
        "fetch_latest_10k",
        "fetch_10q_filings",
        "fetch_recent_8k",
        "fetch_20f_filings",
        "fetch_40f_filings",
        "fetch_recent_6k",
        "fetch_corporate_action_filings",
        "fetch_governance_distress_filings",
        "fetch_form4_transactions",
    )
    for client in clients:
        assert isinstance(client, StagedSecDiodeClient)
        for method_name in outbound_methods:
            with pytest.raises(RuntimeError, match="Zone B"):
                getattr(client, method_name)("AAPL")


def test_end_to_end_zone_a_diode_drop_to_zone_b_harvester_and_extractor(tmp_path: Path) -> None:
    """End-to-end Zone A `collectors.sec` drop -> SHA-256 diode -> Zone B harvester, extractor & 8-K gate."""
    large_wafer_contract = (
        "WAFER SUPPLY AGREEMENT\n\n"
        "This Wafer Supply Agreement is entered into between Taiwan Semiconductor Manufacturing "
        "Company Limited and NVIDIA Corporation effective January 1, 2026.\n\n"
        "SECTION 2. EXCLUSIVE SUPPLY AND SAFETY STOCK.\n"
        "Supplier serves as sole-source supplier of 2nm wafers with 35 days of safety stock buffer.\n\n"
        + ("SECTION 9. CAPACITY RESERVATION. Minimum wafer supply commitment and lead time buffer. " * 1_400)
    )
    assert len(large_wafer_contract.encode("utf-8")) > INLINE_EXHIBIT_MAX_BYTES

    raw_10k = RawSecFiling(
        accession_number="0001045810-26-000011",
        cik="0001045810",
        ticker="NVDA",
        company_name="NVIDIA Corporation",
        form_type="10-K",
        filing_date=date(2026, 2, 20),
        accepted_at_utc=datetime(2026, 2, 20, 21, 30, 0, tzinfo=timezone.utc),
        items=(),
        headline=None,
        full_text="Annual Report on Form 10-K",
        raw_sections={
            "Item 1 - Business": "NVIDIA designs accelerated computing GPUs fabricated at TSMC.",
            "Item 1A - Risk Factors": "Single-source wafer concentration in Taiwan poses disruption risk.",
            "Item 1C - Cybersecurity": "CISO reports quarterly to the Audit Committee.",
            "Item 2 - Properties": "Headquartered in Santa Clara, California.",
            "Item 3 - Legal Proceedings": "No material antitrust injunctions pending.",
            "Item 7 - Management Discussion and Analysis": "Data center demand grew 85% YoY.",
        },
        exhibits=(
            RawSecExhibit(
                "EX-21.1",
                "Subsidiaries of the Registrant",
                "ex21.htm",
                "NVIDIA International Inc.\tDelaware\nMellanox Technologies Ltd.\tIsrael\n",
            ),
            RawSecExhibit(
                "EX-10.1",
                "Executive Employment and Severance Agreement",
                "ex10_comp.htm",
                "Executive base salary and RSU vesting schedule.",
            ),
            RawSecExhibit(
                "EX-10.2",
                "Master Wafer Supply and Foundry Capacity Agreement",
                "ex10_supply.htm",
                large_wafer_contract,
            ),
        ),
        source_url="https://www.sec.gov/Archives/edgar/data/1045810/000104581026000011/index.htm",
    )

    raw_8ka = RawSecFiling(
        accession_number="0001045810-26-000042",
        cik="0001045810",
        ticker="NVDA",
        company_name="NVIDIA Corporation",
        form_type="8-K/A",
        filing_date=date(2026, 3, 5),
        accepted_at_utc=datetime(2026, 3, 5, 21, 15, 0, tzinfo=timezone.utc),
        items=("Item 8.01", "Item 9.01"),
        headline="Supply Update",
        full_text="Item 8.01 Other Events. See Exhibit 99.1 attached hereto.",
        raw_sections={"body": "Item 8.01 Other Events. See Exhibit 99.1 attached hereto."},
        exhibits=(
            RawSecExhibit(
                "EX-99.1",
                "Press Release",
                "ex99_1.htm",
                "FOR IMMEDIATE RELEASE: An industrial fire forced an emergency halt at our primary packaging substrate facility.",
            ),
        ),
        source_url=None,
    )

    staging_root = tmp_path / "staging_drop" / "sec"
    manifest_path, _ = emit_filings_staging_drop(
        staging_root,
        (raw_10k, raw_8ka),
        batch_id="zone-b-isolation-e2e",
        created_at_utc=datetime(2026, 3, 5, 21, 20, 0, tzinfo=timezone.utc),
    )

    # Consume through Harvester and Worker diode readers strictly offline
    harvester = HistoricalSECHarvester(output_dir=tmp_path / "out", staging_root=staging_root, rate_limit_delay_sec=0.0)
    worker = EdgarWorker(pg_conn=None, memgraph_driver=MagicMock(), staging_root=staging_root)

    staged_from_harvester = harvester.load_staged_manifest(manifest_path)
    staged_from_worker = worker.load_staged_manifest(manifest_path)
    assert len(staged_from_harvester) == 2
    assert len(staged_from_worker) == 2

    staged_10k, staged_8ka = staged_from_worker
    assert staged_10k.exhibits[2].source_mode == "sidecar"
    assert staged_10k.exhibits[2].was_truncated is True
    assert len(staged_10k.exhibits[2].text) == DEFAULT_MAX_FILING_CHARS

    # Feed ZoneBSecFiling directly into Zone B offline extractors
    extracted_10k = worker.client.extract_10k_sections(staged_10k, include_exhibit_10=True)
    assert extracted_10k["form"] == "10-K"
    assert "accelerated computing GPUs" in extracted_10k["item_1_business"]
    assert "Single-source wafer" in extracted_10k["item_1a_risk_factors"]
    assert "Audit Committee" in extracted_10k["item_1c_cybersecurity"]
    assert "Santa Clara" in extracted_10k["item_2_properties"]
    assert "antitrust injunctions" in extracted_10k["item_3_legal_proceedings"]
    assert "grew 85%" in extracted_10k["item_7_mda"]
    assert len(extracted_10k["subsidiaries"]) == 2
    # Executive comp EX-10.1 rejected; Wafer Supply EX-10.2 kept and windowed <= 50k
    assert len(extracted_10k["exhibit_10_contracts"]) == 1
    assert extracted_10k["exhibit_10_contracts"][0]["exhibit_key"] == "EX-10.2"
    assert extracted_10k["exhibit_10_contracts"][0]["matched_category"] == "SUPPLY_MANUFACTURING"
    assert len(extracted_10k["exhibit_10_contracts"][0]["text"]) <= DEFAULT_MAX_FILING_CHARS

    extracted_8k = worker.client.extract_8k_record(staged_8ka)
    assert extracted_8k["form"] == "8-K/A"
    assert "EX-99.1" in extracted_8k["exhibits"]
    assessment = assess_sec_8k_disruption(
        items=extracted_8k["items"],
        headline="Form 8-K/A Current Report",
        content=extracted_8k["text"],
        exhibit_texts=list(extracted_8k["exhibits"].values()),
    )
    assert assessment.is_material_operational_disruption is True
    assert assessment.disruption_category == OperationalDisruptionCategory.FACILITY_FIRE_OR_EXPLOSION
