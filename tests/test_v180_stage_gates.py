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
    # 3b. Unassessed full-text source CANNOT cancel out an incomplete body receipt
    src_unassessed_ft = ws.add_record(
        "p1",
        kind="source",
        data={"title": "Unassessed FT", "locator": "https://example.org/unassessed", "reading_scope": "full-text"},
    )["id"]
    c_mixed = ws.add_record(
        "p1",
        kind="claim",
        data={"text": "Mixed incomplete+unassessed FT", "source_ids": [src_incomplete_ft, src_unassessed_ft], "claim_level": "full-text"},
    )["id"]
    # 3c. Full-text claim with only unassessed body emits advisory warning
    c_unconf = ws.add_record(
        "p1",
        kind="claim",
        data={"text": "Unconfirmed FT", "source_ids": [src_unassessed_ft], "claim_level": "full-text"},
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
    assert (c_mixed, "claim_body_incomplete") in by_code
    adv_codes = {(a["claim_id"], a["code"]) for a in report["advisory"]}
    assert (c_unconf, "claim_body_unconfirmed") in adv_codes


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

    def _discovery_doc(*, complete: bool, capture_bytes: bytes) -> dict:
        cap_file = root / "captures" / "cap.txt"
        cap_file.parent.mkdir(parents=True, exist_ok=True)
        cap_file.write_bytes(capture_bytes)
        cap_sha = _sha_bytes(capture_bytes)
        return {
            "format": "research-discovery-observations/1.0",
            "run_id": "run-1",
            "project_id": "p1",
            "brief": "Hydrology closest work search",
            "capabilities": [
                {"name": "host search", "kind": "search", "availability": "available", "observation": "ok"}
            ],
            "needs": [
                {
                    "id": "need-2",
                    "text": "Locate closest basin baseline",
                    "families": ["closest"],
                    "status": "covered" if complete else "unresolved",
                }
            ],
            "attempts": [
                {
                    "id": "att-1",
                    "need_ids": ["need-2"],
                    "kind": "search",
                    "tool": "host search",
                    "input": "basin runoff closest",
                    "status": "observed",
                    "outcome": "success",
                    "result_count": 1,
                    "receipt": {
                        "reference": "cap-ref-1",
                        "material": {"path": "captures/cap.txt", "sha256": cap_sha},
                    },
                }
            ],
            "sources": [
                {
                    "id": "src-1",
                    "work_id": "w-1",
                    "title": "Closest Verified Work",
                    "locator": "https://example.org/s1",
                    "access": "public",
                    "need_ids": ["need-2"],
                    "relevance": "Closest fit",
                    "version": "v1",
                    "reading_level": "full-text",
                    "reading_ref": "att-1",
                    "material": {"path": "captures/cap.txt", "sha256": cap_sha},
                    "attempt_ids": ["att-1"],
                }
            ],
            "completion": (
                {"status": "bounded-complete", "reason": "Covered need-2", "residual_need_ids": []}
                if complete
                else {"status": "partial", "reason": "Need-2 open", "residual_need_ids": ["need-2"]}
            ),
        }

    # Residual discovery profile triggers discovery-needs-residual
    disc_dir = root / "hub-discovery"
    disc_dir.mkdir(parents=True, exist_ok=True)
    disc_file = disc_dir / "obs.json"
    disc_file.write_text(
        json.dumps(_discovery_doc(complete=False, capture_bytes=b"capture v1")),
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
        json.dumps(_discovery_doc(complete=True, capture_bytes=b"capture v1")),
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

    # Source curation overlays apply to cluster & closest classification
    s2 = ws.add_record(
        "p1",
        kind="source",
        data={"title": "Curated Closest Work", "locator": "https://example.org/s2", "reading_scope": "abstract"},
    )["id"]
    ws.add_record("p1", kind="screening", data={"source_id": s2, "decision": "include", "rationale": "Promoted via curation"})
    ws.add_record("p1", kind="source_curation", data={"source_id": s2, "tags": ["closest"], "category": "c2"})
    policy_curated = {
        "clusters": [{"cluster_id": "c2", "min_included_works": 1}],
        "closest_min_verified": 1,
    }
    cov_cur = assess_stage1_coverage(ws, "p1", policy=policy_curated)
    assert "cluster-incomplete:c2" not in cov_cur["blockers"]
    assert "closest-work-unverified" in cov_cur["blockers"]

    # Mutating referenced discovery capture on disk invalidates bounded-complete binding
    (root / "captures" / "cap.txt").write_bytes(b"capture modified")
    cov_stale_cap = assess_stage1_coverage(ws, "p1", policy=policy)
    assert cov_stale_cap["status"] == "incomplete"
    assert "discovery-profile-unreadable" in cov_stale_cap["blockers"]

    # Mutating discovery profile JSON on disk must flag unreadable/stale instead of vanishing
    disc_file.write_text('{"completion":{"status":"bounded-complete"}}', encoding="utf-8")
    cov4 = assess_stage1_coverage(ws, "p1", policy=policy)
    assert cov4["status"] == "incomplete"
    assert "discovery-profile-unreadable" in cov4["blockers"]


def test_invalid_direction_review_preserves_distinct_hash_for_waiver_invalidation(tmp_path: Path):
    from research_hub.workspace.stage_gates import assess_project_gates

    root = tmp_path / "ws"
    ws = Workspace(root)
    ws.create_project(id="p1", title="Invalid Review Hash")
    dr_path = ws.project_dir("p1") / "direction_review.json"
    dr_path.write_text("{invalid json v1", encoding="utf-8")
    g1 = assess_project_gates(ws, "p1")
    h1 = g1["direction_review"]["review_sha256"]
    assert isinstance(h1, str) and len(h1) == 64
    dr_path.write_text("{invalid json v2", encoding="utf-8")
    g2 = assess_project_gates(ws, "p1")
    h2 = g2["direction_review"]["review_sha256"]
    assert isinstance(h2, str) and len(h2) == 64 and h2 != h1


def test_structured_research_plan_handles_unreadable_directory(tmp_path: Path):
    from research_hub.design_brief import check_structured_research_plan

    d = tmp_path / "not_a_file.json"
    d.mkdir()
    res = check_structured_research_plan(d)
    assert res["exists"] is True
    assert res["valid"] is False
    assert any("unreadable" in r for r in res["blocking_reasons"])
