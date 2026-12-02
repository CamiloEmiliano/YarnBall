"""Unit & integration tests for Phase 2c-ii Corporate Actions, Spin-Offs, IPOs, M&A & Exhibit 2 (ADR-00050)."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from collectors.sec import RawSecExhibit, RawSecFiling, emit_filings_staging_drop
from ingestion.sec.canon import (
    SEC_EXHIBIT_CANON,
    SEC_FORM_CANON,
    SECFormStatus,
    SECFormType,
    SECGraphLayer,
    get_corporate_action_harvest_forms,
    get_default_harvest_forms,
    get_sec_provenance_confidence_map,
    is_termination_eligible_form,
    normalize_form_type,
)
from ingestion.sec.diode_reader import load_staged_sec_filings
from ingestion.sec.exhibit_filters import ZoneBSecFilingExtractor
from ingestion.sec.corporate_actions import (
    CorporateActionFamily,
    classify_corporate_action_form,
    classify_exhibit_2_attachment,
    extract_corporate_action_metadata,
    extract_corporate_action_sections,
    extract_exhibit_2_operational_clauses,
)
from ingestion.sec.harvester import EdgarWorker, HistoricalSECHarvester
from ontology.validation import PROVENANCE_CONFIDENCE_MAP
from universe.sp500 import SP500Constituent


def _make_attachment(doc_type: str, description: str, document: str, text: str) -> MagicMock:
    att = MagicMock()
    att.document_type = doc_type
    att.description = description
    att.document = document
    att.text.return_value = text
    return att


def test_canon_corporate_action_activation_aliases_and_invariant8() -> None:
    """All 8 corporate-action forms and Exhibit 2 are ACTIVE, opt-in only, and never close valid_to."""
    expected = ("10", "S-1", "F-1", "S-4", "F-4", "DEFM14A", "SC TO-T", "SC 14D-9")
    assert get_corporate_action_harvest_forms() == expected
    assert get_default_harvest_forms() == ("10-K", "10-K/A", "10-Q", "10-Q/A", "8-K", "8-K/A")

    for form_code in expected:
        assert is_termination_eligible_form(form_code) is False

    for ft in (
        SECFormType.FORM_10,
        SECFormType.FORM_S1,
        SECFormType.FORM_F1,
        SECFormType.FORM_S4,
        SECFormType.FORM_F4,
        SECFormType.FORM_DEFM14A,
        SECFormType.FORM_SC_TO_T,
        SECFormType.FORM_SC_14D9,
    ):
        spec = SEC_FORM_CANON[ft]
        assert spec.status == SECFormStatus.ACTIVE
        assert spec.default_batch_harvest is False
        assert spec.allow_contract_termination is False
        assert spec.graph_layer == SECGraphLayer.DOMAIN1_OPERATIONAL

    assert SEC_EXHIBIT_CANON["Exhibit 2"].status == SECFormStatus.ACTIVE
    assert normalize_form_type("10-12B") == "10"
    assert normalize_form_type("10-12B/A") == "10"
    assert normalize_form_type("10-12G/A") == "10"
    assert normalize_form_type("S-1/A") == "S-1"
    assert normalize_form_type("F-1/A") == "F-1"
    assert normalize_form_type("S-4/A") == "S-4"
    assert normalize_form_type("F-4/A") == "F-4"
    assert normalize_form_type("SCTO-T") == "SC TO-T"
    assert normalize_form_type("SC 14D-9/A") == "SC 14D-9"

    assert classify_corporate_action_form("S-1") == CorporateActionFamily.IPO
    assert classify_corporate_action_form("F-1") == CorporateActionFamily.IPO
    assert classify_corporate_action_form("10-12B") == CorporateActionFamily.SPIN_OFF
    assert classify_corporate_action_form("DEFM14A") == CorporateActionFamily.MERGER_PROXY
    assert classify_corporate_action_form("SC 14D-9") == CorporateActionFamily.TENDER_OFFER

    sec_map = get_sec_provenance_confidence_map()
    for key in (
        "SEC_FORM_10",
        "SEC_S1",
        "SEC_F1",
        "SEC_S4_F4",
        "SEC_DEFM14A",
        "SEC_TENDER_OFFER",
        "SEC_EXHIBIT_2",
    ):
        assert key in sec_map
        assert PROVENANCE_CONFIDENCE_MAP[key] == sec_map[key]


def test_exhibit_2_gate_and_operational_clause_windowing() -> None:
    """Exhibit 2 gate rejects non-operational schedules and bounds operational clauses <= 50k chars."""
    assert (
        classify_exhibit_2_attachment(
            "EX-2.1",
            "Agreement and Plan of Merger by and among Alpha Corp and Beta Inc.",
            "ex2_1.htm",
        )
        == "MERGER_PLAN"
    )
    assert (
        classify_exhibit_2_attachment(
            "EX-2.2",
            "Separation and Distribution Agreement for Spin-Off Manufacturing",
            "sep.htm",
        )
        == "SPINOFF_SEPARATION_PLAN"
    )
    assert (
        classify_exhibit_2_attachment(
            "EX-2.3",
            "Asset Purchase Agreement for Antitrust Divestiture Remedy Plants",
            "divest.htm",
        )
        == "DIVESTITURE_PLAN"
    )

    # Non-operational Exhibit 2 attachments & non-Exhibit-2 types must be rejected
    assert classify_exhibit_2_attachment("EX-2.1", "Voting Agreement and Proxy", "vote.htm") is None
    assert classify_exhibit_2_attachment("EX-2.2", "Escrow Agreement", "escrow.htm") is None
    assert classify_exhibit_2_attachment("EX-2.3", "Lock-Up Agreement", "lockup.htm") is None
    assert classify_exhibit_2_attachment("EX-2.4", "Tax Matters Agreement", "tax.htm") is None
    assert classify_exhibit_2_attachment("EX-2.5", "Employee Matters Agreement", "emp.htm") is None
    assert classify_exhibit_2_attachment("EX-21", "List of Subsidiaries", "ex21.htm") is None
    assert classify_exhibit_2_attachment("EX-2.1", "Plan of Merger", "diagram.png") is None

    # Operational clause windowing strips boilerplate reps/warranties while keeping structural clauses
    raw_ex2 = (
        "AGREEMENT AND PLAN OF MERGER\n\n"
        "This Agreement and Plan of Merger dated as of May 1, 2025 is entered into by and among "
        "Alpha Semi Corp. and Beta Foundry Inc.\n\n"
        "ARTICLE I DEFINITIONS\n\n"
        + ("'Affiliate' means any Person that directly or indirectly controls a Party.\n" * 80)
        + "\nARTICLE III REPRESENTATIONS AND WARRANTIES\n\n"
        + ("Each Party represents that it is duly organized and validly existing.\n" * 80)
        + "\nSECTION 6.4 ANTITRUST REMEDIES AND DIVESTITURES\n\n"
        "To obtain FTC and DOJ HSR clearance, Buyer shall execute a divestiture of the Austin wafer fab "
        "facility and maintain transition services (TSA) for 18 months.\n\n"
        "SECTION 8.1 OUTSIDE DATE AND TERMINATION FEE\n\n"
        "The Outside Date is December 31, 2025, with a regulatory termination fee of $450 million.\n\n"
        "IN WITNESS WHEREOF, the parties have executed this Agreement.\n"
        "Signed: CEO of Alpha Semi Corp."
    )
    windowed = extract_exhibit_2_operational_clauses(raw_ex2, max_chars=50_000)
    assert len(windowed) <= 50_000
    assert "Alpha Semi Corp." in windowed
    assert "divestiture of the Austin wafer fab" in windowed
    assert "Outside Date is December 31, 2025" in windowed
    assert "duly organized and validly existing" not in windowed
    assert "IN WITNESS WHEREOF" not in windowed


def test_corporate_action_section_slicer_rule306_and_metadata() -> None:
    """Prospectus/proxy slicing drops underwriting/tax bloat, applies Rule 306 to F-1, and stays non-leaking."""
    s1_raw = (
        "PROSPECTUS SUMMARY\n"
        "ChipMaker Corp depends on TSMC as its sole-source 3nm wafer foundry in Taiwan.\n\n"
        "RISK FACTORS\n"
        "Loss of TSMC wafer capacity would halt shipments for two quarters.\n\n"
        "UNDERWRITING\n"
        "The underwriters have an over-allotment option at the public offering price.\n\n"
        "MATERIAL U.S. FEDERAL INCOME TAX CONSEQUENCES\n"
        "General discussion of tax basis and backup withholding rules.\n"
    )
    sliced_s1 = extract_corporate_action_sections(s1_raw, "S-1")
    assert "business_overview" in sliced_s1
    assert "TSMC" in sliced_s1["business_overview"]
    assert "risk_factors" in sliced_s1
    assert "over-allotment" not in " ".join(sliced_s1.values())
    assert "backup withholding" not in " ".join(sliced_s1.values())

    # Foreign F-1 applies Rule 306 filter to drop non-English paragraphs
    f1_raw = (
        "OUR BUSINESS\n"
        "EuroChip AG supplies silicon carbide substrates to automotive OEMs.\n\n"
        "本公司是一家领先的半导体制造企业，向全球客户提供晶圆代工服务与封装测试解决方案。\n"
    )
    sliced_f1 = extract_corporate_action_sections(f1_raw, "F-1")
    assert "business_overview" in sliced_f1
    assert "EuroChip AG" in sliced_f1["business_overview"]
    assert "本公司是一家领先的" not in sliced_f1["business_overview"]

    # After-close acceptance_datetime rolls valid_from forward via actionable_session;
    # stated_target_close_date stays strictly informational.
    defm14a_text = (
        "SUMMARY OF THE MERGER\n"
        "The merger is expected to close on September 15, 2025 subject to FTC HSR review and "
        "divestiture of the Tulsa refinery terminal.\n"
    )
    meta = extract_corporate_action_metadata(
        defm14a_text,
        "DEFM14A",
        filing_date="2025-04-10",
        acceptance_datetime="2025-04-10T17:15:00-04:00",
    )
    assert meta.form_type == "DEFM14A"
    assert meta.action_family == "MERGER_PROXY"
    assert meta.filing_stage == "DEFINITIVE_PROXY"
    assert meta.valid_from == date(2025, 4, 11).isoformat()
    assert meta.mentions_antitrust_divestiture is True
    assert meta.mentions_tsa is False
    assert meta.stated_target_close_date == "2025-09-15"


def test_edgar_client_corporate_action_bundles_and_exhibit2_opt_in(tmp_path: Path) -> None:
    """ZoneBSecFilingExtractor extracts staged Exhibit 2 plans, Form 10 Ex.99.1+TSA, and S-1 subsidiaries."""
    client = ZoneBSecFilingExtractor()

    raw_form10 = RawSecFiling(
        accession_number="0001000001-25-000010",
        cik="0001000001",
        ticker="SPIN",
        company_name="SpinCo Corp.",
        form_type="10-12B",
        filing_date=date(2025, 3, 1),
        accepted_at_utc=datetime(2025, 3, 3, 15, 0, 0, tzinfo=timezone.utc),
        items=(),
        headline=None,
        full_text="Registration Statement on Form 10.",
        raw_sections={"body": "Registration Statement on Form 10."},
        exhibits=(
            RawSecExhibit(
                "EX-99.1",
                "Information Statement",
                "ex99_1.htm",
                "THE SEPARATION AND DISTRIBUTION\n"
                "SpinCo will receive Transition Services Agreement (TSA) IT and plant support from ParentCo "
                "for 24 months with expected distribution date April 1, 2025.",
            ),
            RawSecExhibit(
                "EX-10.1",
                "Transition Services Agreement with ParentCo",
                "tsa.htm",
                "THIS TRANSITION SERVICES AGREEMENT between ParentCo and SpinCo covers shared plant utilities.",
            ),
        ),
        source_url=None,
    )
    raw_s1 = RawSecFiling(
        accession_number="0002000002-25-000001",
        cik="0002000002",
        ticker="NEWC",
        company_name="NewCo Inc.",
        form_type="S-1",
        filing_date=date(2025, 5, 12),
        accepted_at_utc=datetime(2025, 5, 12, 13, 0, 0, tzinfo=timezone.utc),
        items=(),
        headline=None,
        full_text="OUR BUSINESS\nNewCo designs advanced networking ASICs.",
        raw_sections={"body": "OUR BUSINESS\nNewCo designs advanced networking ASICs."},
        exhibits=(
            RawSecExhibit(
                "EX-21.1",
                "Subsidiaries of the Registrant",
                "ex21.htm",
                "Name of Subsidiary\tJurisdiction\nNewCo Taiwan Ltd.\tTaiwan\nNewCo Fab LLC\tDelaware\n",
            ),
        ),
        source_url=None,
    )
    raw_8k = RawSecFiling(
        accession_number="0003000003-25-000088",
        cik="0003000003",
        ticker="ACME",
        company_name="Acme Corp.",
        form_type="8-K",
        filing_date=date(2025, 6, 2),
        accepted_at_utc=datetime(2025, 6, 2, 16, 0, 0, tzinfo=timezone.utc),
        items=("Item 1.01",),
        headline=None,
        full_text="Item 1.01 Entry into a Material Definitive Agreement.",
        raw_sections={"body": "Item 1.01 Entry into a Material Definitive Agreement."},
        exhibits=(
            RawSecExhibit(
                "EX-2.1",
                "Agreement and Plan of Merger",
                "ex2_1.htm",
                "AGREEMENT AND PLAN OF MERGER\n\nBuyer and Target agree to divest the Toledo plant for FTC clearance.",
            ),
        ),
        source_url=None,
    )

    drop_root = tmp_path / "phase2c_ca"
    manifest_path, _ = emit_filings_staging_drop(
        drop_root,
        (raw_form10, raw_s1, raw_8k),
        batch_id="phase2c-ca",
        created_at_utc=datetime(2025, 6, 2, 16, 5, 0, tzinfo=timezone.utc),
    )
    form10, s1, f8k = load_staged_sec_filings(manifest_path)

    bundle10 = client.extract_corporate_action_bundle(form10, include_exhibit_10=True)
    assert bundle10["form"] == "10"
    assert "spinoff_tsa_overview" in bundle10["sections"]
    assert bundle10["metadata"]["action_family"] == "SPIN_OFF"
    assert bundle10["metadata"]["mentions_tsa"] is True
    assert bundle10["metadata"]["stated_target_close_date"] == "2025-04-01"
    assert len(bundle10["exhibit_10_contracts"]) == 1

    bundle_s1 = client.extract_corporate_action_bundle(s1)
    assert bundle_s1["form"] == "S-1"
    assert len(bundle_s1["subsidiaries"]) == 2
    assert bundle_s1["subsidiaries"][0]["name"] == "NewCo Taiwan Ltd."

    default_8k = client.extract_8k_record(f8k)
    assert "exhibit_2_plans" not in default_8k
    opt_in_8k = client.extract_8k_record(f8k, include_exhibit_2=True)
    assert len(opt_in_8k["exhibit_2_plans"]) == 1
    assert opt_in_8k["exhibit_2_plans"][0]["matched_category"] == "MERGER_PLAN"


def test_harvester_and_worker_corporate_action_opt_in_and_no_valid_to(tmp_path: Path) -> None:
    """Harvester stages opt-in under CORPORATE_ACTIONS/ and Worker persists without closing valid_to."""
    mock_client = MagicMock()
    s4_filing = MagicMock()
    s4_filing.form = "S-4"
    s4_filing.cik = "0000999001"
    s4_filing.company = "Alpha Merger Corp."
    s4_filing.accession_number = "0000999001-25-000444"
    s4_filing.filing_date = "2025-07-10"
    s4_filing.acceptance_datetime = "2025-07-10T11:00:00-04:00"
    s4_filing.report_date = "2025-07-10"
    s4_filing.text.return_value = (
        "SUMMARY OF THE MERGER\n"
        "Alpha Merger Corp. supplies silicon wafers to Beta Systems Inc. "
        "The merger is expected to close on December 15, 2025 subject to DOJ antitrust divestiture.\n"
    )
    s4_filing.attachments = [
        _make_attachment(
            "EX-2.1",
            "Agreement and Plan of Merger",
            "ex2.htm",
            "AGREEMENT AND PLAN OF MERGER\n\nAlpha Merger Corp. and Beta Systems Inc. agree on antitrust divestiture.",
        )
    ]

    # Delegate extraction to real ZoneBSecFilingExtractor bundle logic while mocking transport
    real_client = ZoneBSecFilingExtractor()
    mock_client.fetch_corporate_action_filings.return_value = [s4_filing]
    mock_client.extract_corporate_action_bundle.side_effect = real_client.extract_corporate_action_bundle
    mock_client.fetch_latest_10k.return_value = None
    mock_client.fetch_10k_filings.return_value = []
    mock_client.fetch_10q_filings.return_value = []
    mock_client.fetch_recent_8k.return_value = []

    harvester = HistoricalSECHarvester(client=mock_client, output_dir=tmp_path, rate_limit_delay_sec=0.0)
    constituent = SP500Constituent(
        ticker="ALPH",
        cik="0000999001",
        company_name="Alpha Merger Corp.",
        gics_sector="Information Technology",
        gics_sub_industry="Semiconductors",
    )

    # Default harvest_company_year must NOT invoke corporate-action fetching
    harvester.harvest_company_year(constituent, year=2025)
    mock_client.fetch_corporate_action_filings.assert_not_called()

    # Explicit opt-in stages cleanly under CORPORATE_ACTIONS/{TICKER}/{YEAR}/
    ca_stats = harvester.harvest_corporate_actions_year("ALPH", 2025, forms=["S-4"])
    assert ca_stats["filings_count"] == 1
    assert ca_stats["exhibit_2_count"] == 1
    staged_dir = tmp_path / "CORPORATE_ACTIONS" / "ALPH" / "2025" / "S4_0000999001-25-000444"
    assert (staged_dir / "metadata.json").exists()
    assert (staged_dir / "corporate_action_metadata.json").exists()
    assert (staged_dir / "exhibit_2_plans.json").exists()

    # Worker ingestion preserves form_type, DOMAIN1_OPERATIONAL, and NEVER calls terminate_sec_relationship
    worker = EdgarWorker(pg_conn=None, memgraph_driver=MagicMock())
    worker.client = mock_client
    worker.linker = MagicMock()
    worker.linker.link_entity.return_value = {
        "cik": "0000999001",
        "company_name": "Alpha Merger Corp.",
        "ticker": "ALPH",
    }

    captured_calls: list[dict] = []

    def _fake_persist(**kwargs):
        captured_calls.append(kwargs)
        return (["0000999001", "0000999002"], kwargs["graph_data"]["edges"])

    with (
        patch(
            "ingestion.sec.harvester.extract_sec_relationships",
            return_value={
                "nodes": [{"id": "Beta Systems Inc.", "label": "Company"}],
                "edges": [
                    {
                        "source": "Alpha Merger Corp.",
                        "target": "Beta Systems Inc.",
                        "type": "SUPPLIES_TO",
                        "properties": {},
                    }
                ],
            },
        ),
        patch.object(worker, "_persist_sec_graph_data", side_effect=_fake_persist),
        patch.object(worker, "terminate_sec_relationship") as mock_terminate,
    ):
        res = worker.process_corporate_action("ALPH", form_type="S-4", year=2025, gics_sector="Information Technology")

    assert res["status"] == "completed"
    assert res["form_type"] == "S-4"
    assert res["metadata"]["stated_target_close_date"] == "2025-12-15"
    mock_terminate.assert_not_called()
    assert len(captured_calls) == 2  # merger_summary_remedies + Exhibit 2 plan
    for call_kwargs in captured_calls:
        assert call_kwargs["form_type"] == "S-4"
        for edge in call_kwargs["graph_data"]["edges"]:
            assert edge["properties"]["sec_graph_layer"] == "DOMAIN1_OPERATIONAL"
            assert "valid_to" not in edge["properties"]
