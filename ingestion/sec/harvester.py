"""
Multi-Year SEC Historical Batch Harvester & Graph Worker.

Provides:
- `HistoricalSECHarvester`: Multi-threaded batch harvesting across S&P 500 constituents (Form 10-K, 10-Q, 8-K, Form 4)
- `EdgarWorker`: Ingestion pipeline extracting entities, subsidiaries, and risk edges into PostgreSQL & Memgraph
- CLI entry points for historical bulk downloading and pipeline execution
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

from knowledge_graph.memgraph_driver import get_memgraph_driver
from knowledge_graph.graph_store import MAX_LABEL_LENGTH, MAX_REL_TYPE_LENGTH
from universe import SP500Constituent, SP500UniverseManager
from .canon import (
    SECFormType,
    SECGraphLayer,
    get_corporate_action_harvest_forms,
    get_default_harvest_forms,
    get_foreign_harvest_forms,
    get_form_spec,
    get_governance_distress_harvest_forms,
    is_termination_eligible_form,
    normalize_form_type,
)
from .diode_reader import ZoneBSecFiling, load_staged_sec_filings
from .disruption_gating import DEFAULT_MAX_FILING_CHARS
from .exhibit_filters import (
    DEFAULT_SP500_BENCHMARK,
    StagedSecDiodeClient,
    ZoneBSecFilingExtractor,
)
from .foreign import (
    ForeignCounterparty,
    assess_sec_6k_disruption,
    lookup_foreign_counterparty,
)
from .parser import (
    EdgarEntityLinker,
    extract_sec_relationships,
    normalize_company_name,
    select_salient_sec_context,
    sync_sec_companies_from_sec,
)

logger = logging.getLogger("ingestion.sec.harvester")

DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "sec_historical"


class HistoricalSECHarvester:
    """Batch harvester for historical S&P 500 SEC filings with rate limiting and section extraction."""

    def __init__(
        self,
        output_dir: Path = DEFAULT_OUTPUT_DIR,
        client: Optional[Any] = None,
        rate_limit_delay_sec: float = 0.1,  # retained for legacy caller compatibility
        staging_root: Optional[str | Path] = None,
    ):
        self.output_dir = Path(output_dir)
        self.staging_root: Optional[Path] = Path(staging_root) if staging_root is not None else None
        self.client: Any = client or StagedSecDiodeClient(staging_root=self.staging_root)
        self.universe_manager = SP500UniverseManager()
        self.rate_limit_delay = rate_limit_delay_sec

    def load_staged_manifest(
        self,
        manifest_path: str | Path,
        *,
        max_chars: int = DEFAULT_MAX_FILING_CHARS,
    ) -> Tuple[ZoneBSecFiling, ...]:
        """Consume a SHA-256-verified `collectors.sec` staging drop strictly offline (ADR-00053)."""
        return load_staged_sec_filings(
            manifest_path,
            staging_root=self.staging_root,
            max_chars=max_chars,
        )

    def harvest_ticker_history(
        self,
        ticker: str,
        start_year: int = 2018,
        end_year: int = 2025,
        include_8k: bool = True,
        include_10q: bool = False,
        include_form4: bool = False,
    ) -> Dict[str, Any]:
        """Harvest full historical filing trajectory for a single constituent ticker."""
        clean_ticker = ticker.strip().upper()
        ticker_dir = self.output_dir / clean_ticker
        ticker_dir.mkdir(parents=True, exist_ok=True)

        summary: Dict[str, Any] = {
            "ticker": clean_ticker,
            "years_processed": [],
            "10k_count": 0,
            "8k_count": 0,
            "10q_count": 0,
            "form4_count": 0,
            "subsidiaries_captured": 0,
        }

        company = self.client.get_company(clean_ticker)
        if not company:
            logger.warning(f"Could not resolve SEC company for {clean_ticker}")
            return summary

        for yr in range(start_year, end_year + 1):
            time.sleep(self.rate_limit_delay)
            filing_10k = self.client.fetch_latest_10k(clean_ticker, year=yr)
            if filing_10k:
                sections = self.client.extract_10k_sections(filing_10k)
                acc = sections.get("accession_number", "UNKNOWN").replace("-", "")
                yr_dir = ticker_dir / f"{yr}_10K_{acc}"
                yr_dir.mkdir(parents=True, exist_ok=True)

                with open(yr_dir / "metadata.json", "w", encoding="utf-8") as f:
                    json.dump({
                        "ticker": clean_ticker,
                        "fiscal_year": yr,
                        "accession_number": sections.get("accession_number"),
                        "filing_date": sections.get("filing_date"),
                        "report_date": sections.get("report_date"),
                        "subsidiaries_count": len(sections.get("subsidiaries", [])),
                    }, f, indent=2)

                if sections.get("item_1_business"):
                    with open(yr_dir / "item_1_business.txt", "w", encoding="utf-8") as f:
                        f.write(sections["item_1_business"])

                if sections.get("item_1a_risk_factors"):
                    with open(yr_dir / "item_1a_risk_factors.txt", "w", encoding="utf-8") as f:
                        f.write(sections["item_1a_risk_factors"])

                if sections.get("subsidiaries"):
                    with open(yr_dir / "exhibit_21_subsidiaries.json", "w", encoding="utf-8") as f:
                        json.dump(sections["subsidiaries"], f, indent=2)

                summary["10k_count"] += 1
                summary["subsidiaries_captured"] += len(sections.get("subsidiaries", []))
                summary["years_processed"].append(yr)

            if include_8k:
                time.sleep(self.rate_limit_delay)
                eight_ks = self.client.fetch_recent_8k(clean_ticker, limit=10, year=yr)
                if eight_ks:
                    eight_dir = ticker_dir / f"{yr}_8K"
                    eight_dir.mkdir(parents=True, exist_ok=True)
                    for item in eight_ks:
                        acc = item.get("accession_number", "unknown").replace("-", "")
                        with open(eight_dir / f"{acc}.json", "w", encoding="utf-8") as f:
                            json.dump(item, f, indent=2)
                    summary["8k_count"] += len(eight_ks)

        return summary

    _STAGED_10K_SECTION_FILES: Tuple[Tuple[str, str], ...] = (
        ("item_1_business", "item_1_business.txt"),
        ("item_1a_risk_factors", "item_1a_risk_factors.txt"),
        ("item_1c_cybersecurity", "item_1c_cybersecurity.txt"),
        ("item_2_properties", "item_2_properties.txt"),
        ("item_3_legal_proceedings", "item_3_legal_proceedings.txt"),
        ("item_7_mda", "item_7_mda.txt"),
    )
    _STAGED_10Q_SECTION_FILES: Tuple[Tuple[str, str], ...] = (
        ("part1_item2_mda", "part1_item2_mda.txt"),
        ("part1_item3_market_risk", "part1_item3_market_risk.txt"),
        ("part2_item1_legal_proceedings", "part2_item1_legal_proceedings.txt"),
        ("part2_item1a_risk_factors", "part2_item1a_risk_factors.txt"),
    )

    def _stage_10k_bundle(
        self,
        acc_dir: Path,
        sections: Dict[str, Any],
        constituent: SP500Constituent,
        year: int,
        form_code: str,
    ) -> int:
        """Persist 10-K / 10-K/A metadata, narrative sections, and Exhibit 21 subsidiaries to disk."""
        acc_dir.mkdir(parents=True, exist_ok=True)
        ticker = constituent.ticker.upper()
        subs = sections.get("subsidiaries", [])
        ex10_contracts = sections.get("exhibit_10_contracts") or []
        populated_sections = [
            key for key, _ in self._STAGED_10K_SECTION_FILES if sections.get(key)
        ]
        meta = {
            "ticker": ticker,
            "cik": constituent.cik,
            "company_name": constituent.company_name,
            "gics_sector": constituent.gics_sector,
            "form": form_code,
            "year": year,
            "accession_number": sections.get("accession_number", "UNKNOWN"),
            "filing_date": sections.get("filing_date"),
            "acceptance_datetime": sections.get("acceptance_datetime"),
            "report_date": sections.get("report_date"),
            "sections_present": populated_sections,
            "subsidiaries_count": len(subs),
            "exhibit_10_count": len(ex10_contracts),
        }
        with open(acc_dir / "metadata.json", "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2)

        for section_key, filename in self._STAGED_10K_SECTION_FILES:
            text_val = sections.get(section_key, "")
            if text_val:
                with open(acc_dir / filename, "w", encoding="utf-8") as f:
                    f.write(text_val)

        if subs:
            with open(acc_dir / "subsidiaries.json", "w", encoding="utf-8") as f:
                json.dump(subs, f, indent=2)

        if ex10_contracts:
            with open(acc_dir / "exhibit_10_contracts.json", "w", encoding="utf-8") as f:
                json.dump(ex10_contracts, f, indent=2)

        return len(subs)

    def _stage_10q_bundle(
        self,
        acc_dir: Path,
        q_filing: Dict[str, Any],
        constituent: SP500Constituent,
        year: int,
        form_code: str,
    ) -> None:
        """Persist 10-Q / 10-Q/A metadata, composed quarterly narrative, and part-qualified sections."""
        acc_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            **q_filing,
            "ticker": q_filing.get("ticker") or constituent.ticker.upper(),
            "cik": q_filing.get("cik") or constituent.cik,
            "company_name": q_filing.get("company_name") or constituent.company_name,
            "gics_sector": q_filing.get("gics_sector") or constituent.gics_sector,
            "form": form_code,
            "year": year,
        }
        with open(acc_dir / "metadata.json", "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)

        q_text = q_filing.get("text", "")
        if q_text:
            with open(acc_dir / "quarterly_text.txt", "w", encoding="utf-8") as f:
                f.write(q_text)

        for section_key, filename in self._STAGED_10Q_SECTION_FILES:
            sec_text = q_filing.get(section_key, "")
            if sec_text:
                with open(acc_dir / filename, "w", encoding="utf-8") as f:
                    f.write(sec_text)

    def _stage_8k_bundle(
        self,
        acc_dir: Path,
        k_filing: Dict[str, Any],
        constituent: SP500Constituent,
        form_code: str,
    ) -> bool:
        """Normalize and persist a Form 8-K or 8-K/A envelope including Exhibit 99.x attachments."""
        from .disruption_gating import normalize_staged_8k_payload

        acc_dir.mkdir(parents=True, exist_ok=True)
        ticker = constituent.ticker.upper()
        canonical_8k = normalize_staged_8k_payload(
            {
                **k_filing,
                "cik": k_filing.get("cik") or constituent.cik,
                "ticker": k_filing.get("ticker") or ticker,
                "company_name": k_filing.get("company_name") or constituent.company_name,
                "form_type": normalize_form_type(k_filing.get("form") or k_filing.get("form_type"), default=form_code),
                "filing_timestamp": k_filing.get("filing_timestamp") or k_filing.get("acceptance_datetime"),
            },
            filing_path=acc_dir / "form8k_events.json",
            require_identity=False,
        )
        with open(acc_dir / "form8k_events.json", "w", encoding="utf-8") as f:
            json.dump(canonical_8k, f, indent=2)

        ex10_contracts = k_filing.get("exhibit_10_contracts") or []
        if ex10_contracts:
            with open(acc_dir / "exhibit_10_contracts.json", "w", encoding="utf-8") as f:
                json.dump(ex10_contracts, f, indent=2)

        return bool(canonical_8k.get("exhibit_texts"))

    def harvest_company_year(
        self,
        constituent: SP500Constituent,
        year: int,
        forms: Optional[List[str]] = None,
        *,
        include_exhibit_10: bool = False,
        include_corporate_actions: bool = False,
        include_governance_distress: bool = False,
    ) -> Dict[str, Any]:
        """Harvest all requested filings for a specific company and fiscal year (strictly honoring `forms`)."""
        requested = forms if forms is not None else list(get_default_harvest_forms())
        forms_to_fetch = [normalize_form_type(f) for f in requested]
        ticker = constituent.ticker.upper()
        company_year_dir = self.output_dir / ticker / str(year)
        company_year_dir.mkdir(parents=True, exist_ok=True)

        stats: Dict[str, Any] = {
            "ticker": ticker,
            "cik": constituent.cik,
            "company_name": constituent.company_name,
            "gics_sector": constituent.gics_sector,
            "year": year,
            "10k_downloaded": False,
            "10ka_count": 0,
            "10q_count": 0,
            "10qa_count": 0,
            "8k_count": 0,
            "8ka_count": 0,
            "exhibit_99_1_count": 0,
            "exhibit_10_count": 0,
            "form4_count": 0,
            "subsidiaries_count": 0,
            "filings_saved": [],
        }

        # 1. Form 10-K
        if SECFormType.FORM_10K.value in forms_to_fetch:
            time.sleep(self.rate_limit_delay)
            filing_10k = self.client.fetch_latest_10k(ticker, year=year)
            if filing_10k:
                sections = (
                    self.client.extract_10k_sections(filing_10k, include_exhibit_10=True)
                    if include_exhibit_10
                    else self.client.extract_10k_sections(filing_10k)
                )
                acc_num = sections.get("accession_number", "UNKNOWN")
                acc_dir = company_year_dir / f"10K_{acc_num}"
                sub_count = self._stage_10k_bundle(
                    acc_dir=acc_dir,
                    sections=sections,
                    constituent=constituent,
                    year=year,
                    form_code=SECFormType.FORM_10K.value,
                )
                stats["10k_downloaded"] = True
                stats["subsidiaries_count"] += sub_count
                stats["exhibit_10_count"] += len(sections.get("exhibit_10_contracts") or [])
                stats["filings_saved"].append(f"10K_{acc_num}")

        # 1b. Form 10-K/A (amendments stamped at amendment acceptance_datetime)
        if SECFormType.FORM_10KA.value in forms_to_fetch:
            time.sleep(self.rate_limit_delay)
            filings_10ka = self.client.fetch_10k_filings(
                ticker,
                year=year,
                form_type=SECFormType.FORM_10KA.value,
                limit=2,
            )
            for filing_10ka in filings_10ka:
                sections = (
                    self.client.extract_10k_sections(filing_10ka, include_exhibit_10=True)
                    if include_exhibit_10
                    else self.client.extract_10k_sections(filing_10ka)
                )
                acc_num = sections.get("accession_number", "UNKNOWN")
                acc_dir = company_year_dir / f"10KA_{acc_num}"
                sub_count = self._stage_10k_bundle(
                    acc_dir=acc_dir,
                    sections=sections,
                    constituent=constituent,
                    year=year,
                    form_code=SECFormType.FORM_10KA.value,
                )
                stats["10ka_count"] += 1
                stats["subsidiaries_count"] += sub_count
                stats["exhibit_10_count"] += len(sections.get("exhibit_10_contracts") or [])
                stats["filings_saved"].append(f"10KA_{acc_num}")

        # 2. Form 10-Q
        if SECFormType.FORM_10Q.value in forms_to_fetch:
            time.sleep(self.rate_limit_delay)
            filings_10q = self.client.fetch_10q_filings(ticker, year=year, limit=4)
            for q_filing in filings_10q:
                acc_num = q_filing.get("accession_number", "UNKNOWN")
                acc_dir = company_year_dir / f"10Q_{acc_num}"
                self._stage_10q_bundle(
                    acc_dir=acc_dir,
                    q_filing=q_filing,
                    constituent=constituent,
                    year=year,
                    form_code=SECFormType.FORM_10Q.value,
                )
                stats["10q_count"] += 1
                stats["filings_saved"].append(f"10Q_{acc_num}")

        # 2b. Form 10-Q/A
        if SECFormType.FORM_10QA.value in forms_to_fetch:
            time.sleep(self.rate_limit_delay)
            filings_10qa = self.client.fetch_10q_filings(
                ticker,
                year=year,
                limit=4,
                form_type=SECFormType.FORM_10QA.value,
            )
            for qa_filing in filings_10qa:
                acc_num = qa_filing.get("accession_number", "UNKNOWN")
                acc_dir = company_year_dir / f"10QA_{acc_num}"
                self._stage_10q_bundle(
                    acc_dir=acc_dir,
                    q_filing=qa_filing,
                    constituent=constituent,
                    year=year,
                    form_code=SECFormType.FORM_10QA.value,
                )
                stats["10qa_count"] += 1
                stats["filings_saved"].append(f"10QA_{acc_num}")

        # 3. Form 8-K
        if SECFormType.FORM_8K.value in forms_to_fetch:
            time.sleep(self.rate_limit_delay)
            filings_8k = (
                self.client.fetch_recent_8k(ticker, limit=5, year=year, include_exhibit_10=True)
                if include_exhibit_10
                else self.client.fetch_recent_8k(ticker, limit=5, year=year)
            )
            for k_filing in filings_8k:
                acc_num = k_filing.get("accession_number", "UNKNOWN")
                acc_dir = company_year_dir / f"8K_{acc_num}"
                has_exhibit = self._stage_8k_bundle(
                    acc_dir=acc_dir,
                    k_filing=k_filing,
                    constituent=constituent,
                    form_code=SECFormType.FORM_8K.value,
                )
                stats["8k_count"] += 1
                if has_exhibit:
                    stats["exhibit_99_1_count"] += 1
                stats["exhibit_10_count"] += len(k_filing.get("exhibit_10_contracts") or [])
                stats["filings_saved"].append(f"8K_{acc_num}")

        # 3b. Form 8-K/A
        if SECFormType.FORM_8KA.value in forms_to_fetch:
            time.sleep(self.rate_limit_delay)
            filings_8ka = (
                self.client.fetch_recent_8k(
                    ticker,
                    limit=5,
                    year=year,
                    form_type=SECFormType.FORM_8KA.value,
                    include_exhibit_10=True,
                )
                if include_exhibit_10
                else self.client.fetch_recent_8k(
                    ticker,
                    limit=5,
                    year=year,
                    form_type=SECFormType.FORM_8KA.value,
                )
            )
            for ka_filing in filings_8ka:
                acc_num = ka_filing.get("accession_number", "UNKNOWN")
                acc_dir = company_year_dir / f"8KA_{acc_num}"
                has_exhibit = self._stage_8k_bundle(
                    acc_dir=acc_dir,
                    k_filing=ka_filing,
                    constituent=constituent,
                    form_code=SECFormType.FORM_8KA.value,
                )
                stats["8ka_count"] += 1
                if has_exhibit:
                    stats["exhibit_99_1_count"] += 1
                stats["exhibit_10_count"] += len(ka_filing.get("exhibit_10_contracts") or [])
                stats["filings_saved"].append(f"8KA_{acc_num}")

        # 4. Form 4 (OPTIONAL_ABLATION — explicit opt-in via forms=["4"])
        if SECFormType.FORM_4.value in forms_to_fetch:
            time.sleep(self.rate_limit_delay)
            filings_4 = self.client.fetch_form4_transactions(ticker, limit=10, year=year)
            if filings_4:
                acc_dir = company_year_dir / "Form4_Transactions"
                acc_dir.mkdir(parents=True, exist_ok=True)
                with open(acc_dir / "form4_transactions.json", "w", encoding="utf-8") as f:
                    json.dump(filings_4, f, indent=2)
                stats["form4_count"] = len(filings_4)
                stats["filings_saved"].append("Form4_Transactions")

        # 5. Corporate Actions (ADR-00050 — strictly opt-in)
        if include_corporate_actions:
            ca_stats = self.harvest_corporate_actions_year(
                ticker,
                year,
                include_exhibit_10=include_exhibit_10,
            )
            stats["corporate_actions"] = ca_stats

        # 6. Governance Interlocks, Raw Materials & Distress (ADR-00051 — strictly opt-in)
        if include_governance_distress:
            gd_stats = self.harvest_governance_distress_year(ticker, year)
            stats["governance_distress"] = gd_stats

        # Write top-level company year summary
        with open(company_year_dir / "summary.json", "w", encoding="utf-8") as f:
            json.dump(stats, f, indent=2)

        return stats

    _STAGED_20F_SECTION_FILES: Tuple[Tuple[str, str], ...] = (
        ("item_3d_risk_factors", "item_3d_risk_factors.txt"),
        ("item_4_company_info", "item_4_company_info.txt"),
        ("item_5_operating_review", "item_5_operating_review.txt"),
    )

    def harvest_foreign_counterparty_year(
        self,
        counterparty: ForeignCounterparty,
        year: int,
        *,
        forms: Optional[List[str]] = None,
        include_exhibit_10: bool = False,
    ) -> Dict[str, Any]:
        """Opt-in batch harvest for a Foreign Private Issuer or Canadian MJDS counterparty (ADR-00049).

        Stages filings cleanly under `{output_dir}/FOREIGN/{TICKER}/{YEAR}/` without modifying
        domestic S&P 500 universe paths or default batch harvesting.
        """
        if forms is not None:
            forms_to_fetch = [normalize_form_type(f) for f in forms]
        else:
            default_foreign = [counterparty.annual_form]
            if counterparty.annual_form == SECFormType.FORM_20F.value:
                default_foreign.append(SECFormType.FORM_20FA.value)
            default_foreign.append(SECFormType.FORM_6K.value)
            forms_to_fetch = [f for f in default_foreign if f in get_foreign_harvest_forms()]

        ticker = counterparty.ticker.upper()
        year_dir = self.output_dir / "FOREIGN" / ticker / str(year)
        year_dir.mkdir(parents=True, exist_ok=True)

        stats: Dict[str, Any] = {
            "ticker": ticker,
            "cik": counterparty.cik,
            "company_name": counterparty.company_name,
            "home_country": counterparty.home_country,
            "gics_sector": counterparty.gics_sector,
            "year": year,
            "20f_count": 0,
            "20fa_count": 0,
            "40f_count": 0,
            "6k_count": 0,
            "exhibit_8_subsidiaries_count": 0,
            "exhibit_10_count": 0,
            "filings_saved": [],
        }

        # 1. Form 20-F & 20-F/A
        for form_code, prefix, count_key in (
            (SECFormType.FORM_20F.value, "20F", "20f_count"),
            (SECFormType.FORM_20FA.value, "20FA", "20fa_count"),
        ):
            if form_code not in forms_to_fetch:
                continue
            time.sleep(self.rate_limit_delay)
            filings_20f = self.client.fetch_20f_filings(ticker, year=year, form_type=form_code, limit=2)
            for f20 in filings_20f:
                sections = (
                    self.client.extract_20f_sections(f20, include_exhibit_10=True)
                    if include_exhibit_10
                    else self.client.extract_20f_sections(f20)
                )
                acc_num = sections.get("accession_number", "UNKNOWN")
                acc_dir = year_dir / f"{prefix}_{acc_num}"
                acc_dir.mkdir(parents=True, exist_ok=True)
                subs = sections.get("subsidiaries") or []
                ex10_contracts = sections.get("exhibit_10_contracts") or []
                meta = {
                    **counterparty.to_dict(),
                    "form": form_code,
                    "year": year,
                    "accession_number": acc_num,
                    "filing_date": sections.get("filing_date"),
                    "acceptance_datetime": sections.get("acceptance_datetime"),
                    "report_date": sections.get("report_date"),
                    "subsidiaries_count": len(subs),
                    "exhibit_10_count": len(ex10_contracts),
                }
                with open(acc_dir / "metadata.json", "w", encoding="utf-8") as f:
                    json.dump(meta, f, indent=2)
                for sec_key, fname in self._STAGED_20F_SECTION_FILES:
                    txt = sections.get(sec_key, "")
                    if txt:
                        with open(acc_dir / fname, "w", encoding="utf-8") as f:
                            f.write(txt)
                if subs:
                    with open(acc_dir / "exhibit_8_subsidiaries.json", "w", encoding="utf-8") as f:
                        json.dump(subs, f, indent=2)
                if ex10_contracts:
                    with open(acc_dir / "exhibit_10_contracts.json", "w", encoding="utf-8") as f:
                        json.dump(ex10_contracts, f, indent=2)
                stats[count_key] += 1
                stats["exhibit_8_subsidiaries_count"] += len(subs)
                stats["exhibit_10_count"] += len(ex10_contracts)
                stats["filings_saved"].append(f"{prefix}_{acc_num}")

        # 2. Canadian MJDS Form 40-F
        if SECFormType.FORM_40F.value in forms_to_fetch:
            time.sleep(self.rate_limit_delay)
            filings_40f = self.client.fetch_40f_filings(ticker, year=year, limit=2)
            for f40 in filings_40f:
                sections_40f = self.client.extract_40f_sections(f40)
                acc_num = sections_40f.get("accession_number", "UNKNOWN")
                acc_dir = year_dir / f"40F_{acc_num}"
                acc_dir.mkdir(parents=True, exist_ok=True)
                meta_40f = {
                    **counterparty.to_dict(),
                    "form": SECFormType.FORM_40F.value,
                    "year": year,
                    "accession_number": acc_num,
                    "filing_date": sections_40f.get("filing_date"),
                    "acceptance_datetime": sections_40f.get("acceptance_datetime"),
                    "report_date": sections_40f.get("report_date"),
                }
                with open(acc_dir / "metadata.json", "w", encoding="utf-8") as f:
                    json.dump(meta_40f, f, indent=2)
                aif_txt = sections_40f.get("annual_information_form", "")
                if aif_txt:
                    with open(acc_dir / "annual_information_form.txt", "w", encoding="utf-8") as f:
                        f.write(aif_txt)
                stats["40f_count"] += 1
                stats["filings_saved"].append(f"40F_{acc_num}")

        # 3. Form 6-K Current Reports (Rule 306 English-filtered + zero-shock gated)
        if SECFormType.FORM_6K.value in forms_to_fetch:
            time.sleep(self.rate_limit_delay)
            filings_6k = self.client.fetch_recent_6k(ticker, limit=10, year=year)
            for k6 in filings_6k:
                acc_num = k6.get("accession_number", "UNKNOWN")
                acc_dir = year_dir / f"6K_{acc_num}"
                acc_dir.mkdir(parents=True, exist_ok=True)
                ex_texts = list((k6.get("exhibits") or {}).values())
                assessment = assess_sec_6k_disruption(
                    headline=f"{counterparty.company_name} Form 6-K",
                    content=str(k6.get("text") or ""),
                    exhibit_texts=ex_texts,
                )
                staged_6k = {
                    **k6,
                    "ticker": ticker,
                    "cik": counterparty.cik,
                    "company_name": counterparty.company_name,
                    "home_country": counterparty.home_country,
                    "gics_sector": counterparty.gics_sector,
                    "disruption_assessment": assessment.model_dump(mode="json"),
                }
                with open(acc_dir / "form6k_events.json", "w", encoding="utf-8") as f:
                    json.dump(staged_6k, f, indent=2)
                stats["6k_count"] += 1
                stats["filings_saved"].append(f"6K_{acc_num}")

        with open(year_dir / "summary.json", "w", encoding="utf-8") as f:
            json.dump(stats, f, indent=2)

        return stats

    def harvest_corporate_actions_year(
        self,
        ticker_or_cik: str,
        year: int,
        *,
        forms: Optional[List[str]] = None,
        include_exhibit_2: bool = True,
        include_exhibit_10: bool = False,
    ) -> Dict[str, Any]:
        """Opt-in batch harvest for corporate actions, spin-offs, IPOs & M&A (ADR-00050).

        Stages filings cleanly under `{output_dir}/CORPORATE_ACTIONS/{TICKER}/{YEAR}/`
        without modifying default domestic batch harvesting.
        """
        allowed = set(get_corporate_action_harvest_forms())
        if forms is not None:
            forms_to_fetch = [normalize_form_type(f) for f in forms if normalize_form_type(f) in allowed]
        else:
            forms_to_fetch = list(get_corporate_action_harvest_forms())

        ticker = str(ticker_or_cik).strip().upper()
        year_dir = self.output_dir / "CORPORATE_ACTIONS" / ticker / str(year)
        year_dir.mkdir(parents=True, exist_ok=True)

        stats: Dict[str, Any] = {
            "ticker": ticker,
            "year": year,
            "forms_requested": forms_to_fetch,
            "filings_count": 0,
            "exhibit_2_count": 0,
            "exhibit_10_count": 0,
            "subsidiaries_count": 0,
            "filings_saved": [],
        }

        if not forms_to_fetch:
            with open(year_dir / "summary.json", "w", encoding="utf-8") as f:
                json.dump(stats, f, indent=2)
            return stats

        time.sleep(self.rate_limit_delay)
        filings = self.client.fetch_corporate_action_filings(
            ticker,
            forms=forms_to_fetch,
            year=year,
            limit=10,
        )

        for filing in filings:
            bundle = self.client.extract_corporate_action_bundle(
                filing,
                include_exhibit_2=include_exhibit_2,
                include_exhibit_10=include_exhibit_10,
                include_subsidiaries=True,
            )
            form_code = normalize_form_type(bundle.get("form"), default=SECFormType.FORM_S1.value)
            form_prefix = re.sub(r"[^A-Z0-9]+", "", form_code.upper()) or "CA"
            acc_num = bundle.get("accession_number", "UNKNOWN")
            acc_dir = year_dir / f"{form_prefix}_{acc_num}"
            acc_dir.mkdir(parents=True, exist_ok=True)

            sections = bundle.get("sections") or {}
            subs = bundle.get("subsidiaries") or []
            ex2_plans = bundle.get("exhibit_2_plans") or []
            ex10_contracts = bundle.get("exhibit_10_contracts") or []
            ca_meta = bundle.get("metadata") or {}

            meta = {
                "ticker": ticker,
                "form": form_code,
                "year": year,
                "accession_number": acc_num,
                "filing_date": bundle.get("filing_date"),
                "acceptance_datetime": bundle.get("acceptance_datetime"),
                "report_date": bundle.get("report_date"),
                "section_keys": sorted(sections.keys()),
                "subsidiaries_count": len(subs),
                "exhibit_2_count": len(ex2_plans),
                "exhibit_10_count": len(ex10_contracts),
            }
            with open(acc_dir / "metadata.json", "w", encoding="utf-8") as f:
                json.dump(meta, f, indent=2)
            if ca_meta:
                with open(acc_dir / "corporate_action_metadata.json", "w", encoding="utf-8") as f:
                    json.dump(ca_meta, f, indent=2)
            for sec_key, sec_text in sections.items():
                if sec_text:
                    with open(acc_dir / f"{sec_key}.txt", "w", encoding="utf-8") as f:
                        f.write(str(sec_text))
            if bundle.get("exhibit_99_1"):
                with open(acc_dir / "exhibit_99_1.txt", "w", encoding="utf-8") as f:
                    f.write(str(bundle["exhibit_99_1"]))
            if subs:
                with open(acc_dir / "subsidiaries.json", "w", encoding="utf-8") as f:
                    json.dump(subs, f, indent=2)
            if ex2_plans:
                with open(acc_dir / "exhibit_2_plans.json", "w", encoding="utf-8") as f:
                    json.dump(ex2_plans, f, indent=2)
            if ex10_contracts:
                with open(acc_dir / "exhibit_10_contracts.json", "w", encoding="utf-8") as f:
                    json.dump(ex10_contracts, f, indent=2)

            stats["filings_count"] += 1
            stats["subsidiaries_count"] += len(subs)
            stats["exhibit_2_count"] += len(ex2_plans)
            stats["exhibit_10_count"] += len(ex10_contracts)
            stats["filings_saved"].append(f"{form_prefix}_{acc_num}")

        with open(year_dir / "summary.json", "w", encoding="utf-8") as f:
            json.dump(stats, f, indent=2)

        return stats

    def harvest_governance_distress_year(
        self,
        ticker_or_cik: str,
        year: int,
        *,
        forms: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Opt-in batch harvest for Phase 2d forms (DEF 14A, SD, NT 10-K/Q, Form 25) (ADR-00051).

        Stages filings cleanly under `{output_dir}/GOVERNANCE_DISTRESS/{TICKER}/{YEAR}/`
        without modifying default domestic batch harvesting.
        """
        allowed = set(get_governance_distress_harvest_forms())
        if forms is not None:
            forms_to_fetch = [normalize_form_type(f) for f in forms if normalize_form_type(f) in allowed]
        else:
            forms_to_fetch = list(get_governance_distress_harvest_forms())

        ticker = str(ticker_or_cik).strip().upper()
        year_dir = self.output_dir / "GOVERNANCE_DISTRESS" / ticker / str(year)
        year_dir.mkdir(parents=True, exist_ok=True)

        stats: Dict[str, Any] = {
            "ticker": ticker,
            "year": year,
            "forms_requested": forms_to_fetch,
            "filings_count": 0,
            "filings_saved": [],
        }

        if not forms_to_fetch:
            with open(year_dir / "summary.json", "w", encoding="utf-8") as f:
                json.dump(stats, f, indent=2)
            return stats

        time.sleep(self.rate_limit_delay)
        filings = self.client.fetch_governance_distress_filings(
            ticker,
            forms=forms_to_fetch,
            year=year,
            limit=10,
        )

        for filing in filings:
            bundle = self.client.extract_governance_distress_bundle(filing)
            form_code = normalize_form_type(bundle.get("form"), default=SECFormType.FORM_DEF14A.value)
            form_prefix = re.sub(r"[^A-Z0-9]+", "", form_code.upper()) or "GD"
            acc_num = bundle.get("accession_number", "UNKNOWN")
            acc_dir = year_dir / f"{form_prefix}_{acc_num}"
            acc_dir.mkdir(parents=True, exist_ok=True)

            sections = bundle.get("sections") or {}
            structured_rec = bundle.get("structured_record") or {}
            meta = {
                "ticker": ticker,
                "form": form_code,
                "sec_graph_layer": bundle.get("sec_graph_layer"),
                "year": year,
                "accession_number": acc_num,
                "filing_date": bundle.get("filing_date"),
                "acceptance_datetime": bundle.get("acceptance_datetime"),
                "report_date": bundle.get("report_date"),
                "section_keys": sorted(sections.keys()),
                "has_structured_record": bool(structured_rec),
            }
            with open(acc_dir / "metadata.json", "w", encoding="utf-8") as f:
                json.dump(meta, f, indent=2)
            if structured_rec:
                with open(acc_dir / "structured_record.json", "w", encoding="utf-8") as f:
                    json.dump(structured_rec, f, indent=2)
            for sec_key, sec_text in sections.items():
                if sec_text:
                    with open(acc_dir / f"{sec_key}.txt", "w", encoding="utf-8") as f:
                        f.write(str(sec_text))

            stats["filings_count"] += 1
            stats["filings_saved"].append(f"{form_prefix}_{acc_num}")

        with open(year_dir / "summary.json", "w", encoding="utf-8") as f:
            json.dump(stats, f, indent=2)

        return stats

    def harvest_year(
        self,
        year: int,
        tickers: Optional[List[str]] = None,
        forms: Optional[List[str]] = None,
        max_companies: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Harvest filings for all point-in-time S&P 500 constituents in a given year."""
        logger.info(f"=== Starting S&P 500 SEC Historical Harvest for Year {year} ===")
        constituent_map: Dict[str, SP500Constituent] = {}
        for anchor_date in [f"{year}-01-01", f"{year}-06-30", f"{year}-12-31"]:
            for c in self.universe_manager.get_constituents_at_date(anchor_date):
                constituent_map[c.ticker.upper()] = c
        constituents = list(constituent_map.values())

        if tickers:
            ticker_set = {t.upper() for t in tickers}
            constituents = [c for c in constituents if c.ticker.upper() in ticker_set]

        if max_companies:
            constituents = constituents[:max_companies]

        logger.info(f"Targeting {len(constituents)} unique constituents active at any point in year {year}")

        results = []
        for i, c in enumerate(constituents, 1):
            logger.info(f"[{i}/{len(constituents)}] Harvesting {c.ticker} ({c.company_name}) [{c.gics_sector}] for {year}...")
            res = self.harvest_company_year(c, year, forms=forms)
            results.append(res)

        return results

    def harvest_multi_year(
        self,
        years: List[int],
        tickers: Optional[List[str]] = None,
        forms: Optional[List[str]] = None,
        max_companies: Optional[int] = None,
    ) -> Dict[int, List[Dict[str, Any]]]:
        """Sweep multiple fiscal years across historical S&P 500 constituents."""
        all_year_results = {}
        for yr in sorted(years):
            res = self.harvest_year(yr, tickers=tickers, forms=forms, max_companies=max_companies)
            all_year_results[yr] = res
        return all_year_results

    def register_dvc(self) -> None:
        """Track harvested historical SEC filings with DVC."""
        try:
            logger.info("Registering data/sec_historical with DVC...")
            project_root = Path(__file__).resolve().parent.parent.parent
            subprocess.run(
                [sys.executable, "-m", "dvc", "add", str(self.output_dir)],
                cwd=str(project_root),
                check=True,
                capture_output=True,
            )
            logger.info("Successfully tracked data/sec_historical with DVC")
        except Exception as e:
            logger.warning(f"DVC registration skipped or failed: {e}")


class EdgarWorker:
    """End-to-End SEC EDGAR Filing Processor and Memgraph / PostgreSQL loader."""

    def __init__(
        self,
        pg_conn=None,
        memgraph_driver=None,
        *,
        client: Optional[Any] = None,
        staging_root: Optional[str | Path] = None,
    ):
        self.pg_conn = pg_conn
        self.driver = memgraph_driver or get_memgraph_driver()
        self.staging_root: Optional[Path] = Path(staging_root) if staging_root is not None else None
        self.client: Any = client or StagedSecDiodeClient(staging_root=self.staging_root)
        self.linker = EdgarEntityLinker(pg_conn=self.pg_conn)
        self._gics_sector_index: Optional[Tuple[Dict[str, str], Dict[str, str]]] = None

    def load_staged_manifest(
        self,
        manifest_path: str | Path,
        *,
        max_chars: int = DEFAULT_MAX_FILING_CHARS,
    ) -> Tuple[ZoneBSecFiling, ...]:
        """Load and 50k-window verified `collectors.sec` filings across the read-only diode."""
        return load_staged_sec_filings(
            manifest_path,
            staging_root=self.staging_root,
            max_chars=max_chars,
        )

    def _resolve_gics_sector(
        self,
        *,
        ticker: Optional[str] = None,
        cik: Optional[str] = None,
    ) -> Optional[str]:
        """Resolve an S&P 500 issuer's GICS sector from the static offline registry for sector-aware gleaning."""
        if self._gics_sector_index is None:
            by_ticker: Dict[str, str] = {}
            by_cik: Dict[str, str] = {}
            reg_path = Path(__file__).resolve().parents[2] / "data" / "sp500_constituents_historical.json"
            if reg_path.is_file():
                try:
                    rows = json.loads(reg_path.read_text(encoding="utf-8"))
                    if isinstance(rows, list):
                        for row in rows:
                            if not isinstance(row, dict):
                                continue
                            sec = str(row.get("gics_sector") or "").strip()
                            if not sec:
                                continue
                            t = str(row.get("ticker") or "").strip().upper()
                            c_digits = re.sub(r"\D", "", str(row.get("cik") or ""))
                            c = c_digits.zfill(10) if c_digits else ""
                            if t and t not in by_ticker:
                                by_ticker[t] = sec
                            if c and c not in by_cik:
                                by_cik[c] = sec
                except Exception:
                    pass
            self._gics_sector_index = (by_ticker, by_cik)

        by_ticker, by_cik = self._gics_sector_index
        clean_ticker = str(ticker or "").strip().upper()
        if clean_ticker and clean_ticker in by_ticker:
            return by_ticker[clean_ticker]
        clean_cik = re.sub(r"\D", "", str(cik or ""))
        if clean_cik:
            padded = clean_cik.zfill(10)
            if padded in by_cik:
                return by_cik[padded]
        return None

    def process_company_10k(
        self,
        ticker_or_cik: str,
        year: Optional[int] = None,
        *,
        form_type: str = SECFormType.FORM_10K.value,
        gics_sector: Optional[str] = None,
        include_exhibit_10: bool = False,
    ) -> Dict[str, Any]:
        """Ingest, extract, and persist a company's 10-K or 10-K/A filing into PostgreSQL and Memgraph."""
        canonical_form = normalize_form_type(form_type, default=SECFormType.FORM_10K.value)
        logger.info(f"Processing {canonical_form} for {ticker_or_cik} (Year: {year or 'latest'})")

        if canonical_form == SECFormType.FORM_10KA.value:
            amendments = self.client.fetch_10k_filings(
                ticker_or_cik,
                year=year,
                form_type=canonical_form,
                limit=1,
            )
            filing = amendments[0] if amendments else None
        else:
            filing = self.client.fetch_latest_10k(ticker_or_cik, year=year)

        if not filing:
            logger.warning(f"No {canonical_form} filing found for {ticker_or_cik}")
            return {"status": "not_found", "nodes": 0, "edges": 0}

        sections = (
            self.client.extract_10k_sections(filing, include_exhibit_10=True)
            if include_exhibit_10
            else self.client.extract_10k_sections(filing)
        )
        effective_form = normalize_form_type(sections.get("form"), default=canonical_form)
        acc_num = sections.get("accession_number", "UNKNOWN")
        filing_date_str = sections.get("filing_date") or datetime.utcnow().strftime("%Y-%m-%d")
        acceptance_dt_str = sections.get("acceptance_datetime")
        report_date_str = sections.get("report_date") or filing_date_str

        primary_entity = self.linker.link_entity(ticker=ticker_or_cik, name=getattr(filing, "company", ticker_or_cik))
        cik = primary_entity["cik"] if primary_entity else getattr(filing, "cik", "")
        primary_name = primary_entity["company_name"] if primary_entity else ticker_or_cik
        ticker = primary_entity["ticker"] if primary_entity else ticker_or_cik
        resolved_sector = gics_sector or self._resolve_gics_sector(ticker=ticker, cik=cik)

        section_specs: Tuple[Tuple[str, str, str], ...] = (
            ("item_1_business", "Item 1 - Business", "Item 1"),
            ("item_1a_risk_factors", "Item 1A - Risk Factors", "Item 1A"),
            ("item_1c_cybersecurity", "Item 1C - Cybersecurity", "Item 1C"),
            ("item_2_properties", "Item 2 - Properties", "Item 2"),
            ("item_3_legal_proceedings", "Item 3 - Legal Proceedings", "Item 3"),
            ("item_7_mda", "Item 7 - Management Discussion and Analysis", "Item 7"),
        )
        subs = sections.get("subsidiaries", [])
        ex10_contracts = sections.get("exhibit_10_contracts") or []
        items_present = [short_label for key, _, short_label in section_specs if sections.get(key)]
        if subs:
            items_present.append("Exhibit 21")
        if ex10_contracts:
            items_present.append("Exhibit 10")
        if not items_present:
            items_present = ["Item 1", "Item 1A", "Exhibit 21"]

        if self.pg_conn:
            self._record_filing_queue(
                accession_number=acc_num,
                cik=cik,
                ticker=ticker,
                form_type=effective_form,
                filing_date=filing_date_str,
                report_date=report_date_str,
                items_present=items_present,
                status="processing",
            )

        extracted_nodes = []
        extracted_edges = []

        # 1. Process Exhibit 21 Subsidiaries
        if subs:
            sub_nodes, sub_edges = self._persist_subsidiaries(
                parent_cik=cik,
                parent_name=primary_name,
                parent_ticker=ticker,
                subsidiaries=subs,
                accession_number=acc_num,
                filing_date=filing_date_str,
                acceptance_datetime=acceptance_dt_str,
                form_type=effective_form,
            )
            extracted_nodes.extend(sub_nodes)
            extracted_edges.extend(sub_edges)

        # 2. Segment and extract relationships across all 6 core 10-K/10-K/A sections (ADR-00035 / ADR-00046)
        from ingestion.sec.parser import rank_salient_chunks
        from ingestion.segmentation.chunker import FilingMetadata, FinancialSectionSegmenter
        from knowledge_graph.chunk_store import DocumentChunkRecord, store_document_chunks
        from knowledge_graph.graph_store import GraphExtractionError, merge_chunk_extraction_payloads
        from retrieval.temporal import actionable_session

        doc_session_date, doc_known_at_utc, _ = actionable_session(
            acceptance_dt_str,
            fallback_doc_date=filing_date_str or None,
        )
        doc_valid_from_iso = doc_session_date.isoformat() if doc_session_date else None
        doc_known_at_iso = doc_known_at_utc.isoformat() if doc_known_at_utc else None

        segmenter = FinancialSectionSegmenter(max_tokens=800, overlap_tokens=120)
        filing_meta = FilingMetadata(
            cik=cik or "0000000000",
            ticker=ticker,
            company_name=primary_name,
            form_type=effective_form,
            period=report_date_str,
            filing_date=filing_date_str,
            accession_number=acc_num,
        )

        for section_key, section_label, _ in section_specs:
            section_text = sections.get(section_key, "")
            if not section_text:
                continue

            raw_chunks = segmenter.segment_filing(
                section_text,
                filing_meta,
                default_section_name=section_label,
            )
            ranked_chunks = rank_salient_chunks(raw_chunks)

            chunk_records = [
                DocumentChunkRecord(
                    chunk_id=c.chunk_id,
                    doc_id=acc_num,
                    source_type="sec_filing",
                    cik=cik or None,
                    section=c.section_name,
                    char_start=c.start_char,
                    char_end=c.end_char,
                    text=c.text,
                    valid_from=doc_valid_from_iso,
                    known_at=doc_known_at_iso,
                    form_type=effective_form,
                )
                for c in raw_chunks
            ]
            if self.pg_conn and chunk_records:
                try:
                    store_document_chunks(chunk_records, conn=self.pg_conn)
                except Exception as exc:
                    logger.warning("Failed storing SEC document_chunks for %s (%s): %s", acc_num, section_label, exc)

            per_chunk_payloads: List[Dict[str, Any]] = []
            for chunk in ranked_chunks:
                try:
                    try:
                        chunk_graph = extract_sec_relationships(
                            chunk.text,
                            source_id=f"{acc_num}:{section_key}",
                            doc_id=acc_num,
                            cik=cik,
                            ticker=ticker,
                            company_name=primary_name,
                            form_type=effective_form,
                            filing_date=filing_date_str,
                            section_name=chunk.section_name,
                            gics_sector=resolved_sector,
                        )
                    except TypeError:
                        try:
                            chunk_graph = extract_sec_relationships(
                                chunk.text,
                                source_id=f"{acc_num}:{section_key}",
                            )
                        except TypeError:
                            chunk_graph = extract_sec_relationships(chunk.text)
                except GraphExtractionError as exc:
                    logger.warning(
                        "Quarantined SEC %s chunk %s extraction for %s (%s): %s",
                        section_label,
                        chunk.chunk_id,
                        ticker_or_cik,
                        acc_num,
                        exc,
                    )
                    continue

                if chunk_graph.get("nodes") or chunk_graph.get("edges"):
                    for edge in chunk_graph.get("edges", []):
                        eprops = dict(edge.get("properties") or {})
                        eprops["evidence_chunk_ids"] = sorted(
                            {*(eprops.get("evidence_chunk_ids") or []), chunk.chunk_id}
                        )
                        edge["properties"] = eprops
                    chunk_graph["chunk_id"] = chunk.chunk_id
                    per_chunk_payloads.append(chunk_graph)

            if not per_chunk_payloads:
                continue

            graph_data = merge_chunk_extraction_payloads(per_chunk_payloads)
            n, e = self._persist_sec_graph_data(
                primary_name=primary_name,
                primary_ticker=ticker,
                graph_data=graph_data,
                accession_number=acc_num,
                filing_date=filing_date_str,
                form_type=effective_form,
                section=section_label,
                source_text=section_text,
                acceptance_datetime=acceptance_dt_str,
                evidence_chunk_ids=[c.chunk_id for c in raw_chunks],
            )
            extracted_nodes.extend(n)
            extracted_edges.extend(e)

        # 3. Process operational Exhibit 10 material contracts when present (ADR-00048)
        if ex10_contracts:
            ex10_parts: List[str] = []
            for contract in ex10_contracts:
                c_text = str(contract.get("text") or "").strip()
                if not c_text:
                    continue
                ex_key = str(contract.get("exhibit_key") or "EX-10").strip()
                cat = str(contract.get("matched_category") or "OPERATIONAL_CONTRACT").strip()
                desc = str(contract.get("description") or "").strip()
                header = f"[{ex_key} | {cat}" + (f" | {desc}" if desc else "") + "]"
                ex10_parts.append(f"{header}\n{c_text}")

            if ex10_parts:
                ex10_corpus = "\n\n".join(ex10_parts)
                ex10_label = "Exhibit 10 - Material Contract"
                ex10_chunks = segmenter.segment_filing(
                    ex10_corpus,
                    filing_meta,
                    default_section_name=ex10_label,
                )
                ex10_ranked = rank_salient_chunks(ex10_chunks)
                ex10_chunk_records = [
                    DocumentChunkRecord(
                        chunk_id=c.chunk_id,
                        doc_id=acc_num,
                        source_type="sec_filing",
                        cik=cik or None,
                        section=ex10_label,
                        char_start=c.start_char,
                        char_end=c.end_char,
                        text=c.text,
                        valid_from=doc_valid_from_iso,
                        known_at=doc_known_at_iso,
                        form_type=effective_form,
                    )
                    for c in ex10_chunks
                ]
                if self.pg_conn and ex10_chunk_records:
                    try:
                        store_document_chunks(ex10_chunk_records, conn=self.pg_conn)
                    except Exception as exc:
                        logger.warning("Failed storing Exhibit 10 document_chunks for %s: %s", acc_num, exc)

                ex10_payloads: List[Dict[str, Any]] = []
                for chunk in ex10_ranked:
                    try:
                        try:
                            chunk_graph = extract_sec_relationships(
                                chunk.text,
                                source_id=f"{acc_num}:exhibit_10",
                                doc_id=acc_num,
                                cik=cik,
                                ticker=ticker,
                                company_name=primary_name,
                                form_type=effective_form,
                                filing_date=filing_date_str,
                                section_name=ex10_label,
                                gics_sector=resolved_sector,
                            )
                        except TypeError:
                            try:
                                chunk_graph = extract_sec_relationships(
                                    chunk.text,
                                    source_id=f"{acc_num}:exhibit_10",
                                )
                            except TypeError:
                                chunk_graph = extract_sec_relationships(chunk.text)
                    except GraphExtractionError as exc:
                        logger.warning(
                            "Quarantined SEC Exhibit 10 chunk %s extraction for %s (%s): %s",
                            chunk.chunk_id,
                            ticker_or_cik,
                            acc_num,
                            exc,
                        )
                        continue

                    if chunk_graph.get("nodes") or chunk_graph.get("edges"):
                        for edge in chunk_graph.get("edges", []):
                            eprops = dict(edge.get("properties") or {})
                            eprops["evidence_chunk_ids"] = sorted(
                                {*(eprops.get("evidence_chunk_ids") or []), chunk.chunk_id}
                            )
                            eprops["sec_graph_layer"] = SECGraphLayer.DOMAIN1_OPERATIONAL.value
                            edge["properties"] = eprops
                        chunk_graph["chunk_id"] = chunk.chunk_id
                        ex10_payloads.append(chunk_graph)

                if ex10_payloads:
                    ex10_graph_data = merge_chunk_extraction_payloads(ex10_payloads)
                    n, e = self._persist_sec_graph_data(
                        primary_name=primary_name,
                        primary_ticker=ticker,
                        graph_data=ex10_graph_data,
                        accession_number=acc_num,
                        filing_date=filing_date_str,
                        form_type=effective_form,
                        section=ex10_label,
                        source_text=ex10_corpus,
                        acceptance_datetime=acceptance_dt_str,
                        evidence_chunk_ids=[c.chunk_id for c in ex10_chunks],
                    )
                    extracted_nodes.extend(n)
                    extracted_edges.extend(e)

        if self.pg_conn:
            self._update_filing_queue(
                accession_number=acc_num,
                status="completed",
                node_count=len(extracted_nodes),
                edge_count=len(extracted_edges),
            )

        logger.info(
            f"Completed {effective_form} processing for {ticker_or_cik}: {len(extracted_nodes)} nodes, {len(extracted_edges)} edges"
        )
        return {
            "status": "completed",
            "form_type": effective_form,
            "accession_number": acc_num,
            "nodes": len(extracted_nodes),
            "edges": len(extracted_edges),
        }

    def process_foreign_annual(
        self,
        ticker_or_cik: str,
        year: Optional[int] = None,
        *,
        form_type: str = SECFormType.FORM_20F.value,
        gics_sector: Optional[str] = None,
        include_exhibit_10: bool = False,
    ) -> Dict[str, Any]:
        """Ingest and persist a Foreign Private Issuer Form 20-F/20-F/A or Canadian 40-F filing (ADR-00049)."""
        canonical_form = normalize_form_type(form_type, default=SECFormType.FORM_20F.value)
        if canonical_form not in (
            SECFormType.FORM_20F.value,
            SECFormType.FORM_20FA.value,
            SECFormType.FORM_40F.value,
        ):
            raise ValueError(
                f"process_foreign_annual requires form_type in ('20-F', '20-F/A', '40-F'), got {form_type!r}"
            )

        if canonical_form == SECFormType.FORM_40F.value:
            filings = self.client.fetch_40f_filings(ticker_or_cik, year=year, limit=1)
        else:
            filings = self.client.fetch_20f_filings(ticker_or_cik, year=year, form_type=canonical_form, limit=1)

        filing = filings[0] if filings else None
        if not filing:
            logger.warning(f"No {canonical_form} filing found for {ticker_or_cik}")
            return {"status": "not_found", "form_type": canonical_form, "nodes": 0, "edges": 0}

        if canonical_form == SECFormType.FORM_40F.value:
            sections = self.client.extract_40f_sections(filing)
            section_specs: Tuple[Tuple[str, str, str], ...] = (
                ("annual_information_form", "Annual Information Form (40-F)", "AIF"),
            )
        else:
            sections = (
                self.client.extract_20f_sections(filing, include_exhibit_10=True)
                if include_exhibit_10
                else self.client.extract_20f_sections(filing)
            )
            section_specs = (
                ("item_3d_risk_factors", "Item 3.D - Risk Factors (20-F)", "Item 3.D"),
                ("item_4_company_info", "Item 4 - Information on the Company (20-F)", "Item 4"),
                ("item_5_operating_review", "Item 5 - Operating and Financial Review (20-F)", "Item 5"),
            )

        effective_form = normalize_form_type(sections.get("form"), default=canonical_form)
        acc_num = sections.get("accession_number", "UNKNOWN")
        filing_date_str = sections.get("filing_date") or datetime.utcnow().strftime("%Y-%m-%d")
        acceptance_dt_str = sections.get("acceptance_datetime")
        report_date_str = sections.get("report_date") or filing_date_str

        foreign_meta = lookup_foreign_counterparty(ticker_or_cik)
        primary_entity = self.linker.link_entity(
            ticker=ticker_or_cik,
            name=(foreign_meta.company_name if foreign_meta else getattr(filing, "company", ticker_or_cik)),
        )
        cik = (
            (primary_entity.get("cik") if primary_entity else None)
            or (foreign_meta.cik if foreign_meta else None)
            or str(getattr(filing, "cik", "") or "")
        )
        primary_name = (
            (primary_entity.get("company_name") if primary_entity else None)
            or (foreign_meta.company_name if foreign_meta else ticker_or_cik)
        )
        ticker = (
            (primary_entity.get("ticker") if primary_entity else None)
            or (foreign_meta.ticker if foreign_meta else ticker_or_cik.upper())
        )
        resolved_sector = gics_sector or (foreign_meta.gics_sector if foreign_meta else None)

        subs = sections.get("subsidiaries") or []
        items_present = [short_label for key, _, short_label in section_specs if sections.get(key)]
        if subs:
            items_present.append("Exhibit 8")

        if self.pg_conn:
            self._record_filing_queue(
                accession_number=acc_num,
                cik=cik,
                ticker=ticker,
                form_type=effective_form,
                filing_date=filing_date_str,
                report_date=report_date_str,
                items_present=items_present,
                status="processing",
            )

        extracted_nodes: List[str] = []
        extracted_edges: List[Dict[str, Any]] = []

        # 1. Persist Exhibit 8 Subsidiaries (FPI equivalent of Exhibit 21)
        if subs:
            sub_nodes, sub_edges = self._persist_subsidiaries(
                parent_cik=cik,
                parent_name=primary_name,
                parent_ticker=ticker,
                subsidiaries=subs,
                accession_number=acc_num,
                filing_date=filing_date_str,
                acceptance_datetime=acceptance_dt_str,
                form_type=effective_form,
                section="Exhibit 8 - Significant Subsidiaries (20-F)",
            )
            extracted_nodes.extend(sub_nodes)
            extracted_edges.extend(sub_edges)

        # 2. Segment and extract narrative sections with PiT anchoring
        from ingestion.sec.parser import rank_salient_chunks
        from ingestion.segmentation.chunker import FilingMetadata, FinancialSectionSegmenter
        from knowledge_graph.chunk_store import DocumentChunkRecord, store_document_chunks
        from knowledge_graph.graph_store import GraphExtractionError, merge_chunk_extraction_payloads
        from retrieval.temporal import actionable_session

        doc_session_date, doc_known_at_utc, _ = actionable_session(
            acceptance_dt_str,
            fallback_doc_date=filing_date_str or None,
        )
        doc_valid_from_iso = doc_session_date.isoformat() if doc_session_date else None
        doc_known_at_iso = doc_known_at_utc.isoformat() if doc_known_at_utc else None

        segmenter = FinancialSectionSegmenter(max_tokens=800, overlap_tokens=120)
        filing_meta = FilingMetadata(
            cik=cik or "0000000000",
            ticker=ticker,
            company_name=primary_name,
            form_type=effective_form,
            period=report_date_str,
            filing_date=filing_date_str,
            accession_number=acc_num,
        )

        for section_key, section_label, _ in section_specs:
            section_text = sections.get(section_key, "")
            if not section_text:
                continue

            raw_chunks = segmenter.segment_filing(
                section_text,
                filing_meta,
                default_section_name=section_label,
            )
            ranked_chunks = rank_salient_chunks(raw_chunks)
            chunk_records = [
                DocumentChunkRecord(
                    chunk_id=c.chunk_id,
                    doc_id=acc_num,
                    source_type="sec_filing",
                    cik=cik or None,
                    section=c.section_name,
                    char_start=c.start_char,
                    char_end=c.end_char,
                    text=c.text,
                    valid_from=doc_valid_from_iso,
                    known_at=doc_known_at_iso,
                    form_type=effective_form,
                )
                for c in raw_chunks
            ]
            if self.pg_conn and chunk_records:
                try:
                    store_document_chunks(chunk_records, conn=self.pg_conn)
                except Exception as exc:
                    logger.warning("Failed storing foreign SEC chunks for %s (%s): %s", acc_num, section_label, exc)

            per_chunk_payloads: List[Dict[str, Any]] = []
            for chunk in ranked_chunks:
                try:
                    try:
                        chunk_graph = extract_sec_relationships(
                            chunk.text,
                            source_id=f"{acc_num}:{section_key}",
                            doc_id=acc_num,
                            cik=cik,
                            ticker=ticker,
                            company_name=primary_name,
                            form_type=effective_form,
                            filing_date=filing_date_str,
                            section_name=chunk.section_name,
                            gics_sector=resolved_sector,
                        )
                    except TypeError:
                        chunk_graph = extract_sec_relationships(chunk.text, source_id=f"{acc_num}:{section_key}")
                except GraphExtractionError as exc:
                    logger.warning("Quarantined foreign %s chunk %s: %s", section_label, chunk.chunk_id, exc)
                    continue

                if chunk_graph.get("nodes") or chunk_graph.get("edges"):
                    for edge in chunk_graph.get("edges", []):
                        eprops = dict(edge.get("properties") or {})
                        eprops["evidence_chunk_ids"] = sorted(
                            {*(eprops.get("evidence_chunk_ids") or []), chunk.chunk_id}
                        )
                        eprops["sec_graph_layer"] = SECGraphLayer.DOMAIN1_OPERATIONAL.value
                        edge["properties"] = eprops
                    chunk_graph["chunk_id"] = chunk.chunk_id
                    per_chunk_payloads.append(chunk_graph)

            if not per_chunk_payloads:
                continue

            graph_data = merge_chunk_extraction_payloads(per_chunk_payloads)
            n, e = self._persist_sec_graph_data(
                primary_name=primary_name,
                primary_ticker=ticker,
                graph_data=graph_data,
                accession_number=acc_num,
                filing_date=filing_date_str,
                form_type=effective_form,
                section=section_label,
                source_text=section_text,
                acceptance_datetime=acceptance_dt_str,
                evidence_chunk_ids=[c.chunk_id for c in raw_chunks],
            )
            extracted_nodes.extend(n)
            extracted_edges.extend(e)

        if self.pg_conn:
            self._update_filing_queue(
                accession_number=acc_num,
                status="completed",
                node_count=len(extracted_nodes),
                edge_count=len(extracted_edges),
            )

        return {
            "status": "completed",
            "form_type": effective_form,
            "accession_number": acc_num,
            "nodes": len(extracted_nodes),
            "edges": len(extracted_edges),
        }

    _CORPORATE_ACTION_SECTION_LABELS: Dict[str, str] = {
        "spinoff_tsa_overview": "Information Statement - Spin-Off Overview (Form 10)",
        "business_overview": "Prospectus Business & Supply Chain (S-1/F-1)",
        "risk_factors": "Item 1A - Risk Factors",
        "properties_facilities": "Item 2 - Properties",
        "merger_summary_remedies": "Merger Summary, Facilities & Regulatory Remedies (S-4/F-4/DEFM14A)",
        "tender_offer_terms": "Tender Offer Terms & Recommendation (SC TO-T/SC 14D-9)",
    }

    _CORPORATE_ACTION_DEFAULT_SECTION: Dict[str, str] = {
        SECFormType.FORM_10.value: "Information Statement - Spin-Off Overview (Form 10)",
        SECFormType.FORM_S1.value: "Prospectus Business & Supply Chain (S-1/F-1)",
        SECFormType.FORM_F1.value: "Prospectus Business & Supply Chain (S-1/F-1)",
        SECFormType.FORM_S4.value: "Merger Summary, Facilities & Regulatory Remedies (S-4/F-4/DEFM14A)",
        SECFormType.FORM_F4.value: "Merger Summary, Facilities & Regulatory Remedies (S-4/F-4/DEFM14A)",
        SECFormType.FORM_DEFM14A.value: "Merger Summary, Facilities & Regulatory Remedies (S-4/F-4/DEFM14A)",
        SECFormType.FORM_SC_TO_T.value: "Tender Offer Terms & Recommendation (SC TO-T/SC 14D-9)",
        SECFormType.FORM_SC_14D9.value: "Tender Offer Terms & Recommendation (SC TO-T/SC 14D-9)",
    }

    def process_corporate_action(
        self,
        ticker_or_cik: str,
        *,
        form_type: str,
        year: Optional[int] = None,
        gics_sector: Optional[str] = None,
        include_exhibit_2: bool = True,
        include_exhibit_10: bool = False,
    ) -> Dict[str, Any]:
        """Ingest and persist an opt-in corporate-action SEC filing without setting `valid_to` (ADR-00050)."""
        canonical_form = normalize_form_type(form_type)
        allowed_forms = set(get_corporate_action_harvest_forms())
        if canonical_form not in allowed_forms:
            raise ValueError(
                f"process_corporate_action requires form_type in {sorted(allowed_forms)}, got {form_type!r}"
            )

        filings = self.client.fetch_corporate_action_filings(
            ticker_or_cik,
            forms=[canonical_form],
            year=year,
            limit=1,
        )
        filing = filings[0] if filings else None
        if not filing:
            logger.warning(f"No {canonical_form} corporate action filing found for {ticker_or_cik}")
            return {"status": "not_found", "form_type": canonical_form, "nodes": 0, "edges": 0}

        bundle = self.client.extract_corporate_action_bundle(
            filing,
            include_exhibit_2=include_exhibit_2,
            include_exhibit_10=include_exhibit_10,
            include_subsidiaries=True,
        )
        effective_form = normalize_form_type(bundle.get("form"), default=canonical_form)
        acc_num = bundle.get("accession_number", "UNKNOWN")
        filing_date_str = bundle.get("filing_date") or datetime.utcnow().strftime("%Y-%m-%d")
        acceptance_dt_str = bundle.get("acceptance_datetime")
        report_date_str = bundle.get("report_date") or filing_date_str

        primary_entity = self.linker.link_entity(
            ticker=ticker_or_cik,
            name=getattr(filing, "company", ticker_or_cik),
        )
        cik = (
            (primary_entity.get("cik") if primary_entity else None)
            or str(getattr(filing, "cik", "") or "")
        )
        primary_name = (
            (primary_entity.get("company_name") if primary_entity else None)
            or str(getattr(filing, "company", ticker_or_cik) or ticker_or_cik)
        )
        ticker = (
            (primary_entity.get("ticker") if primary_entity else None)
            or str(ticker_or_cik).strip().upper()
        )
        resolved_sector = gics_sector or self._resolve_gics_sector(ticker=ticker, cik=cik)

        sections = bundle.get("sections") or {}
        subs = bundle.get("subsidiaries") or []
        ex2_plans = bundle.get("exhibit_2_plans") or []
        ex10_contracts = bundle.get("exhibit_10_contracts") or []

        items_present = list(sections.keys())
        if subs:
            items_present.append("Exhibit 8" if effective_form == SECFormType.FORM_F1.value else "Exhibit 21")
        if ex2_plans:
            items_present.append("Exhibit 2")
        if ex10_contracts:
            items_present.append("Exhibit 10")

        if self.pg_conn:
            self._record_filing_queue(
                accession_number=acc_num,
                cik=cik,
                ticker=ticker,
                form_type=effective_form,
                filing_date=filing_date_str,
                report_date=report_date_str,
                items_present=items_present,
                status="processing",
            )

        extracted_nodes: List[str] = []
        extracted_edges: List[Dict[str, Any]] = []

        # 1. Persist IPO Subsidiary Schedules (S-1 -> Exhibit 21, F-1 -> Exhibit 8)
        if subs:
            sub_section = (
                "Exhibit 8 - Significant Subsidiaries (20-F)"
                if effective_form == SECFormType.FORM_F1.value
                else "Exhibit 21 - Subsidiaries"
            )
            sub_nodes, sub_edges = self._persist_subsidiaries(
                parent_cik=cik,
                parent_name=primary_name,
                parent_ticker=ticker,
                subsidiaries=subs,
                accession_number=acc_num,
                filing_date=filing_date_str,
                acceptance_datetime=acceptance_dt_str,
                form_type=effective_form,
                section=sub_section,
            )
            extracted_nodes.extend(sub_nodes)
            extracted_edges.extend(sub_edges)

        # 2. Segment and extract narrative sections, Exhibit 2 plans & opt-in Exhibit 10 contracts
        from ingestion.sec.parser import rank_salient_chunks
        from ingestion.segmentation.chunker import FilingMetadata, FinancialSectionSegmenter
        from knowledge_graph.chunk_store import DocumentChunkRecord, store_document_chunks
        from knowledge_graph.graph_store import GraphExtractionError, merge_chunk_extraction_payloads
        from retrieval.temporal import actionable_session

        doc_session_date, doc_known_at_utc, _ = actionable_session(
            acceptance_dt_str,
            fallback_doc_date=filing_date_str or None,
        )
        doc_valid_from_iso = doc_session_date.isoformat() if doc_session_date else None
        doc_known_at_iso = doc_known_at_utc.isoformat() if doc_known_at_utc else None

        segmenter = FinancialSectionSegmenter(max_tokens=800, overlap_tokens=120)
        filing_meta = FilingMetadata(
            cik=cik or "0000000000",
            ticker=ticker,
            company_name=primary_name,
            form_type=effective_form,
            period=report_date_str,
            filing_date=filing_date_str,
            accession_number=acc_num,
        )

        default_sec_label = self._CORPORATE_ACTION_DEFAULT_SECTION.get(
            effective_form,
            "Prospectus Business & Supply Chain (S-1/F-1)",
        )
        text_blocks: List[Tuple[str, str, str]] = [
            (
                sec_key,
                self._CORPORATE_ACTION_SECTION_LABELS.get(sec_key, default_sec_label),
                str(sec_text),
            )
            for sec_key, sec_text in sections.items()
            if sec_text
        ]
        for idx, plan in enumerate(ex2_plans, start=1):
            plan_text = str(plan.get("text") or "")
            if plan_text:
                text_blocks.append(
                    (
                        f"exhibit_2_{idx}",
                        "Exhibit 2 - Plan of Acquisition, Merger or Divestiture",
                        plan_text,
                    )
                )
        for idx, contract in enumerate(ex10_contracts, start=1):
            contract_text = str(contract.get("text") or "")
            if contract_text:
                text_blocks.append(
                    (
                        f"exhibit_10_{idx}",
                        "Exhibit 10 - Material Contract",
                        contract_text,
                    )
                )

        for block_key, section_label, block_text in text_blocks:
            raw_chunks = segmenter.segment_filing(
                block_text,
                filing_meta,
                default_section_name=section_label,
            )
            ranked_chunks = rank_salient_chunks(raw_chunks)
            chunk_records = [
                DocumentChunkRecord(
                    chunk_id=c.chunk_id,
                    doc_id=acc_num,
                    source_type="sec_filing",
                    cik=cik or None,
                    section=c.section_name,
                    char_start=c.start_char,
                    char_end=c.end_char,
                    text=c.text,
                    valid_from=doc_valid_from_iso,
                    known_at=doc_known_at_iso,
                    form_type=effective_form,
                )
                for c in raw_chunks
            ]
            if self.pg_conn and chunk_records:
                try:
                    store_document_chunks(chunk_records, conn=self.pg_conn)
                except Exception as exc:
                    logger.warning(
                        "Failed storing corporate-action chunks for %s (%s): %s",
                        acc_num,
                        section_label,
                        exc,
                    )

            per_chunk_payloads: List[Dict[str, Any]] = []
            for chunk in ranked_chunks:
                try:
                    try:
                        chunk_graph = extract_sec_relationships(
                            chunk.text,
                            source_id=f"{acc_num}:{block_key}",
                            doc_id=acc_num,
                            cik=cik,
                            ticker=ticker,
                            company_name=primary_name,
                            form_type=effective_form,
                            filing_date=filing_date_str,
                            section_name=chunk.section_name,
                            gics_sector=resolved_sector,
                        )
                    except TypeError:
                        chunk_graph = extract_sec_relationships(chunk.text, source_id=f"{acc_num}:{block_key}")
                except GraphExtractionError as exc:
                    logger.warning("Quarantined corporate-action %s chunk %s: %s", section_label, chunk.chunk_id, exc)
                    continue

                if chunk_graph.get("nodes") or chunk_graph.get("edges"):
                    for edge in chunk_graph.get("edges", []):
                        eprops = dict(edge.get("properties") or {})
                        eprops["evidence_chunk_ids"] = sorted(
                            {*(eprops.get("evidence_chunk_ids") or []), chunk.chunk_id}
                        )
                        eprops["sec_graph_layer"] = SECGraphLayer.DOMAIN1_OPERATIONAL.value
                        edge["properties"] = eprops
                    chunk_graph["chunk_id"] = chunk.chunk_id
                    per_chunk_payloads.append(chunk_graph)

            if not per_chunk_payloads:
                continue

            graph_data = merge_chunk_extraction_payloads(per_chunk_payloads)
            n, e = self._persist_sec_graph_data(
                primary_name=primary_name,
                primary_ticker=ticker,
                graph_data=graph_data,
                accession_number=acc_num,
                filing_date=filing_date_str,
                form_type=effective_form,
                section=section_label,
                source_text=block_text,
                acceptance_datetime=acceptance_dt_str,
                evidence_chunk_ids=[c.chunk_id for c in raw_chunks],
            )
            extracted_nodes.extend(n)
            extracted_edges.extend(e)

        if self.pg_conn:
            self._update_filing_queue(
                accession_number=acc_num,
                status="completed",
                node_count=len(extracted_nodes),
                edge_count=len(extracted_edges),
            )

        return {
            "status": "completed",
            "form_type": effective_form,
            "accession_number": acc_num,
            "metadata": bundle.get("metadata") or {},
            "nodes": len(extracted_nodes),
            "edges": len(extracted_edges),
        }

    _GOVERNANCE_DISTRESS_SECTION_LABELS: Dict[str, str] = {
        "board_interlocks": "Governance - Board Interlocks & Item 404 Related-Party (DEF 14A)",
        "related_party_transactions": "Governance - Board Interlocks & Item 404 Related-Party (DEF 14A)",
        "conflict_minerals_summary": "Conflict Minerals & 3TG Smelter Disclosure (Form SD)",
        "late_filing_narrative": "Late Filing Narrative Explanation (NT 10-K/NT 10-Q)",
    }

    def process_governance_distress(
        self,
        ticker_or_cik: str,
        *,
        form_type: str,
        year: Optional[int] = None,
        gics_sector: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Ingest and persist an opt-in Phase 2d filing respecting canonical `sec_graph_layer` (ADR-00051)."""
        canonical_form = normalize_form_type(form_type)
        allowed_forms = set(get_governance_distress_harvest_forms())
        if canonical_form not in allowed_forms:
            raise ValueError(
                f"process_governance_distress requires form_type in {sorted(allowed_forms)}, got {form_type!r}"
            )

        filings = self.client.fetch_governance_distress_filings(
            ticker_or_cik,
            forms=[canonical_form],
            year=year,
            limit=1,
        )
        filing = filings[0] if filings else None
        if not filing:
            logger.warning(f"No {canonical_form} Phase 2d filing found for {ticker_or_cik}")
            return {"status": "not_found", "form_type": canonical_form, "nodes": 0, "edges": 0}

        bundle = self.client.extract_governance_distress_bundle(filing)
        effective_form = normalize_form_type(bundle.get("form"), default=canonical_form)
        spec = get_form_spec(effective_form)
        target_layer = (
            spec.graph_layer.value
            if spec is not None
            else str(bundle.get("sec_graph_layer") or SECGraphLayer.DOMAIN1_OPERATIONAL.value)
        )

        acc_num = bundle.get("accession_number", "UNKNOWN")
        filing_date_str = bundle.get("filing_date") or datetime.utcnow().strftime("%Y-%m-%d")
        acceptance_dt_str = bundle.get("acceptance_datetime")
        report_date_str = bundle.get("report_date") or filing_date_str

        primary_entity = self.linker.link_entity(
            ticker=ticker_or_cik,
            name=getattr(filing, "company", ticker_or_cik),
        )
        cik = (
            (primary_entity.get("cik") if primary_entity else None)
            or str(getattr(filing, "cik", "") or "")
        )
        primary_name = (
            (primary_entity.get("company_name") if primary_entity else None)
            or str(getattr(filing, "company", ticker_or_cik) or ticker_or_cik)
        )
        ticker = (
            (primary_entity.get("ticker") if primary_entity else None)
            or str(ticker_or_cik).strip().upper()
        )
        resolved_sector = gics_sector or self._resolve_gics_sector(ticker=ticker, cik=cik)

        sections = bundle.get("sections") or {}
        structured_rec = bundle.get("structured_record") or {}
        items_present = list(sections.keys()) or ([effective_form] if structured_rec else [])

        if self.pg_conn:
            self._record_filing_queue(
                accession_number=acc_num,
                cik=cik,
                ticker=ticker,
                form_type=effective_form,
                filing_date=filing_date_str,
                report_date=report_date_str,
                items_present=items_present,
                status="processing",
            )

        extracted_nodes: List[str] = []
        extracted_edges: List[Dict[str, Any]] = []
        persisted_chunks: List[Dict[str, Any]] = []

        if sections:
            from ingestion.sec.parser import rank_salient_chunks
            from ingestion.segmentation.chunker import FilingMetadata, FinancialSectionSegmenter
            from knowledge_graph.chunk_store import DocumentChunkRecord, store_document_chunks
            from knowledge_graph.graph_store import GraphExtractionError, merge_chunk_extraction_payloads
            from retrieval.temporal import actionable_session

            doc_session_date, doc_known_at_utc, _ = actionable_session(
                acceptance_dt_str,
                fallback_doc_date=filing_date_str or None,
            )
            doc_valid_from_iso = doc_session_date.isoformat() if doc_session_date else None
            doc_known_at_iso = doc_known_at_utc.isoformat() if doc_known_at_utc else None

            segmenter = FinancialSectionSegmenter(max_tokens=800, overlap_tokens=120)
            filing_meta = FilingMetadata(
                cik=cik or "0000000000",
                ticker=ticker,
                company_name=primary_name,
                form_type=effective_form,
                period=report_date_str,
                filing_date=filing_date_str,
                accession_number=acc_num,
            )

            for sec_key, sec_text in sections.items():
                if not sec_text:
                    continue
                section_label = self._GOVERNANCE_DISTRESS_SECTION_LABELS.get(sec_key, sec_key)
                raw_chunks = segmenter.segment_filing(
                    str(sec_text),
                    filing_meta,
                    default_section_name=section_label,
                )
                ranked_chunks = rank_salient_chunks(raw_chunks)
                chunk_records = [
                    DocumentChunkRecord(
                        chunk_id=c.chunk_id,
                        doc_id=acc_num,
                        source_type="sec_filing",
                        cik=cik or None,
                        section=c.section_name,
                        char_start=c.start_char,
                        char_end=c.end_char,
                        text=c.text,
                        valid_from=doc_valid_from_iso,
                        known_at=doc_known_at_iso,
                        form_type=effective_form,
                        sec_graph_layer=target_layer,
                    )
                    for c in raw_chunks
                ]
                persisted_chunks.extend(rec.to_dict() for rec in chunk_records)
                if self.pg_conn and chunk_records:
                    try:
                        store_document_chunks(chunk_records, conn=self.pg_conn)
                    except Exception as exc:
                        logger.warning(
                            "Failed storing Phase 2d chunks for %s (%s): %s",
                            acc_num,
                            section_label,
                            exc,
                        )

                per_chunk_payloads: List[Dict[str, Any]] = []
                for chunk in ranked_chunks:
                    try:
                        try:
                            chunk_graph = extract_sec_relationships(
                                chunk.text,
                                source_id=f"{acc_num}:{sec_key}",
                                doc_id=acc_num,
                                cik=cik,
                                ticker=ticker,
                                company_name=primary_name,
                                form_type=effective_form,
                                filing_date=filing_date_str,
                                section_name=chunk.section_name,
                                gics_sector=resolved_sector,
                            )
                        except TypeError:
                            chunk_graph = extract_sec_relationships(chunk.text, source_id=f"{acc_num}:{sec_key}")
                    except GraphExtractionError as exc:
                        logger.warning(
                            "Quarantined Phase 2d %s chunk %s: %s",
                            section_label,
                            chunk.chunk_id,
                            exc,
                        )
                        continue

                    if chunk_graph.get("nodes") or chunk_graph.get("edges"):
                        for edge in chunk_graph.get("edges", []):
                            eprops = dict(edge.get("properties") or {})
                            eprops["evidence_chunk_ids"] = sorted(
                                {*(eprops.get("evidence_chunk_ids") or []), chunk.chunk_id}
                            )
                            eprops["sec_graph_layer"] = target_layer
                            edge["properties"] = eprops
                        chunk_graph["chunk_id"] = chunk.chunk_id
                        per_chunk_payloads.append(chunk_graph)

                if not per_chunk_payloads:
                    continue

                graph_data = merge_chunk_extraction_payloads(per_chunk_payloads)
                n, e = self._persist_sec_graph_data(
                    primary_name=primary_name,
                    primary_ticker=ticker,
                    graph_data=graph_data,
                    accession_number=acc_num,
                    filing_date=filing_date_str,
                    form_type=effective_form,
                    section=section_label,
                    source_text=str(sec_text),
                    acceptance_datetime=acceptance_dt_str,
                    evidence_chunk_ids=[c.chunk_id for c in raw_chunks],
                )
                extracted_nodes.extend(n)
                extracted_edges.extend(e)

        if self.pg_conn:
            self._update_filing_queue(
                accession_number=acc_num,
                status="completed",
                node_count=len(extracted_nodes),
                edge_count=len(extracted_edges),
            )

        return {
            "status": "completed",
            "form_type": effective_form,
            "sec_graph_layer": target_layer,
            "accession_number": acc_num,
            "structured_record": structured_rec,
            "chunk_records": persisted_chunks,
            "nodes": len(extracted_nodes),
            "edges": len(extracted_edges),
        }

    def _persist_subsidiaries(
        self,
        parent_cik: str,
        parent_name: str,
        parent_ticker: str,
        subsidiaries: List[Dict[str, str]],
        accession_number: str,
        filing_date: str,
        acceptance_datetime: Optional[str] = None,
        form_type: str = SECFormType.FORM_10K.value,
        section: str = "Exhibit 21 - Subsidiaries",
    ) -> Tuple[List[str], List[Dict[str, Any]]]:
        """Persist Exhibit 21 subsidiaries to PostgreSQL sec_subsidiaries and Memgraph."""
        from retrieval.temporal import actionable_session

        canonical_form = normalize_form_type(form_type, default=SECFormType.FORM_10K.value)

        nodes = []
        edges = []
        session_date, known_at_utc, known_at_imputed = actionable_session(
            acceptance_datetime,
            fallback_doc_date=filing_date or None,
        )
        valid_from_iso = session_date.isoformat() if session_date else None
        known_at_iso = known_at_utc.isoformat() if known_at_utc else None

        if self.pg_conn and parent_cik:
            cur = self.pg_conn.cursor()
            try:
                records = [
                    (
                        parent_cik,
                        s.get("name", ""),
                        normalize_company_name(s.get("name", "")),
                        s.get("jurisdiction", "Unknown"),
                        accession_number,
                    )
                    for s in subsidiaries
                    if s.get("name")
                ]
                if records:
                    cur.executemany(
                        """
                        INSERT INTO sec_subsidiaries (parent_cik, subsidiary_name, normalized_name, jurisdiction, source_filing_acc)
                        VALUES (%s, %s, %s, %s, %s);
                        """,
                        records,
                    )
                    self.pg_conn.commit()
                    from ontology.guardrails import invalidate_subsidiary_registry_cache

                    invalidate_subsidiary_registry_cache()
            except Exception as e:
                logger.warning(f"Error saving subsidiaries to PostgreSQL: {e}")
            finally:
                cur.close()

        fiscal_year = int(filing_date[:4]) if filing_date and len(filing_date) >= 4 else datetime.utcnow().year
        from knowledge_graph.chunk_store import (
            DocumentChunkRecord,
            make_chunk_id,
            store_chunk_entity_links,
            store_document_chunks,
        )

        ex21_chunk_id = make_chunk_id(accession_number, section, 1)
        ex21_chunk_ids = [ex21_chunk_id]
        if self.pg_conn and subsidiaries:
            try:
                sub_summary = "\n".join(
                    f"{s.get('name', '').strip()} ({s.get('jurisdiction', 'Unknown')})"
                    for s in subsidiaries
                    if s.get("name")
                )
                if sub_summary:
                    store_document_chunks(
                        [
                            DocumentChunkRecord(
                                chunk_id=ex21_chunk_id,
                                doc_id=accession_number,
                                source_type="sec_filing",
                                cik=parent_cik or None,
                                section=section,
                                char_start=0,
                                char_end=len(sub_summary),
                                text=sub_summary,
                                valid_from=valid_from_iso,
                                known_at=known_at_iso,
                                form_type=canonical_form,
                            )
                        ],
                        conn=self.pg_conn,
                    )
                    sub_links = [(ex21_chunk_id, parent_name, valid_from_iso)] + [
                        (ex21_chunk_id, s["name"].strip(), valid_from_iso)
                        for s in subsidiaries
                        if s.get("name", "").strip()
                    ]
                    store_chunk_entity_links(sub_links, conn=self.pg_conn)
            except Exception as exc:
                logger.debug("Exhibit 21 chunk persistence skipped for %s: %s", accession_number, exc)

        # Durable-before-ephemeral write order (ADR-00036 Section 4.3 & Invariant #3)
        if self.pg_conn:
            from knowledge_graph.ledger import (
                KGEdgeLedgerRecord,
                KGNodeLedgerRecord,
                persist_kg_edges,
                persist_kg_nodes,
            )

            sub_ledger_nodes: List[KGNodeLedgerRecord] = [
                KGNodeLedgerRecord(
                    node_id=parent_name,
                    label="Company",
                    ticker=parent_ticker,
                    cik=parent_cik or None,
                    properties={"ticker": parent_ticker, "cik": parent_cik} if parent_cik else {"ticker": parent_ticker},
                )
            ]
            sub_ledger_edges: List[KGEdgeLedgerRecord] = []
            for sub in subsidiaries:
                sub_name = sub.get("name", "").strip()
                if not sub_name:
                    continue
                jur = sub.get("jurisdiction", "Unknown")
                sub_ledger_nodes.append(
                    KGNodeLedgerRecord(
                        node_id=sub_name,
                        label="Company",
                        properties={"jurisdiction": jur},
                    )
                )
                sub_ledger_edges.append(
                    KGEdgeLedgerRecord(
                        source_id=sub_name,
                        target_id=parent_name,
                        rel_type="SUBSIDIARY_OF",
                        input_group="corporate_ownership",
                        valid_from=valid_from_iso,
                        known_at=known_at_iso,
                        known_at_imputed=known_at_imputed,
                        last_affirmed_at=valid_from_iso,
                        is_current=True,
                        is_temporal_unanchored=(valid_from_iso is None),
                        evidence_chunk_ids=list(ex21_chunk_ids),
                        evidence_status="chunked",
                        source_type="sec_filing",
                        accession_number=accession_number,
                        form_type=canonical_form,
                        section=section,
                        fiscal_year=fiscal_year,
                        properties={"jurisdiction": jur},
                    )
                )
            persist_kg_nodes(sub_ledger_nodes, conn=self.pg_conn)
            persist_kg_edges(sub_ledger_edges, conn=self.pg_conn)

        with self.driver.session() as session:
            session.run(
                "MERGE (p:Company {id: $id}) SET p.ticker = $ticker",
                id=parent_name,
                ticker=parent_ticker,
            )
            nodes.append(parent_name)

            for sub in subsidiaries:
                sub_name = sub.get("name", "").strip()
                if not sub_name:
                    continue

                session.run(
                    "MERGE (s:Company {id: $id}) SET s.jurisdiction = $jurisdiction",
                    id=sub_name,
                    jurisdiction=sub.get("jurisdiction", "Unknown"),
                )
                nodes.append(sub_name)

                session.run(
                    """
                    MATCH (p:Company {id: $parent_id})
                    MATCH (s:Company {id: $sub_id})
                    MERGE (s)-[r:SUBSIDIARY_OF]->(p)
                    SET r.fiscal_year = $fiscal_year,
                        r.valid_from = coalesce(r.valid_from, $valid_from),
                        r.known_at = coalesce(r.known_at, $known_at),
                        r.known_at_imputed = coalesce(r.known_at_imputed, $known_at_imputed),
                        r.last_affirmed_at = $valid_from,
                        r.is_current = true,
                        r.source_type = 'sec_filing',
                        r.evidence_chunk_ids = $evidence_chunk_ids,
                        r.evidence_status = 'chunked',
                        r.is_temporal_unanchored = (coalesce(r.valid_from, $valid_from) IS NULL),
                        r.form_type = $form_type,
                        r.accession_number = $acc_num,
                        r.jurisdiction = $jurisdiction
                    """,
                    parent_id=parent_name,
                    sub_id=sub_name,
                    fiscal_year=fiscal_year,
                    valid_from=valid_from_iso,
                    known_at=known_at_iso,
                    known_at_imputed=known_at_imputed,
                    evidence_chunk_ids=ex21_chunk_ids,
                    form_type=canonical_form,
                    acc_num=accession_number,
                    jurisdiction=sub.get("jurisdiction", "Unknown"),
                )
                edges.append(
                    {
                        "source": sub_name,
                        "target": parent_name,
                        "type": "SUBSIDIARY_OF",
                        "evidence_chunk_ids": list(ex21_chunk_ids),
                    }
                )

        embed_nodes: List[Dict[str, Any]] = [
            {
                "id": parent_name,
                "type": "Company",
                "properties": {"ticker": parent_ticker, "cik": parent_cik},
            }
        ]
        for sub in subsidiaries:
            sub_name = sub.get("name", "").strip()
            if sub_name:
                embed_nodes.append(
                    {
                        "id": sub_name,
                        "type": "Company",
                        "properties": {"jurisdiction": sub.get("jurisdiction", "Unknown")},
                    }
                )
        embed_tag = "Exhibit21" if section == "Exhibit 21 - Subsidiaries" else "Exhibit8"
        self._emit_sec_node_embeddings(
            embed_nodes,
            source_hash=f"{accession_number}:{embed_tag}",
            valid_from=valid_from_iso,
            known_at=known_at_iso,
        )

        return nodes, edges

    def _emit_sec_node_embeddings(
        self,
        nodes: List[Dict[str, Any]],
        source_hash: str,
        valid_from: Optional[str] = None,
        known_at: Optional[str] = None,
    ) -> None:
        """Persist contextual pgvector embeddings for canonical SEC entities (ADR-00022 / ADR-00033)."""
        if not nodes:
            return
        deduped: Dict[str, Dict[str, Any]] = {}
        for node in nodes:
            nid = str(node.get("id", "")).strip()
            if not nid:
                continue
            existing = deduped.get(nid)
            if existing is None:
                deduped[nid] = {
                    "id": nid,
                    "type": node.get("type", "Company"),
                    "properties": dict(node.get("properties", {}) or {}),
                }
            else:
                merged_props = dict(existing.get("properties", {}) or {})
                merged_props.update(node.get("properties", {}) or {})
                existing["properties"] = merged_props

        if not deduped:
            return

        from embedding.embedder import InvalidEmbeddingError
        from knowledge_graph.embedding_store import store_node_embeddings

        try:
            try:
                store_node_embeddings(
                    list(deduped.values()),
                    source_hash=source_hash,
                    valid_from=valid_from,
                    known_at=known_at,
                )
            except TypeError:
                store_node_embeddings(list(deduped.values()), source_hash=source_hash)
        except InvalidEmbeddingError:
            raise
        except Exception as exc:
            logger.warning("Failed to store SEC node embeddings for %s: %s", source_hash, exc)

    def _persist_sec_graph_data(
        self,
        primary_name: str,
        primary_ticker: str,
        graph_data: Dict[str, Any],
        accession_number: str,
        filing_date: str,
        form_type: str,
        section: str,
        source_text: Optional[str] = None,
        acceptance_datetime: Optional[str] = None,
        evidence_chunk_ids: Optional[List[str]] = None,
    ) -> Tuple[List[str], List[Dict[str, Any]]]:
        """Link entities and persist structured relationships into Memgraph with temporal & chunk provenance (ADR-00035)."""
        from knowledge_graph.chunk_store import (
            DocumentChunkRecord,
            make_chunk_id,
            store_chunk_entity_links,
            store_document_chunks,
        )
        from retrieval.temporal import actionable_session

        nodes = graph_data.get("nodes", [])
        edges = graph_data.get("edges", [])

        if not nodes and not edges:
            return [], []

        fiscal_year = int(filing_date[:4]) if filing_date and len(filing_date) >= 4 else datetime.utcnow().year
        session_date, known_at_utc, known_at_imputed = actionable_session(
            acceptance_datetime,
            fallback_doc_date=filing_date or None,
        )
        valid_from_iso = session_date.isoformat() if session_date else None
        known_at_iso = known_at_utc.isoformat() if known_at_utc else None

        default_chunk_ids = sorted({str(c).strip() for c in (evidence_chunk_ids or []) if str(c).strip()})
        if not default_chunk_ids:
            default_chunk_ids = [make_chunk_id(accession_number, section, 1)]

        if self.pg_conn and source_text and source_text.strip() and not evidence_chunk_ids:
            try:
                store_document_chunks(
                    [
                        DocumentChunkRecord(
                            chunk_id=default_chunk_ids[0],
                            doc_id=accession_number,
                            source_type="sec_filing",
                            cik=None,
                            section=section,
                            char_start=0,
                            char_end=len(source_text.strip()),
                            text=source_text.strip(),
                            valid_from=valid_from_iso,
                            known_at=known_at_iso,
                            form_type=form_type,
                        )
                    ],
                    conn=self.pg_conn,
                )
            except Exception as exc:
                logger.debug("SEC chunk persistence skipped for %s:%s: %s", accession_number, section, exc)

        forbidden_prose_keys = {"raw_text", "full_text", "chunk_text", "evidence_text", "body_text"}
        from ontology.validation import validate_graph_payload

        linked_nodes: List[Dict[str, Any]] = []
        for node in nodes:
            raw_id = str(node.get("id", "")).strip()
            if not raw_id:
                continue
            raw_type = str(node.get("type", "Company")).strip()
            label = "".join(c for c in raw_type if c.isalnum())[:MAX_LABEL_LENGTH] or "Company"
            props = {
                k: v
                for k, v in dict(node.get("properties", {}) or {}).items()
                if k not in forbidden_prose_keys
            }
            resolved = self.linker.link_entity(name=raw_id, ticker=props.get("ticker"))
            canonical_id = resolved["company_name"] if resolved else raw_id
            if resolved and resolved.get("ticker"):
                props["ticker"] = resolved["ticker"]
            if resolved and resolved.get("cik"):
                props["cik"] = resolved["cik"]
            linked_nodes.append({"id": canonical_id, "type": label, "properties": props})

        linked_edges: List[Dict[str, Any]] = []
        for edge in edges:
            source_raw = str(edge.get("source", "")).strip()
            target_raw = str(edge.get("target", "")).strip()
            if not source_raw or not target_raw:
                continue
            res_s = self.linker.link_entity(name=source_raw)
            res_t = self.linker.link_entity(name=target_raw)
            source_id = res_s["company_name"] if res_s else source_raw
            target_id = res_t["company_name"] if res_t else target_raw
            raw_type = str(edge.get("type", "RELATED_TO")).strip().upper()
            rel_type = "".join(c for c in raw_type if c.isalnum() or c == "_")[:MAX_REL_TYPE_LENGTH] or "RELATED_TO"
            eprops = {
                k: v
                for k, v in dict(edge.get("properties", {}) or {}).items()
                if k not in forbidden_prose_keys
            }
            linked_edges.append({
                "source": source_id,
                "target": target_id,
                "type": rel_type,
                "properties": eprops,
            })

        gated = validate_graph_payload(
            {"nodes": linked_nodes, "edges": linked_edges},
            source_id=f"{accession_number}:{section}",
            strict=True,
            default_node_type="Company",
            source_text=source_text,
        )
        gated_nodes = gated["nodes"]
        gated_edges = gated["edges"]
        if not gated_nodes and not gated_edges:
            return [], []

        inserted_nodes = []
        inserted_edges = []

        if self.pg_conn:
            try:
                entity_links: List[Tuple[str, str, Optional[str]]] = []
                for cid in default_chunk_ids:
                    entity_links.append((cid, primary_name, valid_from_iso))
                    for node in gated_nodes:
                        entity_links.append((cid, node["id"], valid_from_iso))
                store_chunk_entity_links(entity_links, conn=self.pg_conn)
            except Exception as exc:
                logger.debug("chunk_entity_links persistence skipped for %s:%s: %s", accession_number, section, exc)

        # Pre-resolve cascade parameters and evidence links BEFORE durable & ephemeral writes (ADR-00036)
        from contagion.parameters import resolve_edge_cascade_parameters
        from knowledge_graph.ledger import (
            KGEdgeLedgerRecord,
            KGNodeLedgerRecord,
            persist_kg_edges,
            persist_kg_nodes,
        )

        prepared_edges: List[Dict[str, Any]] = []
        ledger_edges: List[KGEdgeLedgerRecord] = []

        for edge in gated_edges:
            source_id = edge["source"]
            target_id = edge["target"]
            rel_type = edge["type"]
            props = dict(edge.get("properties", {}) or {})
            resolved_params = resolve_edge_cascade_parameters({**edge, "properties": props, "rel_type": rel_type})
            props.update(resolved_params)

            edge_cids = list(props.get("evidence_chunk_ids") or [])
            if not edge_cids:
                edge_cids = list(default_chunk_ids)
            edge_cids = sorted({str(c).strip() for c in edge_cids if str(c).strip()})
            evidence_status = "chunked" if edge_cids else "legacy_unchunked"
            props["evidence_chunk_ids"] = edge_cids
            props["evidence_status"] = evidence_status

            input_group = str(props.get("input_group") or props.get("nature") or "default").strip() or "default"
            prepared_edges.append(
                {
                    "source_id": source_id,
                    "target_id": target_id,
                    "rel_type": rel_type,
                    "props": props,
                    "edge_cids": edge_cids,
                    "evidence_status": evidence_status,
                }
            )
            ledger_edges.append(
                KGEdgeLedgerRecord(
                    source_id=source_id,
                    target_id=target_id,
                    rel_type=rel_type,
                    input_group=input_group,
                    valid_from=valid_from_iso,
                    known_at=known_at_iso,
                    known_at_imputed=known_at_imputed,
                    last_affirmed_at=valid_from_iso,
                    is_current=True,
                    is_temporal_unanchored=(valid_from_iso is None),
                    status=str(props.get("status") or "ACTIVE_CURRENT"),
                    is_active=bool(props.get("is_active", True)),
                    share=props.get("share"),
                    buffer_days=props.get("buffer_days"),
                    param_provenance=props.get("param_provenance"),
                    evidence_chunk_ids=edge_cids,
                    evidence_status=evidence_status,
                    source_type="sec_filing",
                    source_hash=f"{accession_number}:{section}",
                    accession_number=accession_number,
                    form_type=form_type,
                    section=section,
                    fiscal_year=fiscal_year,
                    properties=props,
                )
            )

        # Durable-before-ephemeral write order (ADR-00036 Section 4.3 & Invariant #3):
        # Commit canonical nodes & edges to PostgreSQL kg_nodes/kg_edges strictly BEFORE Memgraph projection.
        if self.pg_conn is not None:
            ledger_nodes: List[KGNodeLedgerRecord] = [
                KGNodeLedgerRecord(
                    node_id=primary_name,
                    label="Company",
                    ticker=primary_ticker,
                    properties={"ticker": primary_ticker},
                )
            ]
            for node in gated_nodes:
                nprops = dict(node.get("properties", {}) or {})
                nlabel = "".join(c for c in node.get("type", "Company") if c.isalnum())[:MAX_LABEL_LENGTH] or "Company"
                ledger_nodes.append(
                    KGNodeLedgerRecord(
                        node_id=node["id"],
                        label=nlabel,
                        ticker=nprops.get("ticker"),
                        cik=nprops.get("cik"),
                        properties=nprops,
                    )
                )
            persist_kg_nodes(ledger_nodes, conn=self.pg_conn)
            persist_kg_edges(ledger_edges, conn=self.pg_conn)

        with self.driver.session() as session:
            session.run(
                "MERGE (p:Company {id: $id}) SET p.ticker = $ticker",
                id=primary_name,
                ticker=primary_ticker,
            )
            inserted_nodes.append(primary_name)

            for node in gated_nodes:
                canonical_id = node["id"]
                label = "".join(c for c in node.get("type", "Company") if c.isalnum())[:MAX_LABEL_LENGTH] or "Company"
                props = node.get("properties", {}) or {}
                query = f"MERGE (n:{label} {{id: $id}}) SET n += $props"
                session.run(query, id=canonical_id, props=props)
                inserted_nodes.append(canonical_id)

            for item in prepared_edges:
                source_id = item["source_id"]
                target_id = item["target_id"]
                rel_type = item["rel_type"]
                props = item["props"]
                edge_cids = item["edge_cids"]
                evidence_status = item["evidence_status"]

                query = f"""
                MATCH (s {{id: $source}})
                MATCH (t {{id: $target}})
                MERGE (s)-[r:{rel_type}]->(t)
                SET r += $props,
                    r.fiscal_year = $fiscal_year,
                    r.valid_from = coalesce(r.valid_from, $valid_from),
                    r.known_at = coalesce(r.known_at, $known_at),
                    r.known_at_imputed = coalesce(r.known_at_imputed, $known_at_imputed),
                    r.last_affirmed_at = $valid_from,
                    r.is_current = true,
                    r.source_type = 'sec_filing',
                    r.evidence_chunk_ids = $evidence_chunk_ids,
                    r.evidence_status = $evidence_status,
                    r.is_temporal_unanchored = (coalesce(r.valid_from, $valid_from) IS NULL),
                    r.form_type = $form_type,
                    r.section = $section,
                    r.accession_number = $acc_num
                """
                session.run(
                    query,
                    source=source_id,
                    target=target_id,
                    props=props,
                    fiscal_year=fiscal_year,
                    valid_from=valid_from_iso,
                    known_at=known_at_iso,
                    known_at_imputed=known_at_imputed,
                    evidence_chunk_ids=edge_cids,
                    evidence_status=evidence_status,
                    form_type=form_type,
                    section=section,
                    acc_num=accession_number,
                )
                inserted_edges.append(
                    {
                        "source": source_id,
                        "target": target_id,
                        "type": rel_type,
                        "evidence_chunk_ids": edge_cids,
                    }
                )

        embed_nodes: List[Dict[str, Any]] = [
            {
                "id": primary_name,
                "type": "Company",
                "properties": {"ticker": primary_ticker},
            },
            *gated_nodes,
        ]
        self._emit_sec_node_embeddings(
            embed_nodes,
            source_hash=f"{accession_number}:{section}",
            valid_from=valid_from_iso,
            known_at=known_at_iso,
        )

        return inserted_nodes, inserted_edges

    def terminate_sec_relationship(
        self,
        *,
        source_name: str,
        target_name: str,
        rel_type: str,
        form_type: str,
        accession_number: str,
        filing_date: str,
        acceptance_datetime: Optional[str] = None,
        terminated_on: Optional[str] = None,
        source_text: Optional[str] = None,
        rejection_queue: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Close an active relationship exclusively via explicit Form 8-K termination (ADR-00033).

        Enforces Invariants #7 & #8:
        - Only Form 8-K / 8-K/A disclosures may set `valid_to` (never 10-K/10-Q/news).
        - `valid_to` is always derived from `actionable_session(acceptance_datetime, filing_date)`,
          never from the underlying `terminated_on` event date (preventing backward leakage).
        - Counterparties are validated via `validate_graph_payload(strict=True, source_text=...)`.
        """
        if not is_termination_eligible_form(form_type):
            raise ValueError(
                f"ADR-00033 Invariant #8 violation: relationship termination requires Form 8-K/8-K/A, "
                f"got form_type={form_type!r}."
            )

        from ontology.validation import validate_graph_payload
        from retrieval.temporal import actionable_session

        res_s = self.linker.link_entity(name=source_name)
        res_t = self.linker.link_entity(name=target_name)
        source_id = res_s["company_name"] if res_s else str(source_name).strip()
        target_id = res_t["company_name"] if res_t else str(target_name).strip()
        clean_rel = (
            "".join(c for c in str(rel_type or "").strip().upper() if c.isalnum() or c == "_")[:MAX_REL_TYPE_LENGTH]
            or "SUPPLIES_TO"
        )

        gated = validate_graph_payload(
            {
                "nodes": [
                    {"id": source_id, "type": "Company", "properties": {}},
                    {"id": target_id, "type": "Company", "properties": {}},
                ],
                "edges": [
                    {"source": source_id, "target": target_id, "type": clean_rel, "properties": {}},
                ],
            },
            source_id=f"{accession_number}:8K_TERMINATION",
            rejection_queue=rejection_queue,
            strict=True,
            default_node_type="Company",
            source_text=source_text,
        )
        if not gated.get("edges"):
            logger.warning(
                "Quarantined Form 8-K termination (%s -> %s [%s], acc=%s) via ontology gate.",
                source_name,
                target_name,
                clean_rel,
                accession_number,
            )
            return {
                "terminated": False,
                "reason": "quarantined_by_ontology_gate",
                "source": source_id,
                "target": target_id,
                "rel_type": clean_rel,
            }

        gated_edge = gated["edges"][0]
        src_canonical = gated_edge["source"]
        tgt_canonical = gated_edge["target"]
        rel_canonical = gated_edge["type"]

        valid_to_date, known_at_utc, known_at_imputed = actionable_session(
            acceptance_datetime,
            fallback_doc_date=filing_date or None,
        )
        if valid_to_date is None:
            raise ValueError(
                f"Cannot compute actionable valid_to for Form 8-K termination {accession_number}: "
                "both acceptance_datetime and filing_date are missing."
            )

        valid_to_iso = valid_to_date.isoformat()
        known_at_iso = known_at_utc.isoformat() if known_at_utc else None
        terminated_on_iso = str(terminated_on).strip()[:10] if terminated_on else None

        # Durable-before-ephemeral termination update (ADR-00036 Invariant #3)
        if self.pg_conn is not None:
            from knowledge_graph.ledger import terminate_kg_edge_in_ledger

            terminate_kg_edge_in_ledger(
                source_id=src_canonical,
                target_id=tgt_canonical,
                rel_type=rel_canonical,
                valid_to=valid_to_iso,
                terminated_on=terminated_on_iso,
                accession_number=accession_number,
                known_at=known_at_iso,
                known_at_imputed=known_at_imputed,
                conn=self.pg_conn,
            )

        with self.driver.session() as session:
            session.run(
                f"""
                MATCH (s {{id: $source}})-[r:{rel_canonical}]->(t {{id: $target}})
                WHERE r.valid_to IS NULL
                SET r.valid_to = $valid_to,
                    r.terminated_on = $terminated_on,
                    r.termination_accession = $acc_num,
                    r.termination_known_at = $known_at,
                    r.termination_known_at_imputed = $known_at_imputed,
                    r.status = 'TERMINATED',
                    r.is_current = false
                """,
                source=src_canonical,
                target=tgt_canonical,
                valid_to=valid_to_iso,
                terminated_on=terminated_on_iso,
                acc_num=accession_number,
                known_at=known_at_iso,
                known_at_imputed=known_at_imputed,
            )

        return {
            "terminated": True,
            "source": src_canonical,
            "target": tgt_canonical,
            "rel_type": rel_canonical,
            "valid_to": valid_to_iso,
            "terminated_on": terminated_on_iso,
            "termination_accession": accession_number,
            "known_at": known_at_iso,
            "known_at_imputed": known_at_imputed,
        }

    def _record_filing_queue(
        self,
        accession_number: str,
        cik: str,
        ticker: str,
        form_type: str,
        filing_date: str,
        report_date: str,
        items_present: List[str],
        status: str = "pending",
    ):
        if not self.pg_conn:
            return
        cur = self.pg_conn.cursor()
        try:
            cur.execute(
                """
                INSERT INTO sec_filings_queue (
                    accession_number, cik, ticker, form_type, filing_date, report_date,
                    items_present, status, created_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (accession_number) DO UPDATE SET
                    status = EXCLUDED.status;
                """,
                (
                    accession_number,
                    cik or None,
                    ticker or None,
                    form_type,
                    filing_date or None,
                    report_date or None,
                    json.dumps(items_present),
                    status,
                ),
            )
            self.pg_conn.commit()
        except Exception as e:
            logger.warning(f"Failed to record sec_filings_queue: {e}")
        finally:
            cur.close()

    def _update_filing_queue(
        self,
        accession_number: str,
        status: str,
        node_count: int,
        edge_count: int,
    ):
        if not self.pg_conn:
            return
        cur = self.pg_conn.cursor()
        try:
            cur.execute(
                """
                UPDATE sec_filings_queue
                SET status = %s,
                    extracted_nodes = %s,
                    extracted_edges = %s,
                    processed_at = now()
                WHERE accession_number = %s;
                """,
                (status, node_count, edge_count, accession_number),
            )
            self.pg_conn.commit()
        except Exception as e:
            logger.warning(f"Failed to update sec_filings_queue: {e}")
        finally:
            cur.close()


def run_sec_ingestion(
    tickers: List[str],
    sync_cik: bool = False,
    pg_conn=None,
    memgraph_driver=None,
    staging_root: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Run end-to-end SEC ingestion for provided tickers."""
    if sync_cik and pg_conn:
        sync_sec_companies_from_sec(
            pg_conn=pg_conn,
            sp500_tickers=tickers,
            staging_root=staging_root,
        )

    worker = EdgarWorker(pg_conn=pg_conn, memgraph_driver=memgraph_driver, staging_root=staging_root)
    results = {}
    for ticker in tickers:
        res = worker.process_company_10k(ticker)
        results[ticker] = res
    return results


def main():
    parser = argparse.ArgumentParser(description="SEC EDGAR Batch Ingestion & Harvesting CLI.")
    parser.add_argument(
        "--tickers",
        type=str,
        default="AAPL,MSFT,NVDA",
        help="Comma-separated tickers to process",
    )
    parser.add_argument(
        "--sync-cik",
        action="store_true",
        help="Sync master CIK company registry from staged Zone A manifest into PostgreSQL",
    )
    parser.add_argument(
        "--start-year",
        type=int,
        default=2018,
        help="Start fiscal year for historical harvesting (default: 2018)",
    )
    parser.add_argument(
        "--end-year",
        type=int,
        default=2025,
        help="End fiscal year for historical harvesting (default: 2025)",
    )
    args = parser.parse_args()

    tickers = [t.strip().upper() for t in args.tickers.split(",") if t.strip()]
    harvester = HistoricalSECHarvester()
    for t in tickers:
        logger.info(f"Harvesting historical trajectory for {t} ({args.start_year}-{args.end_year})...")
        summary = harvester.harvest_ticker_history(t, start_year=args.start_year, end_year=args.end_year)
        logger.info(f"Summary for {t}: {summary}")


if __name__ == "__main__":
    main()
