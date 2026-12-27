"""Regression tests for Undermind-parity verification upgrades (hijacked IDs, metadata recovery, OA grounding, claim screening, analysis cross-checks)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

from research_hub.analysis_verifier import verify_analysis
from research_hub.citation_verifier import (
    _parse_in_doc_references,
    extract_manuscript_citations,
    sync_manuscript_citations,
    verify_manuscript_citations,
)
from research_hub.verify import (
    VerifyCache,
    _title_similarity,
    verify_reference_metadata,
)


def _mock_resp(status: int, *, json_data=None, text: str = "", url: str = ""):
    r = MagicMock()
    r.status_code = status
    r.url = url
    r.text = text
    r.headers = {"Content-Type": "application/json" if json_data is not None else "application/xml"}
    r.content = (json.dumps(json_data) if json_data is not None else text).encode("utf-8")
    r.history = []
    r.json.return_value = json_data if json_data is not None else {}
    return r


def test_title_similarity_blocks_short_subset_inflation():
    assert _title_similarity("Flood Risk Models", "Global Flood Risk Models Under Climate Change Scenarios in Asia") < 65.0
    assert _title_similarity("Urban Flood Forecasting Part I", "Urban Flood Forecasting Part II") == 0.0
    assert _title_similarity(
        "AI Simulations Grounded in Rich Self-Reports Increase Accuracy and Reduce Distortion",
        "AI Simulations Grounded in Rich Self-Reports Increase Accuracy and Reduce Distortion",
    ) == 100.0


def test_hijacked_doi_detected_and_abstract_not_leaked(monkeypatch, tmp_path):
    def fake_http(method, url, client=None, **kw):
        if "api.crossref.org/works/10.1038%2Fs41586-021-03819-2" in url:
            return _mock_resp(200, json_data={
                "message": {
                    "DOI": "10.1038/s41586-021-03819-2",
                    "title": ["Highly accurate protein structure prediction with AlphaFold"],
                    "author": [{"family": "Jumper", "given": "John"}],
                    "issued": {"date-parts": [[2021, 7]]},
                    "container-title": ["Nature"],
                    "abstract": "<jats:p>Proteins are essential to life and understanding their structure facilitates understanding their function across biology.</jats:p>",
                }
            }, url=url)
        return _mock_resp(200, json_data={"message": {"items": []}, "results": [], "data": []}, url=url)

    monkeypatch.setattr("research_hub.verify.http_request", fake_http)
    res = verify_reference_metadata(
        title="Multi-agent transformer routing for ungauged alpine dam cascades",
        authors=["Chen, L.", "Lin, C.-Y."],
        year=2025,
        venue="Water Resources Research",
        doi="10.1038/s41586-021-03819-2",
        cache=VerifyCache(tmp_path / "cache.json"),
    )
    assert res.ok is False
    assert res.status == "hijacked_doi"
    assert res.identifier_ok is False
    assert res.abstract == ""
    assert "AlphaFold" in res.reason
    assert res.resolved_record and "AlphaFold" in res.resolved_record["title"]


def test_hijacked_arxiv_detected(monkeypatch):
    atom_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <id>http://arxiv.org/abs/2305.00001v1</id>
        <published>2023-05-01T00:00:00Z</published>
        <title>Feature Embedding Clustering using POCS-based Clustering Algorithm</title>
        <summary>We propose an embedding clustering method based on projections onto convex sets that improves cluster purity on benchmark datasets.</summary>
        <author><name>Alice Example</name></author>
      </entry>
    </feed>"""

    def fake_http(method, url, client=None, **kw):
        if "export.arxiv.org/api/query" in url:
            return _mock_resp(200, text=atom_xml, url=url)
        return _mock_resp(200, json_data={"message": {"items": []}, "results": [], "data": []}, url=url)

    monkeypatch.setattr("research_hub.verify.http_request", fake_http)
    res = verify_reference_metadata(
        title="HydroGPT-RL: Zero-shot continental flood gate control across CONUS",
        authors=["Wang, H.", "Zhao, G."],
        year=2025,
        arxiv_id="2305.00001",
    )
    assert res.ok is False
    assert res.status == "hijacked_arxiv"
    assert res.abstract == ""
    assert "POCS" in res.reason


def test_garbled_metadata_recovers_canonical_and_online_first_tolerance(monkeypatch):
    def fake_http(method, url, client=None, **kw):
        if url == "https://api.crossref.org/works":
            return _mock_resp(200, json_data={
                "message": {
                    "items": [{
                        "DOI": "10.5194/hess-30-4629-2026",
                        "title": ["Benchmarking reservoir operation schemes for large-scale hydrological models"],
                        "author": [
                            {"family": "Casado-Rodríguez", "given": "Jesús"},
                            {"family": "Disperati", "given": "Juliana"},
                            {"family": "Grimaldi", "given": "S."},
                            {"family": "Salamon", "given": "P."},
                        ],
                        "issued": {"date-parts": [[2026, 7]]},
                        "container-title": ["Hydrology and Earth System Sciences"],
                        "volume": "30",
                        "page": "4629-4647",
                    }]
                }
            }, url=url)
        if "api.openalex.org/works" in url:
            return _mock_resp(200, json_data={"results": []}, url=url)
        if "10.1029%2f2024wr037620" in url.lower():
            return _mock_resp(200, json_data={
                "message": {
                    "DOI": "10.1029/2024WR037620",
                    "title": ["Improving Global Reservoir Parameterizations by Incorporating Flood Storage Capacity Data and Satellite Observations"],
                    "author": [{"family": "Shen", "given": "You-Jiang"}, {"family": "Zhao", "given": "Gang"}],
                    "issued": {"date-parts": [[2024, 12, 28]]},
                    "published-print": {"date-parts": [[2025, 1]]},
                    "container-title": ["Water Resources Research"],
                }
            }, url=url)
        return _mock_resp(200, json_data={"message": {"items": []}, "results": [], "data": []}, url=url)

    monkeypatch.setattr("research_hub.verify.http_request", fake_http)
    r_garbled = verify_reference_metadata(
        title="Benchmarking reservoir operation schemes for large-scale hydrological models",
        authors=["Casado-Rodríguez, J.", "Disperati, J.", "Grimaldi, S.", "Salamon, P."],
        year=2022,
        venue="Water Resources Research",
    )
    assert r_garbled.ok is False
    assert r_garbled.status == "needs_correction"
    assert "year" in r_garbled.field_mismatches
    assert "venue" in r_garbled.field_mismatches
    assert "10.5194/hess-30-4629-2026" in r_garbled.corrected_citation
    assert r_garbled.oa_pdf_url.startswith("https://hess.copernicus.org/")

    r_of = verify_reference_metadata(
        title="Improving Global Reservoir Parameterizations by Incorporating Flood Storage Capacity Data and Satellite Observations",
        authors=["Shen, Y.-J.", "Zhao, G."],
        year=2025,
        venue="Water Resources Research",
        doi="10.1029/2024WR037620",
    )
    assert r_of.ok is True
    assert r_of.status == "verified"


def test_hyphenated_narrative_surname_and_apa_author_split(tmp_path):
    ms = tmp_path / "draft.md"
    ms.write_text(
        "# Intro\n\n"
        "Casado-Rodríguez et al. (2022) benchmarked 164 reservoirs. "
        "Earlier work noted storage gains (Hosseini-Moghari & Döll, 2025).\n\n"
        "## References\n\n"
        "Casado-Rodríguez, J., Disperati, J., Grimaldi, S., & Salamon, P. (2022). Benchmarking reservoir schemes. WRR, 58(4), e2022WR031900.\n\n"
        "Hosseini-Moghari, S.-M., & Döll, P. (2025). Observed reservoir storage anomalies. HESS, 29, 4073-4092. https://doi.org/10.5194/hess-29-4073-2025\n",
        encoding="utf-8",
    )
    ext = extract_manuscript_citations(ms)
    assert ext["ok"] is True
    assert ext["cited_not_in_references"] == []
    assert ext["uncited_references"] == []
    refs = _parse_in_doc_references([
        "Park, J. S., Zou, C. Q., Kamphorst, J., Egan, N., Shaw, A., & Bernstein, M. S. (2024). AI Simulations. arXiv:2411.10109."
    ])
    assert len(refs[0]["authors"]) == 6
    assert refs[0]["authors"][0] == "Park, J. S."
    assert refs[0]["authors"][-1] == "Bernstein, M. S"


def test_standalone_oa_abstract_quote_grounding_and_claim_signals(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    ms = proj / "paper.md"
    ms.write_text(
        "# Results\n\n"
        "Calibrating to storage anomalies improved storage simulation while outflow improved slightly (Hosseini-Moghari & Döll, 2025). "
        "LLM operators consistently outperform dynamic programming optimization over a 10-year held-out test period (Arnold et al., 2026). "
        "Prospective within-person daily PTSD correlation reached r = 0.962 across 238 participants (Ganesan et al., 2026). "
        "Multi-year adolescent symptom survey simulation was validated with paired life-event memory (Ringwald et al., 2026). "
        "Combined interviews completely eliminated hyper-rationality in economic games (Park et al., 2024).\n\n"
        "## References\n\n"
        "Arnold, W. (2026). LLM reservoir operator. ERL. https://doi.org/10.1088/1748-9326/ae9ee0\n\n"
        "Ganesan, A. V. (2026). Behavioral Sequences. ACL. https://doi.org/10.48550/arXiv.2601.07988\n\n"
        "Hosseini-Moghari, S.-M., & Döll, P. (2025). Storage anomalies. HESS. https://doi.org/10.5194/hess-29-4073-2025\n\n"
        "Park, J. S. (2024). AI Simulations. arXiv:2411.10109.\n\n"
        "Ringwald, W. R. (2026). Brief daily diaries. npj Digital Medicine. https://doi.org/10.1038/s41746-026-03388-6\n",
        encoding="utf-8",
    )

    abs_map = {
        "10.5194/hess-29-4073-2025": "We calibrated WaterGAP across 100 reservoirs and found calibrating against storage anomalies improved storage simulation, whereas outflow simulation was only slightly improved.",
        "10.1088/1748-9326/ae9ee0": "Tasked with a 21 year simulation at Folsom Lake, the LLM performance falls between naive release policies and formal optimization in stochastic dynamic programming.",
        "10.48550/arxiv.2601.07988": "Prospective PTSD correlations across 238 participants were r = .962 between people versus r = .297 within people in daily diaries.",
        "10.1038/s41746-026-03388-6": "We studied 108 adults who completed 14-21 days of depression surveys and daily video diaries to estimate depression scores.",
        "2411.10109": "Overall, both frontier and fine-tuned models reduced distortions without erasing them, but neither reduced hyper-rationality in economic games.",
    }

    def fake_verify(doi="", arxiv_id="", **_kw):
        key = doi or arxiv_id
        text = abs_map.get(key, "")
        return {
            "ok": True,
            "status": "verified",
            "source": "openalex",
            "abstract": text,
            "abstract_source": "openalex",
        }

    enrichment = {
        "assessments": [
            {
                "occurrence_id": "occ-1",
                "verdict": "supported",
                "evidence_quote": "improved storage simulation, whereas outflow simulation was only slightly improved",
            },
            {
                "occurrence_id": "occ-5",
                "verdict": "supported",
                "section_locator": "Abstract",
                "evidence_quote": "completely eliminated hyper-rationality across all economic games",
            },
        ]
    }
    res = verify_manuscript_citations(
        proj,
        manuscript=ms,
        zotero_mode="off",
        obsidian_mode="off",
        verify_online=True,
        enrichment=enrichment,
        write_local=True,
        verify_fn=fake_verify,
    )
    assert res["ok"] is True
    by_id = {o["occurrence_id"]: o for o in res["occurrences"]}
    assert by_id["occ-1"]["verdict"] == "supported"
    assert by_id["occ-1"]["quote_verified"] is True
    assert by_id["occ-1"]["quote_source"] == "online_abstract"
    assert any(s.startswith("polarity_conflict") for s in by_id["occ-2"]["auto_signals"])
    assert any(s.startswith("duration_mismatch") for s in by_id["occ-2"]["auto_signals"])
    # P0-3 epistemic contract: unassessed heuristic alerts NEVER mutate semantic verdict
    assert by_id["occ-2"]["verdict"] == "unverified_no_fulltext"
    assert by_id["occ-2"]["screening_status"] == "alert_conflict"
    assert any(s.startswith("metric_context_conflict") for s in by_id["occ-3"]["auto_signals"])
    assert by_id["occ-3"]["verdict"] == "unverified_no_fulltext"
    assert by_id["occ-3"]["screening_status"] == "alert_conflict"
    assert any(s.startswith("scope_transfer_warning") for s in by_id["occ-4"]["auto_signals"])
    assert by_id["occ-4"]["verdict"] == "unverified_no_fulltext"
    assert by_id["occ-4"]["screening_status"] == "alert_scope"
    # P0-3: quote_verified is False downgrades 'supported' -> 'nuance_needed' without regex escalation
    assert by_id["occ-5"]["quote_verified"] is False
    assert by_id["occ-5"]["verdict"] == "nuance_needed"
    assert "[DISPUTED QUOTE — NOT IN SOURCE]" in by_id["occ-5"]["claim_gap"]

    md = (proj / ".paper" / "citation_audit.md").read_text(encoding="utf-8")
    assert "Bibliographic registry check" in md
    assert "`+` Source establishes:" in md
    assert "`−` Claim gap / action:" in md


def test_sync_blocks_hijacked_id_dedups_candidates_and_flags_disputed_quote(tmp_path):
    proj = tmp_path / "proj"
    (proj / "raw").mkdir(parents=True)
    ms = proj / "paper.md"
    ms.write_text(
        "# Intro\n\nFake claim (Wang & Zhao, 2025). Disputed quote (Park et al., 2024).\n\n"
        "## References\n\n"
        "Park, J. S. (2024). AI Simulations. arXiv:2411.10109.\n\n"
        "Wang, H., & Zhao, G. (2025). HydroGPT-RL. arXiv:2305.00001.\n",
        encoding="utf-8",
    )
    (proj / "raw" / "park2024.md").write_text(
        "---\ntitle: AI Simulations\nyear: 2024\narxiv_id: '2411.10109'\n---\n\n"
        "Neither reduced hyper-rationality in economic games.\n",
        encoding="utf-8",
    )
    enrichment = {
        "assessments": [
            {
                "occurrence_id": "occ-2",
                "verdict": "supported",
                "evidence_quote": "Completely eliminated hyper-rationality in economic games",
            }
        ],
        "candidate_additions": [
            {
                "candidate_id": "cand-dup-park",
                "title": "AI Simulations",
                "authors": ["Park, J. S."],
                "year": 2024,
                "arxiv_id": "2411.10109",
                "category": "empirical_comparison",
                "cited_aspect": "Duplicate candidate check",
            },
            {
                "candidate_id": "cand-hijack-wang",
                "title": "HydroGPT-RL",
                "authors": ["Wang, H.", "Zhao, G."],
                "year": 2025,
                "arxiv_id": "2305.00001",
                "category": "methodology_model",
                "cited_aspect": "Hijacked arXiv ID check",
            },
        ],
    }

    def fake_verify(arxiv_id="", **_kw):
        if arxiv_id == "2305.00001":
            return {"ok": False, "status": "hijacked_arxiv", "source": "arxiv", "reason": "POCS clustering paper"}
        return {"ok": True, "status": "verified", "source": "arxiv"}

    res = sync_manuscript_citations(
        proj,
        manuscript=ms,
        zotero_mode="off",
        enrichment=enrichment,
        approve_candidates="all",
        verify_identifier_fn=fake_verify,
        apply=True,
    )
    assert res["ok"] is True
    q_ids = {q["ref_id"] for q in res["quarantined_items"]}
    assert "ref-2" in q_ids
    assert "cand-dup-park" not in q_ids
    assert any("cand-hijack-wang" in w and "duplicate suppressed" in w for w in res["warnings"])
    assert any("cand-dup-park" in w and "duplicate suppressed" in w for w in res["warnings"])
    assert not any("wang" in p.name.lower() or "hydrogpt" in p.name.lower() for p in (proj / "raw").glob("*.md"))
    park_md = (proj / "raw" / "park2024.md").read_text(encoding="utf-8")
    assert "[DISPUTED QUOTE — NOT IN SOURCE]" in park_md
    cmap_md = (proj / "manuscripts" / "paper" / "00_citation_map.md").read_text(encoding="utf-8")
    assert "[DISPUTED QUOTE — NOT IN SOURCE]" in cmap_md


def test_analysis_verifier_catches_dict_key_numbers_source_results_and_claim_mismatch(tmp_path):
    (tmp_path / ".paper").mkdir()
    (tmp_path / "results").mkdir()
    (tmp_path / "figures").mkdir()
    (tmp_path / "results" / "metrics.json").write_text(json.dumps({"median_kge": 0.68, "n_reservoirs": 12}), encoding="utf-8")
    (tmp_path / "figures" / "fig1.svg").write_text("<svg/>", encoding="utf-8")
    (tmp_path / ".paper" / "claims.yml").write_text(
        "schema_version: '1.0'\nclaims:\n  - id: C1\n"
        "    text: 'Our hybrid operator achieves a median Kling-Gupta efficiency (KGE) of 0.78 on held-out trajectories.'\n"
        "    evidence_type: dataset_output\n    status: supported\n    evidence_artifacts: ['results/metrics.json']\n",
        encoding="utf-8",
    )
    (tmp_path / ".paper" / "figures.yml").write_text(
        "schema_version: '1.0'\nfigures:\n  - id: Fig1\n    path: figures/fig1.svg\n"
        "    supports_claims: ['C1']\n    key_numbers:\n      median_kge: 0.78\n    source_results: results/metrics.json\n",
        encoding="utf-8",
    )
    report = verify_analysis(tmp_path)
    codes = {f["code"] for f in report["findings"]}
    assert report["verdict"] == "FAIL"
    assert "FIGURES.NUMBER_MISMATCH" in codes
    assert "RUNS.CLAIM_METRIC_MISMATCH" in codes


# ---------------------------------------------------------------------------
# Round 1 remediation tests (P0-1 .. P2-3)
# ---------------------------------------------------------------------------

def test_p0_1_fetch_oa_fulltext_blocks_ssrf_redirects_and_streaming_oversize(monkeypatch):
    from research_hub import verify as vmod

    monkeypatch.setattr(
        "research_hub.source_fetch._resolve_host_addresses",
        lambda host: ("93.184.216.34",) if host in {"example.org", "www.ebi.ac.uk"} else ("127.0.0.1",),
    )

    # 1. Literal private / loopback IP blocked before any HTTP call
    mock_sess = MagicMock()
    txt, reason = vmod.fetch_oa_fulltext("http://127.0.0.1/secret.pdf", session=mock_sess)
    assert txt == ""
    assert reason == "blocked_unsafe_url"
    mock_sess.get.assert_not_called()

    # 2. Public URL redirecting to cloud metadata IP blocked on hop 2
    redir_resp = MagicMock()
    redir_resp.status_code = 302
    redir_resp.headers = {"Location": "http://169.254.169.254/latest/meta-data/"}
    redir_sess = MagicMock()
    redir_sess.get.return_value = redir_resp
    txt, reason = vmod.fetch_oa_fulltext("https://example.org/paper.pdf", session=redir_sess)
    assert txt == ""
    assert reason == "blocked_unsafe_url"
    assert redir_sess.get.call_count == 1
    assert redir_sess.get.call_args.kwargs.get("allow_redirects") is False
    assert redir_sess.get.call_args.kwargs.get("stream") is True

    # 3. Streaming oversize PDF aborts cleanly without buffering full body
    monkeypatch.setattr(vmod, "_OA_PDF_MAX_BYTES", 1024)
    big_resp = MagicMock()
    big_resp.status_code = 200
    big_resp.headers = {"Content-Type": "application/pdf"}
    big_resp.iter_content.return_value = [b"%PDF-" + b"A" * 700, b"B" * 700, b"C" * 700]
    big_sess = MagicMock()
    big_sess.get.return_value = big_resp
    txt, reason = vmod.fetch_oa_fulltext("https://example.org/huge.pdf", session=big_sess)
    assert txt == ""
    assert reason == "exceeds_max_pdf_bytes"


def test_p0_1_fetch_oa_fulltext_europepmc_xml_fallback(monkeypatch):
    from research_hub.verify import fetch_oa_fulltext

    monkeypatch.setattr(
        "research_hub.source_fetch._resolve_host_addresses",
        lambda host: ("93.184.216.34",),
    )

    long_para = "Hydrological reservoir calibration across large-scale river basins requires consistent storage and outflow evaluation over multi-decadal observations. " * 10
    epmc_xml = (
        f"<article><front><article-meta><title-group><article-title>Sample Basin Study</article-title></title-group></article-meta></front>"
        f"<body><sec><title>Results</title><p>{long_para}</p></sec></body></article>"
    ).encode("utf-8")

    def fake_get(url, **kw):
        r = MagicMock()
        r.headers = {}
        if "example.org/paywalled.pdf" in url:
            r.status_code = 403
            r.iter_content.return_value = []
        elif "europepmc/webservices/rest/search" in url:
            r.status_code = 200
            r.iter_content.return_value = [json.dumps({"resultList": {"result": [{"pmcid": "PMC9999999"}]}}).encode("utf-8")]
        elif "PMC9999999/fullTextXML" in url:
            r.status_code = 200
            r.iter_content.return_value = [epmc_xml]
        else:
            r.status_code = 404
            r.iter_content.return_value = []
        return r

    sess = MagicMock()
    sess.get.side_effect = fake_get
    txt, status = fetch_oa_fulltext("https://example.org/paywalled.pdf", session=sess, doi="10.1234/test.1")
    assert status == "ok_europepmc_xml"
    assert "Sample Basin Study" in txt
    assert len(txt.split()) >= 80


def test_p0_2_nature_and_vancouver_in_doc_references_no_false_hijack():
    nature_line = (
        "1. Arnold, W., Smith, J., & Lee, K. Large language model reservoir operation under uncertainty. "
        "Environ. Res. Lett. 21, 084012 (2026). https://doi.org/10.1088/1748-9326/ae9ee0"
    )
    vancouver_line = (
        "2. Ringwald WR, Taxali A, Barstead MG. Brief daily diaries estimate depression severity in adults. "
        "npj Digit Med. 2026;9(1):45-58. doi:10.1038/s41746-026-03388-6"
    )
    refs = _parse_in_doc_references([nature_line, vancouver_line])
    assert len(refs) == 2

    # Nature ref must NOT set title to https://doi.org/...
    r_nat = refs[0]
    assert "http" not in r_nat["title"].lower()
    assert "large language model reservoir operation" in r_nat["title"].lower()
    assert r_nat["year"] == "2026"
    assert r_nat["doi"] == "10.1088/1748-9326/ae9ee0"
    assert r_nat["volume"] == "21"
    assert r_nat["pages"] == "084012"
    assert len(r_nat["authors"]) == 3

    # Vancouver ref splits authors and captures volume/issue/pages
    r_van = refs[1]
    assert r_van["authors"] == ["Ringwald WR", "Taxali A", "Barstead MG"]
    assert "brief daily diaries" in r_van["title"].lower()
    assert r_van["volume"] == "9"
    assert r_van["issue"] == "1"
    assert r_van["pages"] == "45-58"


def test_p0_3_truthful_and_corrected_sentences_zero_false_alerts(tmp_path):
    proj = tmp_path / "clean_proj"
    proj.mkdir()
    ms = proj / "truthful.md"
    ms.write_text(
        "# Results\n\n"
        "LLM operators do not outperform dynamic programming optimization over a 100-year design flood analysis (Arnold et al., 2026). "
        "Both models did not eliminate hyper-rationality in economic games (Park et al., 2024). "
        "Across our 15-year simulation, we note that while between-person r = 0.962, within-person r = 0.297 (Ganesan et al., 2026). "
        "A multi-year adult cohort aged 18-40 was compared with brief daily diaries (Ringwald et al., 2026).\n\n"
        "## References\n\n"
        "Arnold, W. (2026). LLM reservoir operator. ERL. https://doi.org/10.1088/1748-9326/ae9ee0\n\n"
        "Ganesan, A. V. (2026). Behavioral Sequences. ACL. https://doi.org/10.48550/arXiv.2601.07988\n\n"
        "Park, J. S. (2024). AI Simulations. arXiv:2411.10109.\n\n"
        "Ringwald, W. R. (2026). Brief daily diaries. npj Digital Medicine. https://doi.org/10.1038/s41746-026-03388-6\n",
        encoding="utf-8",
    )
    abs_map = {
        "10.1088/1748-9326/ae9ee0": "Tasked with a 21 year simulation at Folsom Lake, the LLM performance falls between naive release policies and formal optimization in stochastic dynamic programming.",
        "10.48550/arxiv.2601.07988": "Prospective PTSD correlations across 238 participants were r = .962 between people versus r = .297 within people in daily diaries.",
        "10.1038/s41746-026-03388-6": "We studied 108 participants aged 18-40 over a multi-year study using brief daily diaries.",
        "2411.10109": "Overall, both frontier and fine-tuned models reduced distortions without erasing them, but neither reduced hyper-rationality in economic games.",
    }
    res = verify_manuscript_citations(
        proj,
        manuscript=ms,
        zotero_mode="off",
        obsidian_mode="off",
        verify_online=True,
        verify_fn=lambda doi="", arxiv_id="", **_kw: {
            "ok": True, "status": "verified", "source": "openalex",
            "abstract": abs_map.get(doi or arxiv_id, ""), "abstract_source": "openalex",
        },
    )
    assert res["ok"] is True
    for occ in res["occurrences"]:
        assert occ["verdict"] == "unverified_no_fulltext"
        assert occ["screening_status"] == "clear", f"Unexpected alert on {occ['occurrence_id']}: {occ['auto_signals']}"
        assert occ["auto_signals"] == []


def test_p1_1_analysis_verifier_equals_rounding_counts_and_middle_tokens(tmp_path):
    (tmp_path / ".paper").mkdir()
    (tmp_path / "results").mkdir()
    (tmp_path / "results" / "metrics.json").write_text(
        json.dumps({"median_kge": 0.684, "median_outflow_kge": 0.72, "median_storage_kge": 0.51}),
        encoding="utf-8",
    )
    (tmp_path / ".paper" / "claims.yml").write_text(
        "schema_version: '1.0'\nclaims:\n"
        "  - id: C_BAD\n"
        "    text: 'Model achieved median KGE = 0.78 on test basins.'\n"
        "    evidence_type: dataset_output\n    status: supported\n    evidence_artifacts: ['results/metrics.json']\n"
        "  - id: C_OK_ROUND\n"
        "    text: 'Median KGE = 0.68 across basins; median KGE rose across 12 of 15 basins.'\n"
        "    evidence_type: dataset_output\n    status: supported\n    evidence_artifacts: ['results/metrics.json']\n"
        "  - id: C_OK_TOKENS\n"
        "    text: 'Median outflow KGE = 0.72 and median storage KGE = 0.51.'\n"
        "    evidence_type: dataset_output\n    status: supported\n    evidence_artifacts: ['results/metrics.json']\n",
        encoding="utf-8",
    )
    report = verify_analysis(tmp_path)
    mm = [f for f in report["findings"] if f["code"] == "RUNS.CLAIM_METRIC_MISMATCH"]
    assert len(mm) == 1
    assert "C_BAD" in mm[0]["message"]


def test_p1_2_venue_proceedings_and_preprint_laundering_guard():
    from research_hub.verify import CanonicalWork, _clean_venue_string, _venues_compatible

    acl = _clean_venue_string("Proceedings of the 2026 Annual Meeting of the Association for Computational Linguistics")
    assert "annual meeting" in acl
    icml = _clean_venue_string("Proceedings of the 41st International Conference on Machine Learning")
    assert "international conference" in icml

    preprint_only = CanonicalWork(title="Unpublished Draft", venue="arXiv", arxiv_id="2501.12345")
    assert _venues_compatible("arXiv", preprint_only) is True
    assert _venues_compatible("Nature", preprint_only) is False


def test_p1_3_datacite_double_surname_nordic_bibtex_org_and_bom(monkeypatch, tmp_path):
    from research_hub.citation_verifier import _parse_bibtex_authors, _clean_latex_value
    from research_hub.verify import _compare_authors, _fold_umlauts_and_accents

    assert _parse_bibtex_authors(r"{National Aeronautics and Space Administration} and Søren {\O}stergaard and others") == [
        "National Aeronautics and Space Administration",
        "Søren Ostergaard",
    ]
    assert _clean_latex_value(r"{\L}{\'o}d{\'z} {\ss} {\i}") == "Lodz ss i"
    assert _fold_umlauts_and_accents("Søren Łódź æøå") == "Soren Lodz aeoa"
    assert _compare_authors(["NASA"], ["National Aeronautics and Space Administration"])[0] == "match"
    assert _compare_authors(["García Márquez, G."], ["Gabriel García Márquez"])[0] == "match"

    # DataCite fallback when CrossRef & OpenAlex 404
    def fake_http(method, url, client=None, **kw):
        if "api.datacite.org/dois/10.5281%2Fzenodo.123456" in url:
            return _mock_resp(200, json_data={
                "data": {
                    "attributes": {
                        "doi": "10.5281/zenodo.123456",
                        "titles": [{"title": "CAMELS-Test Hydrological Dataset"}],
                        "creators": [{"familyName": "Smith", "givenName": "Jane"}],
                        "publicationYear": 2024,
                        "publisher": "Zenodo",
                    }
                }
            }, url=url)
        return _mock_resp(404, url=url)

    monkeypatch.setattr("research_hub.verify.http_request", fake_http)
    r_dc = verify_reference_metadata(
        title="CAMELS-Test Hydrological Dataset",
        authors=["Smith, J."],
        year=2024,
        doi="10.5281/zenodo.123456",
    )
    assert r_dc.ok is True
    assert r_dc.source == "datacite"

    # UTF-8 BOM enrichment packet & manuscript load cleanly
    proj = tmp_path / "bom_proj"
    proj.mkdir()
    ms = proj / "draft.md"
    ms.write_bytes("\ufeff# Intro\n\nSee Smith (2024).\n\n## References\n\nSmith, J. (2024). Title. Journal.\n".encode("utf-8"))
    enr = proj / "enr.json"
    enr.write_bytes(("\ufeff" + json.dumps({"assessments": []})).encode("utf-8"))
    res = verify_manuscript_citations(proj, manuscript=ms, enrichment=enr, zotero_mode="off", obsidian_mode="off")
    assert res["ok"] is True


def test_p1_4_disputed_quote_custom_claim_gap_and_mcp_sync_flags(tmp_path):
    import inspect
    from research_hub.mcp_server import sync_manuscript_citations as mcp_sync

    sig = inspect.signature(mcp_sync)
    assert "verify_online" in sig.parameters
    assert "fetch_oa" in sig.parameters

    proj = tmp_path / "qgap"
    proj.mkdir()
    ms = proj / "paper.md"
    ms.write_text("# Results\n\nClaim (Smith, 2024).\n\n## References\n\nSmith, J. (2024). Title. J. https://doi.org/10.1000/abc\n", encoding="utf-8")
    enr = {
        "assessments": [{
            "occurrence_id": "occ-1",
            "verdict": "supported",
            "section_locator": "Abstract",
            "evidence_quote": "fabricated quote not present",
            "claim_gap": "Needs verification against Table 2.",
        }]
    }
    res = verify_manuscript_citations(
        proj, manuscript=ms, enrichment=enr, zotero_mode="off", obsidian_mode="off",
        verify_online=True,
        verify_fn=lambda **_kw: {
            "ok": True, "status": "verified", "source": "openalex",
            "abstract": "Real abstract discussing completely different empirical findings over twenty years of daily observations.",
        },
    )
    occ = res["occurrences"][0]
    assert occ["quote_verified"] is False
    assert occ["claim_gap"].startswith("[DISPUTED QUOTE — NOT IN SOURCE]")
    assert "Needs verification against Table 2." in occ["claim_gap"]


def test_p1_5_crossref_tdm_does_not_mask_openalex_oa_pdf(monkeypatch):
    def fake_http(method, url, client=None, **kw):
        if "api.crossref.org/works/" in url:
            return _mock_resp(200, json_data={
                "message": {
                    "DOI": "10.1007/s00001-025-00001-x",
                    "title": ["Real Open Access Hydrological Paper"],
                    "author": [{"family": "Doe", "given": "Jane"}],
                    "issued": {"date-parts": [[2025]]},
                    "container-title": ["Journal of Test Hydrology"],
                    "link": [{"content-type": "application/pdf", "URL": "https://link.springer.com/content/pdf/10.1007/s00001-025-00001-x_reference.pdf"}],
                }
            }, url=url)
        if "api.openalex.org/works/doi:" in url:
            return _mock_resp(200, json_data={
                "doi": "https://doi.org/10.1007/s00001-025-00001-x",
                "title": "Real Open Access Hydrological Paper",
                "publication_year": 2025,
                "authorships": [{"author": {"display_name": "Jane Doe"}}],
                "best_oa_location": {"pdf_url": "https://europepmc.org/articles/PMC1234567/pdf/paper.pdf"},
            }, url=url)
        return _mock_resp(404, url=url)

    monkeypatch.setattr("research_hub.verify.http_request", fake_http)
    res = verify_reference_metadata(
        title="Real Open Access Hydrological Paper",
        authors=["Doe, J."],
        year=2025,
        doi="10.1007/s00001-025-00001-x",
    )
    assert res.ok is True
    assert "europepmc.org" in res.oa_pdf_url
    assert all("_reference.pdf" not in u for u in res.oa_pdf_urls)


def test_p2_1_minor_volume_pages_advisory_note_and_non_doi_book_wording(monkeypatch, tmp_path):
    def fake_http(method, url, client=None, **kw):
        if "api.crossref.org/works/10.1088%2F1748-9326%2Fae9ee0" in url:
            return _mock_resp(200, json_data={
                "message": {
                    "DOI": "10.1088/1748-9326/ae9ee0",
                    "title": ["LLM reservoir operator"],
                    "author": [{"family": "Arnold", "given": "W."}],
                    "issued": {"date-parts": [[2026]]},
                    "container-title": ["Environmental Research Letters"],
                    "volume": "21",
                    "article-number": "174010",
                }
            }, url=url)
        return _mock_resp(404, url=url)

    monkeypatch.setattr("research_hub.verify.http_request", fake_http)
    res = verify_reference_metadata(
        title="LLM reservoir operator",
        authors=["Arnold, W."],
        year=2026,
        venue="Environmental Research Letters",
        doi="10.1088/1748-9326/ae9ee0",
        volume="21",
        pages="084012",
    )
    assert res.ok is True
    assert res.status == "verified"
    assert "pages" in res.minor_field_mismatches
    assert "084012" in res.bib_note and "174010" in res.bib_note

    # Non-DOI book should NOT say "Possible fabricated reference"
    proj = tmp_path / "book_proj"
    proj.mkdir()
    bib = proj / "refs.bib"
    bib.write_text("@book{handbook2020,\n  title={Handbook of Hydrology},\n  author={Smith, John},\n  year={2020},\n  publisher={Press}\n}\n", encoding="utf-8")
    ms = proj / "paper.md"
    ms.write_text("# Intro\n\nSee [@handbook2020].\n", encoding="utf-8")
    vr = verify_manuscript_citations(
        proj, manuscript=ms, bib=bib, zotero_mode="off", obsidian_mode="off", verify_online=True,
        verify_fn=lambda **_kw: {"ok": False, "status": "not_found", "source": "crossref+openalex"},
    )
    gap = vr["occurrences"][0]["claim_gap"]
    assert "fabricated" not in gap.lower()
    assert "books" in gap.lower()


def test_p2_2_expanded_tex_commands_and_project_root_bib_fallback(tmp_path):
    (tmp_path / "paper").mkdir()
    (tmp_path / "refs.bib").write_text(
        "@article{smith2024,\n  title={Test Article},\n  author={Smith, Jane},\n  year={2024},\n  journal={WRR}\n}\n",
        encoding="utf-8",
    )
    tex = tmp_path / "paper" / "main.tex"
    tex.write_text(
        "\\section{Intro}\n\\Citet{smith2024} found X \\citealp{smith2024} and \\Parencite{smith2024}.\n"
        "\\bibliography{refs}\n",
        encoding="utf-8",
    )
    ext = extract_manuscript_citations(tex, project_root=tmp_path)
    assert ext["ok"] is True
    assert len(ext["occurrences"]) == 3
    assert ext["cited_not_in_references"] == []
    assert ext["uncited_references"] == []


def test_p2_3_verify_paper_no_error_caching_and_strict_arxiv_header_scan(monkeypatch, tmp_path):
    import requests
    from research_hub.verify import verify_paper
    from research_hub.citation_verifier import _scan_workspace_sources

    cache = VerifyCache(tmp_path / "vp_cache.json")
    monkeypatch.setattr(
        "research_hub.verify.http_request",
        lambda *a, **kw: (_ for _ in ()).throw(requests.exceptions.Timeout("boom")),
    )
    r = verify_paper("Some Title", cache=cache)
    assert r.ok is False
    # Transient error must NOT be written into cache
    assert not (tmp_path / "vp_cache.json").exists()

    # Floating-point metric like 1420.3821 in workspace text must NOT become a fake arxiv_id
    src_dir = tmp_path / "sources"
    src_dir.mkdir()
    (src_dir / "notes.md").write_text("Total discharge reached 1420.3821 m3/s in the basin.\n", encoding="utf-8")
    scanned = _scan_workspace_sources(tmp_path)
    assert scanned[0]["arxiv_id"] == ""


def test_nature_ampersand_and_hyphenated_initial_refs():
    lines = [
        "1. Arnold, W., Herman, J., Giuliani, M. & Castelletti, A. Large language model as reservoir operator: a generative agent bridging human judgment and optimization in water resource systems. Environ. Res. Lett. 21, 084012 (2026). https://doi.org/10.1088/1748-9326/ae9ee0",
        "2. Hosseini-Moghari, S.-M. & Döll, P. The value of observed reservoir storage anomalies for improving the simulation of reservoir dynamics in large-scale hydrological models. Hydrol. Earth Syst. Sci. 29, 4073-4095 (2025). https://doi.org/10.5194/hess-29-4073-2025",
    ]
    refs = _parse_in_doc_references(lines)
    assert len(refs) == 2
    assert refs[0]["title"].startswith("Large language model as reservoir operator")
    assert len(refs[0]["authors"]) == 4
    assert refs[0]["authors"][-1] == "Castelletti, A"
    assert refs[1]["title"].startswith("The value of observed reservoir storage anomalies")
    assert refs[1]["authors"] == ["Hosseini-Moghari, S.-M.", "Döll, P"]
    assert refs[1]["pages"] == "4073-4095"


def test_arxiv_atom_outage_falls_back_to_datacite_doi_and_catches_hijack(monkeypatch):
    def fake_http(method, url, client=None, **kw):
        if "export.arxiv.org/api/query" in url:
            return _mock_resp(429, text="Rate limited", url=url)
        if "api.datacite.org/dois/10.48550%2farxiv.2601.07988" in url.lower():
            return _mock_resp(200, json_data={
                "data": {
                    "attributes": {
                        "doi": "10.48550/arXiv.2601.07988",
                        "titles": [{"title": "From Word Sequences to Behavioral Sequences: Adapting Modeling and Evaluation Paradigms for Longitudinal NLP"}],
                        "creators": [{"familyName": "Ganesan", "givenName": "Adithya V."}],
                        "publicationYear": 2026,
                        "publisher": "arXiv",
                        "descriptions": [{
                            "descriptionType": "Abstract",
                            "description": "Prospective PTSD correlations across 238 participants were r = .962 between people versus r = .297 within people in longitudinal daily diaries evaluated across multiple cohorts.",
                        }],
                    }
                }
            }, url=url)
        if "api.datacite.org/dois/10.48550%2farxiv.2305.00001" in url.lower():
            return _mock_resp(200, json_data={
                "data": {
                    "attributes": {
                        "doi": "10.48550/arXiv.2305.00001",
                        "titles": [{"title": "Feature Embedding Clustering using POCS-based Clustering Algorithm"}],
                        "creators": [{"familyName": "Example", "givenName": "Alice"}],
                        "publicationYear": 2023,
                        "publisher": "arXiv",
                    }
                }
            }, url=url)
        if "api.crossref.org/works/10.48550" in url or "api.openalex.org/works/doi:10.48550" in url:
            return _mock_resp(404, url=url)
        return _mock_resp(200, json_data={"message": {"items": []}, "results": [], "data": []}, url=url)

    monkeypatch.setattr("research_hub.verify.http_request", fake_http)
    monkeypatch.setattr("research_hub.verify.time.sleep", lambda _s: None)

    r_ok = verify_reference_metadata(
        title="From Word Sequences to Behavioral Sequences: Adapting Modeling and Evaluation Paradigms for Longitudinal NLP",
        authors=["Ganesan, A. V."],
        year=2026,
        arxiv_id="2601.07988",
    )
    assert r_ok.ok is True
    assert r_ok.oa_pdf_url == "https://arxiv.org/pdf/2601.07988.pdf"
    assert "0.962" in r_ok.abstract or ".962" in r_ok.abstract

    r_hj = verify_reference_metadata(
        title="HydroGPT-RL: Zero-shot continental flood gate control across CONUS",
        authors=["Wang, H.", "Zhao, G."],
        year=2025,
        arxiv_id="2305.00001",
    )
    assert r_hj.ok is False
    assert r_hj.status == "hijacked_arxiv"
    assert "POCS" in r_hj.reason


# ---------------------------------------------------------------------------
# Option B / Greptile Issue 1-10 regression tests
# ---------------------------------------------------------------------------

def test_greptile_1_wrong_authors_with_exact_title_fails_verification(monkeypatch):
    def fake_http(method, url, client=None, **kw):
        if "api.crossref.org/works/10.1000%2fexact" in url.lower():
            return _mock_resp(200, json_data={
                "message": {
                    "DOI": "10.1000/exact",
                    "title": ["Exact Hydrological Model Title Here"],
                    "author": [{"family": "Smith", "given": "Jane"}],
                    "issued": {"date-parts": [[2025]]},
                    "container-title": ["Water Resources Research"],
                }
            }, url=url)
        return _mock_resp(404, url=url)

    monkeypatch.setattr("research_hub.verify.http_request", fake_http)
    res = verify_reference_metadata(
        title="Exact Hydrological Model Title Here",
        authors=["Wrongauthor, X."],
        year=2025,
        doi="10.1000/exact",
    )
    assert res.ok is False
    assert res.status == "needs_correction"
    assert "authors" in res.field_mismatches


def test_greptile_2_conflicting_doi_and_explicit_arxiv_id_rejected(monkeypatch):
    atom_other = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <id>http://arxiv.org/abs/2305.00001v1</id>
        <published>2023-05-01T00:00:00Z</published>
        <title>Unrelated POCS Clustering Paper</title>
        <summary>Clustering embeddings with projections onto convex sets across synthetic datasets for evaluation.</summary>
        <author><name>Alice Example</name></author>
      </entry>
    </feed>"""

    def fake_http(method, url, client=None, **kw):
        if "api.crossref.org/works/10.1000%2frealpub" in url.lower():
            return _mock_resp(200, json_data={
                "message": {
                    "DOI": "10.1000/realpub",
                    "title": ["Hydrological Reservoir Optimization Study"],
                    "author": [{"family": "Smith", "given": "Jane"}],
                    "issued": {"date-parts": [[2025]]},
                    "container-title": ["Water Resources Research"],
                }
            }, url=url)
        if "export.arxiv.org/api/query" in url:
            return _mock_resp(200, text=atom_other, url=url)
        return _mock_resp(404, url=url)

    monkeypatch.setattr("research_hub.verify.http_request", fake_http)
    res = verify_reference_metadata(
        title="Hydrological Reservoir Optimization Study",
        authors=["Smith, J."],
        year=2025,
        doi="10.1000/realpub",
        arxiv_id="2305.00001",
    )
    assert res.ok is False
    assert res.status == "hijacked_arxiv"
    assert "Conflicting identifiers" in res.reason

    # Explicit conflicting arXiv DOI vs arXiv ID also rejected before network call
    res2 = verify_reference_metadata(
        title="Paper A",
        doi="10.48550/arXiv.2401.00001",
        arxiv_id="2401.00002",
    )
    assert res2.ok is False
    assert res2.status == "hijacked_arxiv"


def test_greptile_3_arxiv_explicit_version_preserved_and_nonexistent_rejected(monkeypatch):
    def _atom(vid: str) -> str:
        return f"""<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <id>http://arxiv.org/abs/2401.12345{vid}</id>
            <published>2024-01-10T00:00:00Z</published>
            <title>Versioned Preprint Paper</title>
            <summary>Detailed evaluation of versioned scientific preprint behavior across multiple hydrological benchmark basins and years.</summary>
            <author><name>Jane Smith</name></author>
          </entry>
        </feed>"""

    seen_queries: list[str] = []

    def fake_http(method, url, client=None, **kw):
        if "export.arxiv.org/api/query" in url:
            q = (kw.get("params") or {}).get("id_list", "")
            seen_queries.append(q)
            if q == "2401.12345v1":
                return _mock_resp(200, text=_atom("v1"), url=url)
            return _mock_resp(200, text=_atom("v2"), url=url)
        return _mock_resp(404, url=url)

    monkeypatch.setattr("research_hub.verify.http_request", fake_http)
    r_v1 = verify_reference_metadata(title="Versioned Preprint Paper", authors=["Smith, J."], year=2024, arxiv_id="2401.12345v1")
    assert r_v1.ok is True
    assert r_v1.oa_pdf_url == "https://arxiv.org/pdf/2401.12345v1.pdf"
    assert "2401.12345v1" in seen_queries

    r_v99 = verify_reference_metadata(title="Versioned Preprint Paper", authors=["Smith, J."], year=2024, arxiv_id="2401.12345v99")
    assert r_v99.ok is False
    assert r_v99.status == "not_found"


def test_greptile_4_cjk_titles_preserved_in_similarity():
    assert _title_similarity("深層学習を用いた洪水予測モデル", "深層学習を用いた洪水予測モデル") == 100.0
    assert _title_similarity("基於大型語言模型的水庫調度", "蛋白質折疊預測模型") < 65.0
    # Japanese dakuten must not collapse voiced/unvoiced kana
    assert _title_similarity("洪水予測モデル", "洪水予測モテル") < 100.0


def test_greptile_5_7_9_session_adapter_send_stream_error_and_dns(monkeypatch):
    import requests
    from research_hub import verify as vmod

    # DNS check MUST run even when caller supplies a session
    monkeypatch.setattr("research_hub.source_fetch._resolve_host_addresses", lambda host: ("10.0.0.5",))
    txt, reason = vmod.fetch_oa_fulltext("https://internal.example.org/paper.pdf", session=requests.Session())
    assert txt == ""
    assert reason == "blocked_unsafe_url"

    # Real requests.Session MUST use adapter.send (never Session.resolve_redirects) on 3xx
    monkeypatch.setattr("research_hub.source_fetch._resolve_host_addresses", lambda host: ("93.184.216.34",))
    sess = requests.Session()
    monkeypatch.setattr(sess, "resolve_redirects", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("resolve_redirects must not be called")))

    class _FakeResp:
        def __init__(self, status, headers=None, chunks=None, exc=None):
            self.status_code = status
            self.headers = headers or {}
            self._chunks = chunks or []
            self._exc = exc

        def iter_content(self, chunk_size=65536):
            for c in self._chunks:
                yield c
            if self._exc is not None:
                raise self._exc

        def close(self):
            pass

    class _FakeAdapter:
        def __init__(self):
            self.calls = 0

        def send(self, prep, **kw):
            self.calls += 1
            if "redir.example.org" in prep.url:
                return _FakeResp(302, headers={"Location": "https://bad.example.org/timeout.pdf"})
            if "bad.example.org" in prep.url:
                return _FakeResp(200, exc=requests.exceptions.ReadTimeout("dropped mid-stream"))
            return _FakeResp(200, chunks=[b"%PDF-1.4\n" + b"x" * 200])

    adapter = _FakeAdapter()
    sess.mount("https://", adapter)
    monkeypatch.setattr(vmod, "extract_pdf_bytes_text_with_meta", lambda raw, **_kw: ("word " * 100, False))
    txt2, status2 = vmod.fetch_oa_fulltext(
        "https://redir.example.org/start.pdf",
        fallback_urls=["https://good.example.org/ok.pdf"],
        session=sess,
    )
    assert status2 == "ok"
    assert len(txt2.split()) == 100
    assert adapter.calls == 3


def test_greptile_6_scientific_notation_in_analysis_verifier(tmp_path):
    (tmp_path / ".paper").mkdir()
    (tmp_path / "results").mkdir()
    (tmp_path / "results" / "metrics.json").write_text(json.dumps({"median_kge": 0.68}), encoding="utf-8")
    (tmp_path / ".paper" / "claims.yml").write_text(
        "schema_version: '1.0'\nclaims:\n"
        "  - id: C_SCI\n"
        "    text: 'Model achieved median KGE = 6.8e-1.'\n"
        "    evidence_type: dataset_output\n    status: supported\n    evidence_artifacts: ['results/metrics.json']\n"
        "  - id: C_BAD_DOT\n"
        "    text: 'Model achieved median KGE = 0.12.'\n"
        "    evidence_type: dataset_output\n    status: supported\n    evidence_artifacts: ['results/metrics.json']\n"
        "  - id: C_BAD_SCI\n"
        "    text: 'Model achieved median KGE = 1.2e-1.'\n"
        "    evidence_type: dataset_output\n    status: supported\n    evidence_artifacts: ['results/metrics.json']\n",
        encoding="utf-8",
    )
    report = verify_analysis(tmp_path)
    mm = [f for f in report["findings"] if f["code"] == "RUNS.CLAIM_METRIC_MISMATCH"]
    assert len(mm) == 2
    msgs = " ".join(f["message"] for f in mm)
    assert "C_BAD_DOT" in msgs
    assert "C_BAD_SCI" in msgs
    assert "C_SCI" not in msgs


def test_greptile_8_source_texts_reorder_immunity(tmp_path):
    proj = tmp_path / "reorder_proj"
    st_dir = proj / ".paper" / "source_texts"
    st_dir.mkdir(parents=True)
    # Leftover file with positional name ref-1 belonging to Paper A (DOI 10.1000/aaa)
    (st_dir / "ref-1.fulltext.txt").write_text(
        "---\ntitle: Paper A\ndoi: 10.1000/aaa\ncontent_level: fulltext\n---\n\nText strictly from Paper A only.\n",
        encoding="utf-8",
    )
    # Manuscript now has Paper B at position ref-1
    ms = proj / "paper.md"
    ms.write_text(
        "# Intro\n\nSee Beta (2025).\n\n## References\n\n"
        "Beta, B. (2025). Completely Different Paper B. Journal. https://doi.org/10.1000/bbb\n",
        encoding="utf-8",
    )
    res = verify_manuscript_citations(proj, manuscript=ms, zotero_mode="off", obsidian_mode="off")
    assert res["ok"] is True
    assert res["references"][0]["evidence_level"] == "none"
    assert res["references"][0]["has_local_fulltext"] is False


def test_greptile_10_partial_pdf_does_not_falsely_dispute_unread_quote(monkeypatch, tmp_path):
    proj = tmp_path / "partial_proj"
    proj.mkdir()
    ms = proj / "paper.md"
    ms.write_text(
        "# Results\n\nSee Smith (2025).\n\n## References\n\n"
        "Smith, J. (2025). Long Monograph Paper. Journal. https://doi.org/10.1000/long\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "research_hub.verify.fetch_oa_fulltext",
        lambda *_a, **_kw: ("Only the first thirty-five pages were extracted here. " * 20, "ok_partial"),
    )
    enr = {
        "assessments": [{
            "occurrence_id": "occ-1",
            "verdict": "supported",
            "pdf_page": 42,
            "evidence_quote": "Quote located on page 42 beyond extraction cap.",
        }]
    }
    res = verify_manuscript_citations(
        proj, manuscript=ms, enrichment=enr, zotero_mode="off", obsidian_mode="off",
        verify_online=True, fetch_oa=True, write_local=True,
        verify_fn=lambda **_kw: {
            "ok": True, "status": "verified", "source": "openalex",
            "oa_pdf_url": "https://example.org/long.pdf",
        },
    )
    occ = res["occurrences"][0]
    assert res["references"][0]["oa_fulltext_partial"] is True
    assert occ["quote_verified"] is None
    assert occ["verdict"] == "unverified_no_fulltext"
    assert "[DISPUTED QUOTE" not in occ["claim_gap"]
    assert "page/character limit" in occ["scope_nuance"]

    # Subsequent offline reload of saved truncated .fulltext.txt preserves partial flag & string pdf_page safety
    res2 = verify_manuscript_citations(
        proj, manuscript=ms, zotero_mode="off", obsidian_mode="off",
        enrichment={"assessments": [{
            "occurrence_id": "occ-1", "verdict": "supported", "pdf_page": "15",
            "evidence_quote": "Quote on page 15 after character truncation.",
        }]},
    )
    assert res2["references"][0]["oa_fulltext_partial"] is True
    assert res2["occurrences"][0]["quote_verified"] is None
    assert res2["occurrences"][0]["verdict"] == "unverified_no_fulltext"
