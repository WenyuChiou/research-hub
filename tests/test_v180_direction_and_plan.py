"""Tests for v1.8.0 5-axis Stage 2 direction review and Stage 3 research plan validation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from research_hub.design_brief import check_structured_research_plan, validate_structured_research_plan
from research_hub.direction_review import (
    DirectionReviewError,
    FIVE_AXES,
    check_five_axis_review,
    validate_five_axis_review,
)


def _valid_five_axis_payload(disposition: str = "recommend") -> dict:
    checks = {
        axis: {
            "status": "assessed",
            "score": 2,
            "rationale": f"{axis} verified with workspace sources.",
            "evidence_ids": ["ev-1"],
            "blocking": False,
            "next_check": None,
        }
        for axis in FIVE_AXES
    }
    return {
        "kind": "Stage2Check",
        "schema_version": "1.0.0",
        "event_id": "evt-1",
        "candidate_id": "cand-1",
        "candidate_version": 1,
        "packet_sha256": "a" * 64,
        "checks": checks,
        "disposition": disposition,
        "reason": "All applicable axes satisfied.",
        "next_step": "Proceed to design." if disposition in {"revise", "park"} else None,
        "scope_change_requested": False,
    }


def _valid_research_plan() -> dict:
    return {
        "kind": "Stage3ResearchPlan",
        "schema_version": "1.1.0",
        "plan_id": "plan-1",
        "version": 1,
        "source_manifest_sha256": "b" * 64,
        "selected_candidates": [{"candidate_id": "cand-1", "candidate_version": 1}],
        "questions": [
            {
                "question_ref": "q1",
                "candidate_id": "cand-1",
                "candidate_version": 1,
                "question_id": "Q1",
                "text": "Does X improve flood risk calibration?",
                "priority": "core",
                "gap_ids": ["gap-1"],
                "intended_claim": "Bounded improvement on benchmark watersheds.",
            }
        ],
        "question_plans": [
            {
                "question_ref": "q1",
                "evidence_needed": "Paired holdout calibration runs",
                "measurement": "KGE and RMSE delta",
                "claim_boundary": "Limited to tested gauges",
                "resource_uses": [
                    {
                        "resource_id": "res-1",
                        "purpose": "Hydrological records",
                        "fit_rationale": "Matches daily timestep requirement",
                        "status": "available",
                    }
                ],
                "design_ids": ["des-1"],
                "analysis_ids": ["ana-1"],
                "result_ids": ["reslt-1"],
                "blockers": [],
                "minimum_deliverable": "Verified table and calibration plot",
            }
        ],
        "designs": [
            {
                "design_id": "des-1",
                "question_refs": ["q1"],
                "family": "quasi-experimental comparison",
                "procedure": "Run baseline vs proposed model on split years.",
                "comparisons": {
                    "status": "applicable",
                    "description": "Baseline uncalibrated model",
                    "reason": "Direct comparator",
                },
                "credibility_checks": ["Out-of-sample split verification"],
                "failure_conditions": ["Convergence failure across seeds"],
                "stop_conditions": ["RMSE degrades > 10% on validation split"],
            }
        ],
        "analyses": [
            {
                "analysis_id": "ana-1",
                "question_refs": ["q1"],
                "design_ids": ["des-1"],
                "method": "Paired bootstrap difference",
                "criteria": ["95% CI excludes zero"],
                "uncertainty": "Gauge measurement error and short record length",
                "limitations": "Does not cover snowmelt regimes",
            }
        ],
        "results": [
            {
                "result_id": "reslt-1",
                "question_refs": ["q1"],
                "analysis_ids": ["ana-1"],
                "artifact": "outputs/calibration.csv",
                "status": "not-run",
                "observed_value": None,
                "interpretation": {
                    "supports": "Consistent positive KGE delta across gauges.",
                    "contradicts": "Negative or null delta across gauges.",
                    "inconclusive": "Wide CI overlapping zero.",
                },
            }
        ],
        "resources": [
            {
                "resource_id": "res-1",
                "origin": "stage2",
                "availability": "available",
                "access_conditions": "Public local CSV copy",
                "fitness": "Daily series verified 2010-2020",
                "scale_basis": "10 gauges",
                "minimum": "5 gauges",
                "standard": "10 gauges",
                "uncertainties": [],
            }
        ],
        "milestones": [
            {
                "milestone_id": "m1",
                "description": "Run baseline and proposed evaluations",
                "depends_on": [],
                "design_ids": ["des-1"],
                "duration_basis": "Single batch run",
                "deliverable": "outputs/calibration.csv",
            }
        ],
        "unknowns": [
            {
                "description": "Check station missing-value rate before final run",
                "question_refs": ["q1"],
                "resolution": "Run completeness check",
                "blocking": False,
                "unknown_id": "unk-1",
                "kind": "material-fit",
                "resolve_before": "plan-review",
                "resource_ids": ["res-1"],
                "owner": "researcher",
                "resolution_evidence_needed": "Missing rate summary",
                "recheck_trigger": "Source CSV updated",
                "fallback": "Exclude incomplete station",
                "scope_change_required": False,
                "disposition": "deferred",
            }
        ],
        "execution_authorized": False,
        "condition_dispositions": [
            {
                "condition_ref": "cond-1",
                "source_sha256": "c" * 64,
                "question_refs": ["q1"],
                "interpretation": "Restrict claims to rain-dominated basins.",
                "disposition": "planned",
                "response": "Encoded in claim_boundary.",
                "unknown_ids": ["unk-1"],
            }
        ],
    }


def test_five_axis_direction_review_contracts(tmp_path: Path):
    valid = _valid_five_axis_payload("recommend")
    res = validate_five_axis_review(valid, valid_evidence_ids={"ev-1"})
    assert res["eligible_for_design"] is True
    assert res["execution_authorized"] is False
    assert res["semantic_assessment"] == "not-performed"

    # Recommend blocked by score=1 on an applicable axis
    bad_score = _valid_five_axis_payload("recommend")
    bad_score["checks"]["execution"]["score"] = 1
    with pytest.raises(DirectionReviewError, match="recommendation-not-sufficient-for-design"):
        validate_five_axis_review(bad_score)

    # Reject requires >=1 score=0 with evidence
    bad_reject = _valid_five_axis_payload("reject")
    with pytest.raises(DirectionReviewError, match="reject-assessed-negative-evidence-required"):
        validate_five_axis_review(bad_reject)
    bad_reject["checks"]["materials"]["score"] = 0
    assert validate_five_axis_review(bad_reject)["disposition"] == "reject"

    # File-based duplicate key and nonfinite JSON rejection
    p = tmp_path / "review.json"
    p.write_text('{"a": 1, "a": 2}', encoding="utf-8")
    with pytest.raises(DirectionReviewError, match="duplicate-object-key"):
        check_five_axis_review(p)

    p.write_text(json.dumps(valid), encoding="utf-8")
    file_res = check_five_axis_review(p)
    assert file_res["eligible_for_design"] is True
    assert len(file_res["review_sha256"]) == 64


def test_structured_research_plan_v1_1_validation(tmp_path: Path):
    plan = _valid_research_plan()
    res = validate_structured_research_plan(plan)
    assert res["valid"] is True
    assert res["ready_for_execution_gate"] is True
    assert res["execution_authorized"] is False

    # Cross-ID check catches missing design reference
    broken = _valid_research_plan()
    broken["question_plans"][0]["design_ids"] = ["des-missing"]
    res_broken = validate_structured_research_plan(broken)
    assert res_broken["valid"] is False
    assert any("des-missing" in msg for msg in res_broken["blocking_reasons"])

    # Cycle detection across milestones
    cyclic = _valid_research_plan()
    cyclic["milestones"].append(
        {
            "milestone_id": "m2",
            "description": "Second step",
            "depends_on": ["m1"],
            "design_ids": ["des-1"],
            "duration_basis": "Followup",
            "deliverable": "out2",
        }
    )
    cyclic["milestones"][0]["depends_on"] = ["m2"]
    res_cyclic = validate_structured_research_plan(cyclic)
    assert res_cyclic["valid"] is False
    assert any("cycle" in msg for msg in res_cyclic["blocking_reasons"])

    # Blocking unresolved unknown blocks execution gate while staying schema-valid
    blocked = _valid_research_plan()
    blocked["unknowns"][0]["blocking"] = True
    blocked["unknowns"][0]["disposition"] = "unresolved"
    res_blocked = validate_structured_research_plan(blocked)
    assert res_blocked["valid"] is True
    assert res_blocked["ready_for_execution_gate"] is False
    assert len(res_blocked["blocking_unknowns"]) == 1

    # File-based check
    plan_file = tmp_path / "research_plan.json"
    plan_file.write_text(json.dumps(plan), encoding="utf-8")
    checked = check_structured_research_plan(plan_file)
    assert checked["exists"] is True
    assert checked["ready_for_execution_gate"] is True
    assert len(checked["sha256"]) == 64

    # Declared question_plans[].blockers must block execution readiness
    qblocked = _valid_research_plan()
    qblocked["question_plans"][0]["blockers"] = ["Awaiting sensor access approval"]
    res_qblocked = validate_structured_research_plan(qblocked)
    assert res_qblocked["valid"] is True
    assert res_qblocked["ready_for_execution_gate"] is False
    assert len(res_qblocked["question_blockers"]) == 1

    # Deep milestone chain (1100+ nodes) must not hit RecursionError
    from research_hub.design_brief import _has_cycle

    chain = {f"m{i}": ([f"m{i - 1}"] if i > 0 else []) for i in range(1100)}
    assert _has_cycle(chain) is False
    chain["m0"] = ["m1099"]
    assert _has_cycle(chain) is True
