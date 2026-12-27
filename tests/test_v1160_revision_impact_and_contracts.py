"""Tests for research-hub v1.16.0 revision-impact, supp-figure sentinel warning, and skill contracts."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

from research_hub.analysis_verifier import verify_analysis
from research_hub.revision_impact import SCHEMA_VERSION, compute_revision_impact

ROOT = Path(__file__).resolve().parents[1]


def _sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_supp_sentinel_warns_and_supp_file_hash_verifies(tmp_path: Path):
    (tmp_path / ".research").mkdir()
    (tmp_path / ".paper").mkdir()
    (tmp_path / "supp").mkdir()
    (tmp_path / ".research" / "project_manifest.yml").write_text("project:\n  id: supp-proj\n", encoding="utf-8")
    (tmp_path / ".paper" / "claims.yml").write_text("claims:\n  - id: C1\n    text: Demo\n", encoding="utf-8")
    (tmp_path / ".paper" / "figures.yml").write_text(
        "figures:\n  - id: FigS1\n    file: embedded-in-supporting-information\n    supports_claims: [C1]\n",
        encoding="utf-8",
    )
    rep = verify_analysis(tmp_path)
    assert any(f["code"] == "FIGURES.UNHASHED_SUPP_SENTINEL" for f in rep["findings"])

    sfig = tmp_path / "supp" / "figS1.pdf"
    sfig.write_bytes(b"%PDF-1.4\n%%EOF\n")
    # MF5: supp_file WITHOUT figure_sha256 MUST still warn FIGURES.UNHASHED_SUPP_SENTINEL
    (tmp_path / ".paper" / "figures.yml").write_text(
        "figures:\n  - id: FigS1\n    file: embedded-in-supporting-information\n    supp_file: supp/figS1.pdf\n    supports_claims: [C1]\n",
        encoding="utf-8",
    )
    rep_nohash = verify_analysis(tmp_path)
    assert any(f["code"] == "FIGURES.UNHASHED_SUPP_SENTINEL" for f in rep_nohash["findings"])

    (tmp_path / ".paper" / "figures.yml").write_text(
        f"figures:\n  - id: FigS1\n    file: embedded-in-supporting-information\n    supp_file: supp/figS1.pdf\n    figure_sha256: {_sha256(sfig)}\n    supports_claims: [C1]\n",
        encoding="utf-8",
    )
    rep_ok = verify_analysis(tmp_path)
    assert not any(f["code"] in {"FIGURES.UNHASHED_SUPP_SENTINEL", "FIGURES.HASH_MISMATCH"} for f in rep_ok["findings"])


def test_revision_impact_mf3_missing_audit_and_mf4_transitive_chain(tmp_path: Path):
    # MF3: missing audit returns ok=False and records error
    missing = compute_revision_impact(tmp_path)
    assert missing["ok"] is False and missing["audit_loaded"] is False and missing["errors"]

    # MF4: train.csv -> run_a -> features.csv -> run_b -> claim C2 & figure via source_data
    (tmp_path / ".research" / "runs").mkdir(parents=True)
    (tmp_path / ".paper").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "results").mkdir()
    (tmp_path / ".research" / "project_manifest.yml").write_text("project:\n  id: chain-test\n", encoding="utf-8")
    train_p = tmp_path / "data" / "train.csv"
    train_p.write_text("id,x\n1,2\n", encoding="utf-8")
    feat_p = tmp_path / "results" / "features.csv"
    feat_p.write_text("id,f\n1,3\n", encoding="utf-8")
    out_p = tmp_path / "results" / "final.json"
    out_p.write_text(json.dumps({"n": 1, "metrics": {"auc": 0.8}}), encoding="utf-8")
    (tmp_path / ".research" / "runs" / "run_a.json").write_text(json.dumps({
        "run_id": "run_a", "status": "completed",
        "inputs": [{"path": "data/train.csv", "sha256": _sha256(train_p)}],
        "outputs": [{"path": "results/features.csv", "sha256": _sha256(feat_p)}],
    }), encoding="utf-8")
    (tmp_path / ".research" / "runs" / "run_b.json").write_text(json.dumps({
        "run_id": "run_b", "status": "completed",
        "inputs": [{"path": "results/features.csv", "sha256": _sha256(feat_p)}],
        "outputs": [{"path": "results/final.json", "sha256": _sha256(out_p)}],
    }), encoding="utf-8")
    (tmp_path / ".paper" / "claims.yml").write_text("claims:\n  - id: C2\n    text: final\n    run_ids: [run_b]\n", encoding="utf-8")
    (tmp_path / ".paper" / "figures.yml").write_text("figures:\n  - id: FigChain\n    file: results/final.json\n    source_data:\n      - path: results/final.json\n", encoding="utf-8")
    (tmp_path / ".research" / "analysis_audit.json").write_text(json.dumps(verify_analysis(tmp_path)), encoding="utf-8")

    train_p.write_text("id,x\n1,99\n", encoding="utf-8")
    ri = compute_revision_impact(tmp_path)
    assert ri["ok"] is True
    assert "run_a" in ri["affected_runs"] and "run_b" in ri["affected_runs"]
    assert "C2" in ri["affected_claims"]
    assert "FigChain" in ri["affected_figures"]


def test_revision_impact_traces_stale_input_to_run_claim_figure(tmp_path: Path):
    (tmp_path / ".research" / "runs").mkdir(parents=True)
    (tmp_path / ".paper").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "results").mkdir()
    (tmp_path / ".research" / "project_manifest.yml").write_text("project:\n  id: rev-test\n", encoding="utf-8")
    csv_p = tmp_path / "data" / "train.csv"
    csv_p.write_text("id,val\n1,0.5\n2,0.8\n", encoding="utf-8")
    res_p = tmp_path / "results" / "main.json"
    res_p.write_text(json.dumps({"n": 2, "metrics": {"auc": 0.9}}), encoding="utf-8")
    (tmp_path / ".research" / "runs" / "run_01.json").write_text(
        json.dumps({
            "run_id": "run_01",
            "status": "completed",
            "inputs": [{"path": "data/train.csv", "sha256": _sha256(csv_p)}],
            "outputs": [{"path": "results/main.json", "sha256": _sha256(res_p)}],
        }),
        encoding="utf-8",
    )
    (tmp_path / ".paper" / "claims.yml").write_text("claims:\n  - id: C1\n    text: AUC=0.9\n    run_ids: [run_01]\n", encoding="utf-8")
    (tmp_path / ".paper" / "figures.yml").write_text(
        "figures:\n  - id: FigS1\n    file: embedded-in-supporting-information\n    supports_claims: [C1]\n",
        encoding="utf-8",
    )
    audit_rep = verify_analysis(tmp_path)
    (tmp_path / ".research" / "analysis_audit.json").write_text(json.dumps(audit_rep), encoding="utf-8")

    # Mutate dataset and add untracked file
    csv_p.write_text("id,val\n1,0.5\n2,0.8\n3,0.9\n", encoding="utf-8")
    (tmp_path / "data" / "extra.csv").write_text("id,val\n9,0.1\n", encoding="utf-8")

    ri = compute_revision_impact(tmp_path)
    assert ri["schema_version"] == SCHEMA_VERSION
    assert "data/train.csv" in ri["stale_inputs"]
    assert "run_01" in ri["affected_runs"]
    assert "C1" in ri["affected_claims"]
    assert "FigS1" in ri["affected_figures"]
    assert "FigS1" in ri["unhashed_supp_sentinels"]
    assert ri["rebuttal_sync_actions"]


def test_skills_data_parity_and_orchestrator_not_clause():
    rel_paths = [
        "research-analysis-verifier/SKILL.md",
        "research-analysis-verifier/references/domain-packs.md",
        "paper-memory-builder/SKILL.md",
        "research-workflow-orchestrator/SKILL.md",
        "gap-to-topic/SKILL.md",
        "research-design-helper/SKILL.md",
    ]
    for rel in rel_paths:
        assert (ROOT / "skills" / rel).read_bytes() == (ROOT / "src" / "research_hub" / "skills_data" / rel).read_bytes(), rel
    rwo = (ROOT / "skills" / "research-workflow-orchestrator" / "SKILL.md").read_text(encoding="utf-8")
    assert "NOT for single-step tasks" in rwo.split("---", 2)[1]
    assert "APPROVE <action_hash_prefix>" not in rwo
    approval = " ".join(rwo.split())
    assert "verified signed policy checkpoint for this gate and exact action hash" in approval
    assert "research-hub workflow decide --interactive " in approval
    assert "`accept <exact-action-hash>` at a local TTY" in approval
    assert "A chat reply, hash prefix or actor label cannot authorize the action." in approval
