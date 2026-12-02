"""Unit & integration tests for Phase 2d Governance, Raw Materials & Distress/Delisting (ADR-00051)."""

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
    get_default_harvest_forms,
    get_forms_by_status,
    get_governance_distress_harvest_forms,
    get_sec_provenance_confidence_map,
    is_termination_eligible_form,
    normalize_form_type,
)
from ingestion.sec.diode_reader import load_staged_sec_filings
from ingestion.sec.exhibit_filters import ZoneBSecFilingExtractor
from ingestion.sec.governance_distress import (
    LateFilingDistressCategory,
    classify_exhibit_95_attachment,
    classify_exhibit_96_attachment,
    extract_def14a_governance_sections,
    extract_exhibit_96_operational_clauses,
    extract_form_sd_summary,
    parse_exhibit_95_mine_safety,
    parse_form_25_delisting,
    parse_nt_late_filing,
)
from ingestion.sec.harvester import EdgarWorker, HistoricalSECHarvester
from knowledge_graph.ablation import filter_snapshot_by_forms_and_layer
from ontology.validation import PROVENANCE_CONFIDENCE_MAP
from universe.sp500 import SP500Constituent


def _make_attachment(doc_type: str, description: str, document: str, text: str) -> MagicMock:
    att = MagicMock()
    att.document_type = doc_type
    att.description = description
    att.document = document
    att.text.return_value = text
    return att


def test_canon_phase2d_completion_aliases_and_invariant8() -> None:
    """All 5 Phase 2d forms & 2 exhibits are ACTIVE, 0 PLANNED remain, and Invariant #8 holds."""
    expected = ("DEF 14A", "SD", "NT 10-K", "NT 10-Q", "25")
    assert get_governance_distress_harvest_forms() == expected
    assert get_forms_by_status(SECFormStatus.PLANNED) == ()
    assert get_default_harvest_forms() == ("10-K", "10-K/A", "10-Q", "10-Q/A", "8-K", "8-K/A")

    for form_code in expected:
        assert is_termination_eligible_form(form_code) is False

    assert SEC_FORM_CANON[SECFormType.FORM_DEF14A].graph_layer == SECGraphLayer.GOVERNANCE_INTERLOCK
    for ft in (
        SECFormType.FORM_SD,
        SECFormType.FORM_NT_10K,
        SECFormType.FORM_NT_10Q,
        SECFormType.FORM_25,
    ):
        spec = SEC_FORM_CANON[ft]
        assert spec.status == SECFormStatus.ACTIVE
        assert spec.default_batch_harvest is False
        assert spec.allow_contract_termination is False
        assert spec.graph_layer == SECGraphLayer.DOMAIN1_OPERATIONAL

    assert SEC_EXHIBIT_CANON["Exhibit 95"].status == SECFormStatus.ACTIVE
    assert SEC_EXHIBIT_CANON["Exhibit 96"].status == SECFormStatus.ACTIVE

    assert normalize_form_type("DEF 14A/A") == "DEF 14A"
    assert normalize_form_type("DEF14A/A") == "DEF 14A"
    assert normalize_form_type("SD/A") == "SD"
    assert normalize_form_type("NT 10-K/A") == "NT 10-K"
    assert normalize_form_type("NT10-Q/A") == "NT 10-Q"
    assert normalize_form_type("25-NSE") == "25"
    assert normalize_form_type("25/A") == "25"

    sec_map = get_sec_provenance_confidence_map()
    for key in (
        "SEC_DEF14A",
        "SEC_FORM_SD",
        "SEC_NT_FILING",
        "SEC_FORM_25",
        "SEC_EXHIBIT_95",
        "SEC_EXHIBIT_96",
    ):
        assert key in sec_map
        assert PROVENANCE_CONFIDENCE_MAP[key] == sec_map[key]


def test_def14a_slicer_and_governance_interlock_layer_firewall(tmp_path: Path) -> None:
    """DEF 14A strips executive pay bloat and is walled off in GOVERNANCE_INTERLOCK by ablation slicing."""
    proxy_text = (
        "BOARD OF DIRECTORS\n"
        "Jane Doe has served on the board of Alpha Corp. and sits on the board of Beta Semi Inc.\n\n"
        "COMPENSATION DISCUSSION AND ANALYSIS\n"
        "CEO Pay Ratio was 245 to 1 with Summary Compensation Table base salary of $1,500,000.\n\n"
        "CERTAIN RELATIONSHIPS AND RELATED PERSON TRANSACTIONS\n"
        "Item 404: Alpha Corp. leased a warehouse from Gamma Logistics LLC, an entity controlled by director Smith.\n\n"
        "ADVISORY VOTE ON EXECUTIVE COMPENSATION\n"
        "The Board recommends a vote FOR Say-on-Pay.\n"
    )
    sliced = extract_def14a_governance_sections(proxy_text, max_chars=50_000)
    assert "board_interlocks" in sliced
    assert "Beta Semi Inc." in sliced["board_interlocks"]
    assert "related_party_transactions" in sliced
    assert "Gamma Logistics LLC" in sliced["related_party_transactions"]
    combined = " ".join(sliced.values())
    assert "CEO Pay Ratio" not in combined
    assert "Say-on-Pay" not in combined

    # Worker stamps GOVERNANCE_INTERLOCK on chunks & edges from staged DEF 14A drop; layered slicing excludes them
    raw_def14a = RawSecFiling(
        accession_number="0000111222-25-000144",
        cik="0000111222",
        ticker="ALPH",
        company_name="Alpha Corp.",
        form_type="DEF 14A",
        filing_date=date(2025, 4, 1),
        accepted_at_utc=datetime(2025, 4, 1, 14, 0, 0, tzinfo=timezone.utc),
        items=(),
        headline=None,
        full_text=proxy_text,
        raw_sections={"body": proxy_text},
        exhibits=(),
        source_url=None,
    )
    def14a_manifest, _ = emit_filings_staging_drop(
        tmp_path / "phase2d_def14a",
        (raw_def14a,),
        batch_id="phase2d-def14a",
        created_at_utc=datetime(2025, 4, 1, 14, 5, 0, tzinfo=timezone.utc),
    )
    def14a_filing = load_staged_sec_filings(def14a_manifest)[0]
    mock_client = MagicMock()

    real_client = ZoneBSecFilingExtractor()
    mock_client.fetch_governance_distress_filings.return_value = [def14a_filing]
    mock_client.extract_governance_distress_bundle.side_effect = real_client.extract_governance_distress_bundle

    worker = EdgarWorker(pg_conn=None, memgraph_driver=MagicMock())
    worker.client = mock_client
    worker.linker = MagicMock()
    worker.linker.link_entity.return_value = {
        "cik": "0000111222",
        "company_name": "Alpha Corp.",
        "ticker": "ALPH",
    }

    captured_calls: list[dict] = []

    def _fake_persist(**kwargs):
        captured_calls.append(kwargs)
        return (["0000111222", "0000333444"], kwargs["graph_data"]["edges"])

    with (
        patch(
            "ingestion.sec.harvester.extract_sec_relationships",
            return_value={
                "nodes": [{"id": "Beta Semi Inc.", "label": "Company"}],
                "edges": [
                    {
                        "source": "Alpha Corp.",
                        "target": "Beta Semi Inc.",
                        "type": "RELATED_TO",
                        "properties": {},
                    }
                ],
            },
        ),
        patch.object(worker, "_persist_sec_graph_data", side_effect=_fake_persist),
        patch.object(worker, "terminate_sec_relationship") as mock_terminate,
    ):
        res = worker.process_governance_distress("ALPH", form_type="DEF 14A", year=2025)

    assert res["status"] == "completed"
    assert res["sec_graph_layer"] == "GOVERNANCE_INTERLOCK"
    mock_terminate.assert_not_called()
    assert len(res["chunk_records"]) >= 2
    for crec in res["chunk_records"]:
        assert crec["sec_graph_layer"] == "GOVERNANCE_INTERLOCK"
    for call_kwargs in captured_calls:
        for edge in call_kwargs["graph_data"]["edges"]:
            assert edge["properties"]["sec_graph_layer"] == "GOVERNANCE_INTERLOCK"

    # Layered Domain-1 ablation slice must exclude GOVERNANCE_INTERLOCK edges and chunks
    snapshot_edges = [
        {
            "source_id": "Alpha Corp.",
            "target_id": "Beta Semi Inc.",
            "rel_type": "RELATED_TO",
            "form_type": "DEF 14A",
            "sec_graph_layer": "GOVERNANCE_INTERLOCK",
            "valid_from": "2025-04-01",
            "properties": {"form_type": "DEF 14A", "sec_graph_layer": "GOVERNANCE_INTERLOCK"},
        },
        {
            "source_id": "Alpha Corp.",
            "target_id": "ChipFab Ltd.",
            "rel_type": "SUPPLIES_TO",
            "form_type": "10-K",
            "sec_graph_layer": "DOMAIN1_OPERATIONAL",
            "valid_from": "2025-02-01",
            "properties": {"form_type": "10-K", "sec_graph_layer": "DOMAIN1_OPERATIONAL"},
        },
    ]
    _, layered_edges, layered_chunks = filter_snapshot_by_forms_and_layer(
        nodes=[],
        edges=snapshot_edges,
        chunks=res["chunk_records"],
        allowed_forms=["10-K", "DEF 14A"],
        graph_isolation="layered",
        as_of=date(2025, 5, 1),
    )
    assert len(layered_edges) == 1
    assert layered_edges[0]["target_id"] == "ChipFab Ltd."
    assert layered_chunks == []


def test_raw_materials_form_sd_exhibit_95_and_exhibit_96(tmp_path: Path) -> None:
    """Form SD summary, Exhibit 95 mine-safety counts, and Exhibit 96 clause windowing stay bounded."""
    sd_text = (
        "CONFLICT MINERALS DISCLOSURE\n"
        "Products contain tin, tantalum, tungsten, and gold (3TG) sourced from mines in the "
        "Democratic Republic of the Congo, Rwanda, and Indonesia.\n\n"
        "CONFLICT MINERALS REPORT (Exhibit 1.01)\n"
        "We identified 245 eligible smelters and refiners.\n"
        + "\n".join(f"CID{i:06d} Smelter Facility #{i} Tin China" for i in range(1, 25))
    )
    sd_summary = extract_form_sd_summary(
        sd_text,
        filing_date="2025-05-30",
        acceptance_datetime="2025-05-30T11:00:00-04:00",
    )
    assert sd_summary.minerals_3tg == ("tin", "tantalum", "tungsten", "gold")
    assert "Democratic Republic of the Congo" in sd_summary.sourcing_countries
    assert "Rwanda" in sd_summary.sourcing_countries
    assert sd_summary.smelter_count_estimate >= 245
    assert sd_summary.has_conflict_minerals_report is True
    assert sd_summary.valid_from == "2025-05-30"
    assert len(sd_summary.summary_text) <= 50_000

    # Exhibit 95 gate & deterministic mine-safety parser
    assert classify_exhibit_95_attachment("EX-95", "Mine Safety Disclosures", "ex95.htm") == "MINE_SAFETY_DISCLOSURE"
    assert classify_exhibit_95_attachment("EX-95.1", "Mine Safety", "ex95.png") is None
    ex95_text = (
        "Mine or Operating Name | Sec 104 S&S | Sec 104(b) | Sec 104(d) | Sec 107(a) | Fatalities | Assessments\n"
        "Copper Ridge Mine | 12 | 1 | 2 | 1 | 0 | $84,500\n"
        "Silver Creek Pit | 3 | 0 | 0 | 0 | 0 | $4,200\n"
    )
    records = parse_exhibit_95_mine_safety(ex95_text)
    assert len(records) == 2
    assert records[0].facility_name == "Copper Ridge Mine"
    assert records[0].section_104_ss_violations == 12
    assert records[0].section_107a_imminent_danger_orders == 1
    assert records[0].has_imminent_danger_or_closure is True
    assert records[0].proposed_assessments_usd == 84_500.0
    assert records[1].has_imminent_danger_or_closure is False

    # Exhibit 96 gate & clause windowing (drops drill-hole appendix)
    assert classify_exhibit_96_attachment("EX-96.1", "Mining Technical Report Summary", "ex96.htm") == "MINING_TECHNICAL_SUMMARY"
    ex96_text = (
        "TECHNICAL REPORT SUMMARY - ATACAMA LITHIUM PROJECT\n\n"
        "Located in Region II, Chile, operated by LithiumCo.\n\n"
        "SECTION 12 DRILL-HOLE COLLAR AND ASSAY APPENDIX\n\n"
        + ("Hole DH-001 Northing 7400000 Easting 520000 Assay 0.14% Li.\n" * 60)
        + "\nSECTION 15 MINERAL RESERVES AND PROCESSING PLANT\n\n"
        "Proven and probable mineral reserves support a 22-year mine life with a 40,000 tpa processing plant "
        "linked by dedicated rail and port haulage infrastructure.\n"
    )
    windowed_ex96 = extract_exhibit_96_operational_clauses(ex96_text, max_chars=50_000)
    assert len(windowed_ex96) <= 50_000
    assert "Proven and probable mineral reserves" in windowed_ex96
    assert "Hole DH-001" not in windowed_ex96

    # Client opt-in hooks on staged 10-K envelope drop
    client = ZoneBSecFilingExtractor()
    raw_10k = RawSecFiling(
        accession_number="0000555666-25-000010",
        cik="0000555666",
        ticker="LTHM",
        company_name="LithiumCo",
        form_type="10-K",
        filing_date=date(2025, 2, 20),
        accepted_at_utc=datetime(2025, 2, 20, 14, 30, 0, tzinfo=timezone.utc),
        items=(),
        headline=None,
        full_text="LithiumCo 10-K",
        raw_sections={"Item 1 - Business": "LithiumCo operates lithium extraction assets."},
        exhibits=(
            RawSecExhibit("EX-95", "Mine Safety Disclosures", "ex95.htm", ex95_text),
            RawSecExhibit("EX-96.1", "Mining Technical Report Summary", "ex96.htm", ex96_text),
        ),
        source_url=None,
    )
    f10k_manifest, _ = emit_filings_staging_drop(
        tmp_path / "phase2d_10k",
        (raw_10k,),
        batch_id="phase2d-10k",
        created_at_utc=datetime(2025, 2, 20, 14, 35, 0, tzinfo=timezone.utc),
    )
    f10k = load_staged_sec_filings(f10k_manifest)[0]
    default_10k = client.extract_10k_sections(f10k)
    assert "exhibit_95_mine_safety" not in default_10k
    assert "exhibit_96_mining_summaries" not in default_10k
    opt_10k = client.extract_10k_sections(f10k, include_exhibit_95=True, include_exhibit_96=True)
    assert opt_10k["exhibit_95_mine_safety"][0]["has_imminent_danger_or_closure"] is True
    assert opt_10k["exhibit_96_mining_summaries"][0]["exhibit_key"] == "EX-96.1"


def test_nt_late_filings_form_25_and_opt_in_harvester(tmp_path: Path) -> None:
    """NT 10-K/Q distress classification, Form 25 XML/text delistings, and opt-in staging work end-to-end."""
    nt_audit = parse_nt_late_filing(
        "PART III - NARRATIVE\n"
        "The Company identified a material weakness in internal control over financial reporting "
        "requiring a restatement of prior financial statements.",
        form_type="NT 10-K",
        filing_date="2025-03-17",
        acceptance_datetime="2025-03-17T17:10:00-04:00",
    )
    assert nt_audit.category == LateFilingDistressCategory.ACCOUNTING_AUDIT
    assert nt_audit.is_material_distress is True
    assert nt_audit.valid_from == "2025-03-18"  # After-close rolls to next trading session

    nt_cyber = parse_nt_late_filing(
        "PART III - NARRATIVE\nUnable to file timely due to a ransomware cybersecurity incident affecting ERP systems.",
        form_type="NT 10-Q",
        filing_date="2025-05-12",
    )
    assert nt_cyber.category == LateFilingDistressCategory.CYBER_IT_OUTAGE
    assert nt_cyber.is_material_distress is True

    nt_benign = parse_nt_late_filing(
        "PART III - NARRATIVE\nAdditional time is needed to compile routine administrative schedules without undue effort.",
        form_type="NT 10-Q",
        filing_date="2025-05-12",
    )
    assert nt_benign.category == LateFilingDistressCategory.ADMINISTRATIVE_DELAY
    assert nt_benign.is_material_distress is False

    # Form 25 XML (involuntary Rule 12d2-2(b)) vs. voluntary merger Rule 12d2-2(a)
    form25_xml = (
        "<form25>"
        "<exchangeName>New York Stock Exchange</exchangeName>"
        "<issuerName>Distressed Co.</issuerName>"
        "<securityClass>Common Stock, $0.01 par value</securityClass>"
        "<ruleProvision>17 CFR 240.12d2-2(b)</ruleProvision>"
        "<effectiveDate>2025-08-04</effectiveDate>"
        "</form25>"
    )
    rec_inv = parse_form_25_delisting(
        form25_xml,
        filing_date="2025-07-24",
        acceptance_datetime="2025-07-24T12:00:00-04:00",
    )
    assert rec_inv.exchange_name == "New York Stock Exchange"
    assert rec_inv.issuer_name == "Distressed Co."
    assert rec_inv.rule_provision == "17 CFR 240.12d2-2(b)"
    assert rec_inv.effective_date == "2025-08-04"
    assert rec_inv.is_involuntary_distress is True
    assert rec_inv.valid_from == "2025-07-24"

    rec_vol = parse_form_25_delisting(
        "Exchange: NASDAQ\nIssuer Name: Acquired Corp.\nRule 12d2-2(a)(3) merger completion\nEffective Date: 2025-09-02",
        filing_date="2025-08-22",
    )
    assert rec_vol.is_involuntary_distress is False
    assert rec_vol.effective_date == "2025-09-02"

    # Opt-in harvester staging under GOVERNANCE_DISTRESS/{TICKER}/{YEAR}/ & default opt-out (staged Form 25)
    raw_f25 = RawSecFiling(
        accession_number="0000777888-25-000025",
        cik="0000777888",
        ticker="DSTR",
        company_name="Distressed Co.",
        form_type="25-NSE",
        filing_date=date(2025, 7, 24),
        accepted_at_utc=datetime(2025, 7, 24, 16, 0, 0, tzinfo=timezone.utc),
        items=(),
        headline=None,
        full_text=form25_xml,
        raw_sections={"body": form25_xml},
        exhibits=(),
        source_url=None,
    )
    f25_manifest, _ = emit_filings_staging_drop(
        tmp_path / "phase2d_f25",
        (raw_f25,),
        batch_id="phase2d-f25",
        created_at_utc=datetime(2025, 7, 24, 16, 5, 0, tzinfo=timezone.utc),
    )
    f25_filing = load_staged_sec_filings(f25_manifest)[0]
    mock_client = MagicMock()

    real_client = ZoneBSecFilingExtractor()
    mock_client.fetch_governance_distress_filings.return_value = [f25_filing]
    mock_client.extract_governance_distress_bundle.side_effect = real_client.extract_governance_distress_bundle
    mock_client.fetch_latest_10k.return_value = None
    mock_client.fetch_10k_filings.return_value = []
    mock_client.fetch_10q_filings.return_value = []
    mock_client.fetch_recent_8k.return_value = []

    harvester = HistoricalSECHarvester(client=mock_client, output_dir=tmp_path, rate_limit_delay_sec=0.0)
    constituent = SP500Constituent(
        ticker="DSTR",
        cik="0000777888",
        company_name="Distressed Co.",
        gics_sector="Industrials",
        gics_sub_industry="Machinery",
    )
    harvester.harvest_company_year(constituent, year=2025)
    mock_client.fetch_governance_distress_filings.assert_not_called()

    gd_stats = harvester.harvest_governance_distress_year("DSTR", 2025, forms=["25"])
    assert gd_stats["filings_count"] == 1
    staged_dir = tmp_path / "GOVERNANCE_DISTRESS" / "DSTR" / "2025" / "25_0000777888-25-000025"
    assert (staged_dir / "metadata.json").exists()
    assert (staged_dir / "structured_record.json").exists()

    # Worker handles structured-only Form 25 cleanly without closing valid_to
    worker = EdgarWorker(pg_conn=None, memgraph_driver=MagicMock())
    worker.client = mock_client
    worker.linker = MagicMock()
    worker.linker.link_entity.return_value = {
        "cik": "0000777888",
        "company_name": "Distressed Co.",
        "ticker": "DSTR",
    }
    with patch.object(worker, "terminate_sec_relationship") as mock_terminate:
        out = worker.process_governance_distress("DSTR", form_type="25", year=2025)
    assert out["status"] == "completed"
    assert out["form_type"] == "25"
    assert out["sec_graph_layer"] == "DOMAIN1_OPERATIONAL"
    assert out["structured_record"]["is_involuntary_distress"] is True
    mock_terminate.assert_not_called()
