"""Tests for v1.8.0 Stage 1-2 body completeness, claim grounding, and coverage gates."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from research_hub.workspace.body_completeness import assess_body_completeness
from research_hub.workspace.core import Workspace
from research_hub.workspace.stage_gates import assess_claim_grounding, assess_stage1_coverage


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_body_completeness_pdf_and_document_paths():
    valid_pdf = {
        "raw_path": "paper.pdf",
        "reading": {
            "evidence_level": "full-text",
            "status": "extracted",
            "characters": 200,
            "diagnostics": {
                "pages_total": 2,
                "readable_pages": [1, 2],
                "omitted_pages": [],
                "blank_pages": [],
                "reading_order": {"status": "confirmed"},
            },
            "locators": [
                {"type": "pdf-page", "value": 1, "start": 0, "end": 100},
                {"type": "pdf-page", "value": 2, "start": 102, "end": 200},
            ],
        },
    }
    assert assess_body_completeness(valid_pdf) == {"status": "confirmed", "reasons": []}

    omitted_pdf = {
        **valid_pdf,
        "reading": {
            **valid_pdf["reading"],
            "diagnostics": {
                **valid_pdf["reading"]["diagnostics"],
                "omitted_pages": [2],
            },
        },
    }
    res_omitted = assess_body_completeness(omitted_pdf)
    assert res_omitted["status"] == "incomplete"
    assert "pdf-pages-omitted" in res_omitted["reasons"]

    geometry_pending = {
        **valid_pdf,
        "reading": {
            **valid_pdf["reading"],
            "diagnostics": {
                **valid_pdf["reading"]["diagnostics"],
                "geometry_fallback": True,
            },
        },
    }
    assert assess_body_completeness(geometry_pending)["status"] == "pending"

    raw_b = b"hello world"
    txt_b = b"hello world"
    valid_doc = {
        "raw_path": "note.txt",
        "raw_sha256": _sha_bytes(raw_b),
        "reading": {
            "evidence_level": "full-text",
            "status": "extracted",
            "characters": 11,
            "text_sha256": _sha_bytes(txt_b),
            "diagnostics": {
                "document_extent": {
                    "scope": "full-body",
                    "complete": True,
                    "raw_sha256": _sha_bytes(raw_b),
                    "text_sha256": _sha_bytes(txt_b),
                    "expected_characters": 11,
                    "readable_characters": 11,
                }
            },
            "locators": [{"type": "text", "value": "body", "start": 0, "end": 11}],
        },
    }
    assert assess_body_completeness(valid_doc) == {"status": "confirmed", "reasons": []}

    stale_doc = {**valid_doc, "raw_sha256": "0" * 64}
    res_stale = assess_body_completeness(stale_doc)
    assert res_stale["status"] == "incomplete"
    assert "document-extent-binding-stale" in res_stale["reasons"]


def test_claim_grounding_enforces_source_receipt_ceiling(tmp_path: Path):
    ws = Workspace(tmp_path / "ws")
    ws.create_project(id="p1", title="Claim Grounding Test")

    src_meta = ws.add_record(
        "p1",
        kind="source",
        data={"title": "Metadata Only Paper", "locator": "https://example.org/meta", "reading_scope": "metadata-only"},
    )["id"]
    src_abs = ws.add_record(
        "p1",
        kind="source",
        data={"title": "Abstract Paper", "locator": "https://example.org/abs", "reading_scope": "abstract-only"},
    )["id"]
    src_incomplete_ft = ws.add_record(
        "p1",
        kind="source",
        data={
            "title": "Omitted Page PDF",
            "locator": "paper.pdf",
            "reading_scope": "full-text",
            "reading": {
                "evidence_level": "full-text",
                "status": "extracted",
                "characters": 100,
                "diagnostics": {
                    "pages_total": 2,
                    "readable_pages": [1],
                    "omitted_pages": [2],
                    "blank_pages": [],
                },
                "locators": [{"type": "pdf-page", "value": 1, "start": 0, "end": 100}],
            },
        },
    )["id"]

    # 1. Explicit full-text claim against metadata-only -> violation
    c_exceeds = ws.add_record(
        "p1",
        kind="claim",
        data={"text": "Overclaimed finding", "source_ids": [src_meta], "claim_level": "full-text"},
    )["id"]
    # 2. Substantive relation without text receipt or locator -> violation
    c_rel = ws.add_record(
        "p1",
        kind="claim",
        data={"text": "Supports relation on metadata", "source_ids": [src_meta], "relation": "supports"},
    )["id"]
    # 3. Full-text claim on incomplete body receipt -> violation
    c_inc = ws.add_record(
        "p1",
        kind="claim",
        data={"text": "Depends on omitted PDF page", "source_ids": [src_incomplete_ft], "claim_level": "full-text"},
    )["id"]
    # 4. Properly bounded abstract claim -> clean
    ws.add_record(
        "p1",
        kind="claim",
        data={"text": "Proper abstract claim", "source_ids": [src_abs], "claim_level": "abstract"},
    )

    report = assess_claim_grounding(ws, "p1")
    assert report["status"] == "block"
    by_code = {(v["claim_id"], v["code"]) for v in report["violations"]}
    assert (c_exceeds, "claim_exceeds_source_receipt") in by_code
    assert (c_rel, "claim_needs_text_evidence") in by_code
    assert (c_inc, "claim_body_incomplete") in by_code


def test_stage1_coverage_stopping_criteria(tmp_path: Path):
    root = tmp_path / "ws"
    ws = Workspace(root)
    ws.create_project(id="p1", title="Stage 1 Coverage")

    assert assess_stage1_coverage(ws, "p1")["status"] == "not-started"

    s1 = ws.add_record(
        "p1",
        kind="source",
        data={
            "title": "Closest Verified Work",
            "locator": "https://example.org/s1",
            "reading_scope": "full-text",
            "tags": ["closest", "hydrology"],
            "cluster_id": "c1",
        },
    )["id"]
    # Closest work is still unverified and unscreened
    cov1 = assess_stage1_coverage(ws, "p1")
    assert cov1["status"] == "incomplete"
    assert "screening-or-evidence-review-incomplete" in cov1["blockers"]
    assert "closest-work-unverified" in cov1["blockers"]

    # Residual discovery profile triggers discovery-needs-residual
    disc_dir = root / "hub-discovery"
    disc_dir.mkdir(parents=True, exist_ok=True)
    disc_file = disc_dir / "obs.json"
    disc_file.write_text(
        json.dumps({"completion": {"status": "incomplete", "residual_need_ids": ["need-2"]}}),
        encoding="utf-8",
    )
    ws.register_artifact("p1", path="hub-discovery/obs.json", role="evidence")
    cov2 = assess_stage1_coverage(ws, "p1")
    assert "discovery-needs-residual" in cov2["blockers"]

    # Mark source verified & screened, make discovery bounded-complete, satisfy cluster policy
    with ws.db(write=True) as db:
        row = db.execute("SELECT body FROM records WHERE id=?", (s1,)).fetchone()
        body = json.loads(row[0])
        body["identity_status"] = "verified"
        db.execute("UPDATE records SET body=? WHERE id=?", (json.dumps(body), s1))
    ws.add_record("p1", kind="screening", data={"source_id": s1, "decision": "include", "rationale": "Core fit"})
    disc_file.write_text(
        json.dumps({"completion": {"status": "bounded-complete", "residual_need_ids": []}}),
        encoding="utf-8",
    )
    # Re-register updated discovery file so current hash matches
    ws.register_artifact("p1", path="hub-discovery/obs.json", role="evidence")

    policy = {
        "clusters": [{"cluster_id": "c1", "min_included_works": 1}],
        "closest_min_verified": 1,
        "consecutive_zero_yield_rounds": 1,
        "rounds": [{"round_number": 1, "complete": True, "new_qualified_work_ids": []}],
    }
    cov3 = assess_stage1_coverage(ws, "p1", policy=policy)
    assert cov3["status"] == "ready"
    assert cov3["blockers"] == []

    # Mutating discovery profile on disk must flag unreadable/stale instead of vanishing
    disc_file.write_text('{"completion":{"status":"bounded-complete"}}', encoding="utf-8")
    cov4 = assess_stage1_coverage(ws, "p1", policy=policy)
    assert cov4["status"] == "incomplete"
    assert "discovery-profile-unreadable" in cov4["blockers"]


def test_structured_research_plan_handles_unreadable_directory(tmp_path: Path):
    from research_hub.design_brief import check_structured_research_plan

    d = tmp_path / "not_a_file.json"
    d.mkdir()
    res = check_structured_research_plan(d)
    assert res["exists"] is True
    assert res["valid"] is False
    assert any("unreadable" in r for r in res["blocking_reasons"])
