"""v1.5.0 Stage 4–6 remediation tests: workflow boundaries, brief stage-readiness,
delegate scope confinement, portable run receipts, typed claims/figures reciprocity,
workspace routing/polling/controlled export, hook status propagation, and decision preview."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import zipfile
from types import SimpleNamespace
from pathlib import Path

import pytest
import yaml

from research_hub import llm_cli
from research_hub.cli import build_parser
from research_hub.context_cli import context_audit
from research_hub.design_brief import check_design_brief_readiness
from research_hub.paper_memory import cli_check_claims, cli_check_figures, validate_claims_file, validate_figures_file
from research_hub.run_provenance import (
    capture_tree_snapshot,
    dispose_candidate_paths,
    record_run_receipt,
    stage_isolated_workspace,
    verify_delegate_scope,
    verify_run_receipts,
)
from research_hub.workflow_runtime import (
    _LOCAL_TTY_CONFIRMATION,
    WorkflowContractError,
    decide_workflow,
    initialize_workflow,
    load_state,
    prepare_external_action,
    prepare_gated_action,
    record_external_result,
    resume_workflow,
    validate_state_document,
)
from research_hub.workspace.actions import ActionService
from research_hub.workspace.agent_chat import WorkspaceAgentBridge
from research_hub.workspace.core import Workspace, digest, file_hash
from research_hub.workspace.tasks import TaskService, _LOCAL_HUMAN


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_workflow_prepare_gated_action_and_resume_boundary(tmp_path: Path) -> None:
    state_path = Path(initialize_workflow(tmp_path, workflow_id="wf-gate")["state_path"])
    action = {
        "action_id": "run-pilot",
        "tool": "python",
        "mode": "write",
        "scope": ["scripts/run_pilot.py"],
        "input_hashes": ["a" * 64],
        "parameters_hash": "b" * 64,
        "validation_contract": "pytest passes",
    }
    with pytest.raises(WorkflowContractError, match="complete action payload"):
        prepare_gated_action(state_path, {**action, "action_hash": "c" * 64}, gate="experiment_authorization")

    # Preparing experiment_authorization without a confirmatory design_brief.md fails closed!
    with pytest.raises(WorkflowContractError, match="canonical design_brief.md"):
        prepare_gated_action(state_path, action, gate="experiment_authorization")

    confirmatory_brief = tmp_path / ".research" / "design_brief.md"
    confirmatory_brief.write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n"
        "**Sharpened RQ**: Does pilot model outperform baseline?\n"
        "**Falsification condition**: Held-out accuracy < baseline.\n\n"
        "## 3. Identifiability\nStratified split.\n\n"
        "## 4. Validation plan\nSeeded baseline + ablation.\n",
        encoding="utf-8",
    )

    prep = prepare_gated_action(state_path, action, gate="experiment_authorization")
    assert prep["state"]["status"] == "waiting_for_human"
    action_hash = prep["action_hash"]

    # Removing or downgrading the confirmatory brief between prepare and accept fails decide_workflow!
    saved_brief = confirmatory_brief.read_text(encoding="utf-8")
    confirmatory_brief.unlink()
    with pytest.raises(WorkflowContractError, match="canonical design_brief.md"):
        decide_workflow(
            state_path,
            outcome="accept",
            actor="human:lead",
            rationale="Attempt accept after brief removal",
            action_hash=action_hash,
            _local_confirmation=_LOCAL_TTY_CONFIRMATION,
        )
    confirmatory_brief.write_text(saved_brief, encoding="utf-8")

    # Mutate pending scope between preview and accept -> decide_workflow must fail closed!
    pre_tamper = load_state(state_path)
    pre_tamper["pending_action"]["scope"] = ["src/secret.py"]
    state_path.write_text(yaml.safe_dump(pre_tamper, sort_keys=False), encoding="utf-8")
    with pytest.raises(WorkflowContractError, match="envelope hash mismatch"):
        decide_workflow(
            state_path,
            outcome="accept",
            actor="human:lead",
            rationale="Accept stale hash",
            action_hash=action_hash,
            _local_confirmation=_LOCAL_TTY_CONFIRMATION,
        )
    pre_tamper["pending_action"]["scope"] = ["scripts/run_pilot.py"]
    state_path.write_text(yaml.safe_dump(pre_tamper, sort_keys=False), encoding="utf-8")

    blocked = resume_workflow(state_path)
    assert blocked["ok"] is False
    assert blocked["resumed"] is False
    assert blocked["reason"] == "human_decision_required"
    assert load_state(state_path)["status"] == "waiting_for_human"

    decide_workflow(
        state_path,
        outcome="accept",
        actor="human:lead",
        rationale="Bounded pilot approved",
        action_hash=action_hash,
        _local_confirmation=_LOCAL_TTY_CONFIRMATION,
    )
    # Tamper pending scope after acceptance -> resume must fail closed.
    tampered = load_state(state_path)
    tampered["status"] = "waiting_for_human"
    tampered["pending_action"]["scope"] = ["src/unapproved.py"]
    state_path.write_text(yaml.safe_dump(tampered, sort_keys=False), encoding="utf-8")
    assert resume_workflow(state_path)["reason"] == "human_decision_required"

    # Legacy decision missing preview_hash or mismatched action_hash != preview_hash cannot satisfy resume.
    no_preview = load_state(state_path)
    no_preview["pending_action"]["scope"] = ["scripts/run_pilot.py"]
    no_preview["decisions"][-1]["preview_hash"] = None
    state_path.write_text(yaml.safe_dump(no_preview, sort_keys=False), encoding="utf-8")
    assert resume_workflow(state_path)["reason"] == "human_decision_required"

    mismatched_action = load_state(state_path)
    mismatched_action["decisions"][-1]["preview_hash"] = action_hash
    mismatched_action["decisions"][-1]["action_hash"] = "0" * 64
    state_path.write_text(yaml.safe_dump(mismatched_action, sort_keys=False), encoding="utf-8")
    assert resume_workflow(state_path)["reason"] == "human_decision_required"

    # Exact matching action_hash == preview_hash == envelope_hash lets resume succeed.
    restored = load_state(state_path)
    restored["decisions"][-1]["action_hash"] = action_hash
    restored["decisions"][-1]["preview_hash"] = action_hash
    state_path.write_text(yaml.safe_dump(restored, sort_keys=False), encoding="utf-8")
    resumed = resume_workflow(state_path)
    assert resumed["ok"] is True
    assert resumed["resumed"] is True
    assert resumed["state"]["status"] == "running"


def test_stop_decisions_preserve_external_action_reconciliation(tmp_path: Path) -> None:
    rev_dir = tmp_path / "revise"
    rev_state = Path(initialize_workflow(rev_dir, workflow_id="wf-rev")["state_path"])
    ext_hash = prepare_external_action(
        rev_state, {"action_id": "zot-write", "tool": "zotero", "mode": "write", "scope": ["col:1"]}
    )["action_hash"]
    gated_hash = prepare_gated_action(
        rev_state,
        {
            "action_id": "next-step",
            "tool": "codex",
            "mode": "write",
            "scope": ["scripts/a.py"],
            "input_hashes": [],
            "parameters_hash": "d" * 64,
            "validation_contract": "compile",
        },
        gate="external_write",
    )["action_hash"]
    decide_workflow(rev_state, outcome="revise", actor="human:lead", rationale="hold", action_hash=gated_hash)
    after_revise = load_state(rev_state)
    assert after_revise["pending_external_action"]["action_hash"] == ext_hash
    assert after_revise["recovery_status"] == "reconcile_required"

    # Unrelated blocked attempt without unresolved_external_action prefix must not confuse reconciliation.
    cancel_dir = tmp_path / "cancel"
    cancel_state = Path(initialize_workflow(cancel_dir, workflow_id="wf-cancel")["state_path"])
    unrelated_hash = "9" * 64
    doc = load_state(cancel_state)
    doc["attempt_history"].append(
        {
            "action_hash": unrelated_hash,
            "attempt": 1,
            "status": "blocked",
            "recorded_at": "2026-11-28T00:00:00Z",
            "evidence_refs": ["local:unrelated-failure"],
        }
    )
    cancel_state.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    ext_cancel = prepare_external_action(
        cancel_state, {"action_id": "nlm-upload", "tool": "notebooklm", "mode": "write", "scope": ["nb:1"]}
    )["action_hash"]
    gated_cancel = prepare_gated_action(
        cancel_state,
        {
            "action_id": "stop-here",
            "tool": "codex",
            "mode": "write",
            "scope": ["scripts/b.py"],
            "input_hashes": [],
            "parameters_hash": "e" * 64,
            "validation_contract": "check",
        },
        gate="external_write",
    )["action_hash"]
    decide_workflow(
        cancel_state, outcome="cancel", actor="human:lead", rationale="stop", action_hash=gated_cancel
    )
    cancelled = load_state(cancel_state)
    assert cancelled["status"] == "cancelled"
    assert cancelled["pending_external_action"] is None
    assert cancelled["recovery_status"] == "reconcile_required"

    with pytest.raises(WorkflowContractError, match="does not match"):
        record_external_result(cancel_state, action_hash=unrelated_hash, result_ref="bad")

    reconciled = record_external_result(
        cancel_state, action_hash=ext_cancel, result_ref="nlm:uploaded:source-9"
    )
    assert reconciled["ok"] is True
    assert reconciled["state"]["recovery_status"] == "recovered"
    assert reconciled["state"]["external_write_ledger"][-1]["result_ref"] == "nlm:uploaded:source-9"


def test_validate_state_checks_verified_write_grounding_and_project_scoping(tmp_path: Path) -> None:
    research_dir = tmp_path / ".research"
    alpha_dir = research_dir / "projects" / "alpha"
    beta_dir = research_dir / "projects" / "beta"
    alpha_dir.mkdir(parents=True)
    beta_dir.mkdir(parents=True)

    ready_brief = (
        "---\nstatus: reviewed\nplaceholder_segments: []\n---\n\n"
        "## 1. Question\n**Sharpened RQ**: Does model X improve calibration?\n"
        "**Falsification condition**: Fails if delta < 0.05.\n\n"
        "## 3. Identifiability\nStratified split.\n\n"
        "## 4. Validation plan\nLogit baseline.\n"
    )
    (beta_dir / "design_brief.md").write_text(ready_brief, encoding="utf-8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "design_brief.md").write_text(ready_brief, encoding="utf-8")
    draft_brief = "---\nstatus: draft\nplaceholder_segments: [2]\n---\n\n## 1. Question\n**Sharpened RQ**: _TODO_\n"
    (alpha_dir / "design_brief.md").write_text(draft_brief, encoding="utf-8")

    init = initialize_workflow(
        tmp_path,
        workflow_id="workspace-alpha",
        state_path=alpha_dir / "workflow_state.yml",
    )
    state_path = Path(init["state_path"])
    doc = load_state(state_path)

    # Declined non-scope decision + blocked attempt + unverified non-JSON ref cannot ground write!
    doc["current_stage"] = "write"
    doc["decisions"] = [
        {
            "action_id": "exp-declined",
            "action_hash": "a" * 64,
            "gate": "experiment_authorization",
            "outcome": "decline",
            "scope": [".research/"],
            "parameters_hash": "b" * 64,
            "resource_bounds": {},
            "decided_at": "2026-11-28T00:00:00Z",
            "decided_by": "human:lead",
            "rationale": "Rejected run",
            "authorization_source": "direct_human_stop",
        }
    ]
    doc["attempt_history"] = [
        {
            "action_hash": "c" * 64,
            "attempt": 1,
            "status": "blocked",
            "recorded_at": "2026-11-28T00:00:00Z",
        }
    ]
    doc["evidence_packet_refs"] = ["opaque-nonexistent-token"]
    assert any(f["path"] == "$.current_stage" for f in validate_state_document(doc))

    # Successful discover action with empty outputs cannot ground write or release!
    doc_discover = load_state(state_path)
    doc_discover["current_stage"] = "write"
    doc_discover["actions"] = [
        {
            "action_id": "search-lit",
            "action_hash": "d" * 64,
            "stage": "discover",
            "tool": "openalex",
            "mode": "read_only",
            "scope": ["lit"],
            "input_hashes": [],
            "max_attempts": 1,
            "validation_contract": "list papers",
            "attempts": [
                {
                    "number": 1,
                    "started_at": "2026-11-28T00:00:00Z",
                    "finished_at": "2026-11-28T00:01:00Z",
                    "status": "success",
                    "outputs": [],
                    "validation_result": "ok",
                }
            ],
        }
    ]
    doc_discover["actions"][0]["attempts"][0]["outputs"] = []
    assert any(f["path"] == "$.current_stage" for f in validate_state_document(doc_discover))

    # Successful execute attempt naming a nonexistent output on disk fails disk-aware write/release!
    doc_nonexistent = load_state(state_path)
    doc_nonexistent["current_stage"] = "write"
    doc_nonexistent["actions"] = [
        {
            "action_id": "run-ghost",
            "action_hash": "e" * 64,
            "stage": "execute",
            "tool": "python",
            "mode": "write",
            "scope": ["scripts/run.py"],
            "input_hashes": [],
            "max_attempts": 1,
            "validation_contract": "wrote outputs",
            "attempts": [
                {
                    "number": 1,
                    "started_at": "2026-11-28T00:00:00Z",
                    "finished_at": "2026-11-28T00:01:00Z",
                    "status": "success",
                    "outputs": ["outputs/nonexistent.csv"],
                    "validation_result": "ok",
                }
            ],
        }
    ]
    # Nested workflow ownership must ignore corrupt [], mismatched run_id, or mismatched project_id receipts.
    alpha_runs = alpha_dir / "runs"
    alpha_runs.mkdir(parents=True, exist_ok=True)
    (alpha_runs / "R_BAD.json").write_text("[]", encoding="utf-8")
    (alpha_runs / "R1.json").write_text(
        json.dumps({"run_id": "R9", "project_id": "alpha", "outputs": [{"path": "outputs/metrics.csv"}]}),
        encoding="utf-8",
    )
    (alpha_runs / "R_BETA.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "R_BETA",
                "project_id": "beta",
                "archetype": "empirical",
                "design_revision": {"plan_version": 1, "classification": "exploratory"},
                "execution": {"status": "completed", "command_or_procedure": "py"},
                "inputs": [],
                "controls": {},
                "outputs": [{"path": "outputs/metrics.csv"}],
                "recorded_at": "2026-11-28T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    doc_nested_write = load_state(state_path)
    doc_nested_write["current_stage"] = "write"
    doc_nested_write["artifacts"] = [
        {"path": "outputs/metrics.csv", "stage": "execute", "sha256": _sha256_text("rmse\n0.2\n"), "created_at": "2026-11-28T00:00:00Z"}
    ]
    assert any("not linked to the selected project's runs" in f["message"] for f in validate_state_document(doc_nested_write, state_path=state_path))

    assert any(
        f["path"] == "$.current_stage"
        for f in validate_state_document(doc_nonexistent, state_path=state_path)
    )

    # Decoy docs/design_brief.md AND unowned shared workspace artifacts must be rejected for nested alpha;
    # owned project artifacts still undergo strict sha256 checking.
    unowned_csv = tmp_path / "outputs" / "metrics.csv"
    unowned_csv.parent.mkdir(parents=True)
    unowned_csv.write_text("rmse\n0.2\n", encoding="utf-8")
    owned_csv = alpha_dir / "metrics.csv"
    owned_csv.write_text("rmse\n0.2\n", encoding="utf-8")
    doc["current_stage"] = "execute"
    doc["artifacts"] = [
        {
            "path": "docs/design_brief.md",
            "stage": "design",
            "sha256": _sha256_text(ready_brief),
            "created_at": "2026-11-28T00:00:00Z",
        },
        {
            "path": "outputs/metrics.csv",
            "stage": "execute",
            "sha256": _sha256_text("rmse\n0.2\n"),
            "created_at": "2026-11-28T00:00:00Z",
        },
        {
            "path": ".research/projects/alpha/metrics.csv",
            "stage": "execute",
            "sha256": "0" * 64,
            "created_at": "2026-11-28T00:00:00Z",
        },
    ]
    findings = validate_state_document(doc, state_path=state_path)
    msgs = [f["message"] for f in findings]
    assert any("canonical design_brief.md" in m for m in msgs)
    assert any("not linked to the selected project's runs" in m for m in msgs)
    assert any("post-design artifact sha256 mismatch" in m for m in msgs)
    assert any("not ready for downstream execution" in m for m in msgs)


def test_design_brief_stage_readiness_missing_sections_formal_and_fences(tmp_path: Path) -> None:
    brief = tmp_path / "design_brief.md"
    # Missing §3 and §4 entirely must fail confirmatory readiness even if §1 RQ & Falsification exist!
    brief.write_text(
        "---\nstatus: reviewed\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n"
        "**Central Theorem**: Every finite DAG admits topological ordering.\n"
        "```markdown\n_TODO_ inside fenced snippet ignored\n```\n"
        "**Falsification condition**: Counterexample DAG.\n",
        encoding="utf-8",
    )
    scaffold = check_design_brief_readiness(brief, target_stage="scaffold")
    assert scaffold["ready_for_downstream"] is True
    assert scaffold["ready_for_confirmatory"] is False

    conf = check_design_brief_readiness(brief, target_stage="confirmatory")
    assert conf["ready_for_downstream"] is False
    assert any("§3 Identifiability section is missing" in r for r in conf["blocking_reasons"])
    assert any("§4 Validation plan section is missing" in r for r in conf["blocking_reasons"])

    # Bare "not-applicable:" and placeholder "not-applicable: TODO determine later" both fail!
    for bad_na_text in (
        "## 3. Identifiability\nnot-applicable:\n\n## 4. Validation plan\nnot-applicable:\n",
        "## 3. Identifiability\nnot-applicable: TODO determine later\n\n## 4. Validation plan\nnot-applicable: TBD soon\n",
    ):
        brief.write_text(
            "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
            "## 1. Research Question\n"
            "**Central Theorem**: Every finite DAG admits topological ordering.\n"
            "**Falsification condition**: Counterexample finite DAG.\n\n"
            + bad_na_text,
            encoding="utf-8",
        )
        assert check_design_brief_readiness(brief, target_stage="confirmatory")["ready_for_confirmatory"] is False

    # Mixed valid line + "not-applicable: TODO determine later" or inline TBD/FIXME in same section must STILL fail!
    for mixed_sec in (
        "## 3. Identifiability\nRandomized split.\nnot-applicable: TODO determine later\n\n## 4. Validation plan\nLogit baseline.\n",
        "## 3. Identifiability\nRandomized split.\nThe threshold is TBD pending calibration.\n\n## 4. Validation plan\n| Check | Note |\n|---|---|\n| B1 | inline FIXME |\n",
    ):
        brief.write_text(
            "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
            "## 1. Research Question\n"
            "**Central Theorem**: Every finite DAG admits topological ordering.\n"
            "**Falsification condition**: Counterexample finite DAG.\n\n"
            + mixed_sec,
            encoding="utf-8",
        )
        assert check_design_brief_readiness(brief, target_stage="confirmatory")["ready_for_confirmatory"] is False

    # Falsification condition containing TBD, not-applicable: _TBD_, and fenced §§3-4 all fail!
    for bad_conf_body in (
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: TBD\n\n## 3. Identifiability\nRandomized split.\n\n## 4. Validation plan\nLogit baseline.\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nnot-applicable: comparator is _TBD_\n\n## 4. Validation plan\nLogit baseline.\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n```markdown\n## 3. Identifiability\nExample\n\n## 4. Validation plan\nExample\n```\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n````markdown\n```markdown\nexample\n```\n\n## 3. Identifiability\nNested fence example\n\n## 4. Validation plan\nNested fence example\n````\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n```markdown\nexample\n\t```\n\n## 3. Identifiability\nFenced tab-indented closer must keep fence open\n\n## 4. Validation plan\nFenced tab-indented closer must keep fence open\n```\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n\t## 3. Identifiability\nTab-indented code heading\n\n\t## 4. Validation plan\nTab-indented code heading\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n\n    **Falsification condition**: Four-space indented code block cannot count.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\nLogit baseline.\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n- Baseline check\n\n    - TODO\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n- Baseline check\n\n  ### Checks\n\n    - TODO\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n- ```md\n  example\n  ```\n\n    - TODO\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n- Baseline check\n  ```md\n  unclosed inside parent list\n- TODO\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n- Baseline check\n- <!-- editorial note\n- TODO\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n> ```markdown\n> only blockquoted fenced example\n> ```\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n`<!--` TODO: choose a control `-->`\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n[unused]: https://example.org \"Unused link ref\"\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n[unused]: https://example.org/\u00a0foo\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n[a](u \"<!--\") TODO: choose a control [b](v \"-->\")\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n[unused]: C:\\data\\\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n<br>\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n&nbsp;\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n<span\ntitle=\"x\">\n</span>\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n[](https://example.org/validation)\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\nSet threshold: T&#79;DO.\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n[ref]: https://example.org\n[][ref]\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\nT**OD**O\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n[Set threshold][TODO]\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n<style>\nbody { color: red; }\n</style>\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\nLogit calibration.\n<style>.a{}</style> TODO\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\nLogit calibration.\nTO`D`O\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n[od]: https://example.org\nLogit calibration.\nT[OD]O\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\nLogit calibration.\n<!-- draft --> TODO\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n\n### Validation plan\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n\nValidation plan\n---------------\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\n\n> Identifiability\n> ---------------\n\n## 4. Validation plan\nSeeded baseline.\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\n\n- Identifiability\n  ---------------\n\n## 4. Validation plan\nSeeded baseline.\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n> not-applicable: [reason]\n\n## 4. Validation plan\nSeeded baseline.\n",
    ):
        brief.write_text(bad_conf_body, encoding="utf-8")
        assert check_design_brief_readiness(brief, target_stage="confirmatory")["ready_for_confirmatory"] is False

    # Attribute-only TODO, backtick-quoted `<br>`, and post-</style> prose render cleanly and pass!
    for valid_conf_body in (
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n<span title=\"TODO\">Logit baseline.</span>\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n`<br>`\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n[todo]: https://example.org\n[Logit baseline][todo]\n",
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Central Theorem**: Finite DAGs order.\n**Falsification condition**: Counterexample DAG.\n\n## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\n<style>.a{}</style> Valid calibration check.\n",
    ):
        brief.write_text(valid_conf_body, encoding="utf-8")
        assert check_design_brief_readiness(brief, target_stage="confirmatory")["ready_for_confirmatory"] is True

    brief.write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n"
        "**Central Theorem**: Every finite DAG admits topological ordering.\n"
        "**Falsification condition**: Counterexample finite DAG violating topological invariant.\n\n"
        "## 3. Identifiability\nnot-applicable: Pure constructive proof.\n\n"
        "## 4. Validation plan\nnot-applicable: Verified by Lean 4 proof checker exit 0.\n",
        encoding="utf-8",
    )
    ready = check_design_brief_readiness(brief, target_stage="confirmatory")
    assert ready["ready_for_downstream"] is True
    assert ready["ready_for_confirmatory"] is True


def test_run_provenance_scope_confinement_subrepo_and_non_git_fail_closed(tmp_path: Path) -> None:
    # Non-Git directory without before_snapshot must fail closed; __symlink_error__ in snapshot fails closed!
    non_git = tmp_path / "non_git"
    (non_git / "src").mkdir(parents=True)
    (non_git / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    no_inv = verify_delegate_scope(non_git, allowed_paths=["src/"])
    assert no_inv["ok"] is False
    assert no_inv["inventory_error"] is not None
    sym_err_check = verify_delegate_scope(
        non_git,
        allowed_paths=["src/"],
        before_snapshot={"src/link": "__symlink_error__:OSError"},
    )
    assert sym_err_check["ok"] is False
    assert sym_err_check["inventory_error"] is not None

    # Disposing pre-existing file without before_snapshot or untracked git proof refuses deletion.
    refused = dispose_candidate_paths(non_git, paths=["src/a.py"])
    assert refused["removed"] == []
    assert (non_git / "src" / "a.py").exists()

    # Subdirectory git repo checks out-of-scope + protected + untracked broken py.
    repo = tmp_path / "monorepo"
    subproj = repo / "subproj"
    (subproj / "src").mkdir(parents=True)
    (subproj / ".research").mkdir(parents=True)
    (subproj / ".research" / "design_brief.md").write_text("brief\n", encoding="utf-8")
    (subproj / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

    (subproj / "src" / "broken.py").write_text("def bad(:\n", encoding="utf-8")
    (subproj / ".research" / "design_brief.md").write_text("tampered\n", encoding="utf-8")
    report = verify_delegate_scope(
        subproj,
        allowed_paths=["src/"],
        expected_files=["src/broken.py", "src/missing.py"],
    )
    assert report["ok"] is False
    assert ".research/design_brief.md" in report["protected_violations"]
    assert "src/missing.py" in report["missing_expected"]
    assert any(err["path"] == "src/broken.py" for err in report["compile_errors"])

    # Disposal without before_snapshot refuses to delete even untracked ?? files in Git.
    refused_git = dispose_candidate_paths(subproj, paths=["src/broken.py"])
    assert refused_git["removed"] == []
    assert (subproj / "src" / "broken.py").exists()

    disposed = dispose_candidate_paths(
        subproj,
        paths=["src/broken.py", "./src/../src/ok.py", ".research/design_brief.md"],
        before_snapshot={"src/ok.py": _sha256_text("x = 1\n")},
    )
    assert disposed["removed"] == ["src/broken.py"]
    assert not (subproj / "src" / "broken.py").exists()
    assert (subproj / "src" / "ok.py").exists()
    assert (subproj / ".research" / "design_brief.md").exists()

    # Fresh disjoint scratch staging works, excludes .research/, and blocks protected targets even via dotdot.
    scratch = tmp_path / "scratch"
    stage_isolated_workspace(subproj, copy_paths=["src/ok.py"], scratch_dir=scratch)
    assert (scratch / "src" / "ok.py").is_file()
    assert not (scratch / ".research").exists()
    with pytest.raises(ValueError, match="protected"):
        stage_isolated_workspace(subproj, copy_paths=["src/../.research/design_brief.md"], scratch_dir=tmp_path / "scratch2")
    with pytest.raises(ValueError, match="fresh empty"):
        stage_isolated_workspace(subproj, copy_paths=["src/ok.py"], scratch_dir=scratch)


def test_portable_run_receipts_immutability_plan_versioning_and_context_audit_strict(
    tmp_path: Path, capsys
) -> None:
    research_dir = tmp_path / ".research"
    research_dir.mkdir(parents=True)
    data_csv = tmp_path / "data" / "train.csv"
    data_csv.parent.mkdir(parents=True)
    data_csv.write_text("hh,y\n1,0\n2,1\n", encoding="utf-8")
    out1 = tmp_path / "outputs" / "e1.json"
    out1.parent.mkdir(parents=True)
    out1.write_text('{"auc": 0.78}\n', encoding="utf-8")

    (research_dir / "project_manifest.yml").write_text(
        yaml.safe_dump(
            {
                "project_name": "FloodStudy",
                "research_area": "ABM",
                "research_question": "Does LLM agent beat logit by >= 0.05?",
                "current_stage": "experiments",
                "last_updated": "2026-11-28",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    brief = research_dir / "design_brief.md"
    brief.write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Question\n**Sharpened RQ**: Does LLM agent beat logit by >= 0.05?\n"
        "**Falsification condition**: AUC gain < 0.05 on held-out fold.\n\n"
        "## 3. Identifiability\nStratified household split.\n\n"
        "## 4. Validation plan\nLogit baseline + shuffled negative control.\n",
        encoding="utf-8",
    )
    (research_dir / "experiment_matrix.yml").write_text(
        "experiments:\n  - id: E1\n    status: complete\n  - id: E_UNTRACKED\n    status: complete\n",
        encoding="utf-8",
    )
    (research_dir / "data_dictionary.yml").write_text(
        "datasets:\n  - name: train\n    path: data/train.csv\n", encoding="utf-8"
    )
    (research_dir / "run_log.md").write_text("# Run log\n\n- E1 complete.\n", encoding="utf-8")

    # Invalid project_id rejected before any I/O
    with pytest.raises(ValueError, match="Invalid project_id"):
        record_run_receipt(tmp_path, project_id="../evil", run_id="E0", command_or_procedure="py")

    r1 = record_run_receipt(
        tmp_path,
        run_id="E1",
        command_or_procedure="python scripts/run_pilot.py",
        archetype="simulation",
        primary_endpoint="auc_delong",
        seed=42,
        n_repeats=10,
        delegate_model="codex/gpt-5.4",
        experimental_model="gpt-4o-2024-08-06",
        inputs=[{"path": "data/train.csv", "split_role": "test", "entity_key": "hh", "temporal_cutoff": "2024-12-31"}],
        controls={"control_role": "primary", "outcome_polarity": "supporting"},
        outputs=[{"path": "outputs/e1.json", "metric_summary": "AUC=0.78"}],
    )
    assert r1["receipt"]["design_revision"]["classification"] == "confirmatory"

    # Terminal receipt E1 is immutable: retrying under E1 must fail!
    with pytest.raises(ValueError, match="already finalized"):
        record_run_receipt(tmp_path, run_id="E1", command_or_procedure="python scripts/run_pilot.py")

    # Changed seed/command cannot be overridden back to confirmatory without new brief revision!
    out2 = tmp_path / "outputs" / "e2.json"
    out2.write_text('{"auc": 0.61}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="Cannot mark deviated run confirmatory"):
        record_run_receipt(
            tmp_path,
            run_id="E2",
            command_or_procedure="python scripts/run_pilot.py --subgroup coastal",
            classification="confirmatory",
            outputs=[{"path": "outputs/e2.json"}],
        )
    r2 = record_run_receipt(
        tmp_path,
        run_id="E2",
        command_or_procedure="python scripts/run_pilot.py --subgroup coastal",
        archetype="simulation",
        deviation_reason="Explore coastal subgroup",
        controls={"control_role": "ablation", "outcome_polarity": "null"},
        outputs=[{"path": "outputs/e2.json", "metric_summary": "F1=0.61"}],
    )
    assert r2["receipt"]["design_revision"]["classification"] == "exploratory"
    assert r2["receipt"]["design_revision"]["plan_version"] == 2

    # Strict audit flags both E2 missing from matrix AND E_UNTRACKED completed matrix row missing run receipt.
    assert context_audit(SimpleNamespace(vault=str(tmp_path), strict=False), None) == 0
    out_adv = capsys.readouterr().out
    assert "E_UNTRACKED" in out_adv
    assert "E2" in out_adv
    assert context_audit(SimpleNamespace(vault=str(tmp_path), strict=True), None) == 1
    capsys.readouterr()

    # Unknown --project-id never falls back to workspace root and fails closed in strict mode.
    assert context_audit(SimpleNamespace(vault=str(tmp_path), project_id="nonexistent", strict=True), None) == 1
    assert "does not exist" in capsys.readouterr().out

    # Tier label on a complete experiment row must NOT bypass strict brief/receipt enforcement.
    tier_ws = tmp_path / "tier_ws"
    (tier_ws / ".research").mkdir(parents=True)
    (tier_ws / ".research" / "project_manifest.yml").write_text(
        yaml.safe_dump({"project_name": "Tier", "research_area": "ML", "research_question": "Q", "current_stage": "experiments", "last_updated": "2026-11-28"}),
        encoding="utf-8",
    )
    (tier_ws / ".research" / "experiment_matrix.yml").write_text(
        "experiments:\n  - id: E_TIER\n    status: complete\n    tier: T1\n",
        encoding="utf-8",
    )
    assert context_audit(SimpleNamespace(vault=str(tier_ws), strict=True), None) == 1
    assert "E_TIER" in capsys.readouterr().out

    # Closing a started confirmatory receipt with changed procedure/seed cannot remain confirmatory.
    started = record_run_receipt(
        tmp_path,
        run_id="E_MUT",
        command_or_procedure="python scripts/run_pilot.py",
        archetype="simulation",
        status="started",
        primary_endpoint="auc_delong",
        seed=42,
        n_repeats=10,
        delegate_model="codex/gpt-5.4",
        experimental_model="gpt-4o-2024-08-06",
        inputs=[{"path": "data/train.csv", "split_role": "test", "entity_key": "hh", "temporal_cutoff": "2024-12-31"}],
        controls={"control_role": "primary"},
        outputs=[{"path": "outputs/e1.json"}],
    )
    assert started["receipt"]["execution"]["status"] == "started"
    with pytest.raises(ValueError, match="Cannot mark deviated run confirmatory"):
        record_run_receipt(
            tmp_path,
            run_id="E_MUT",
            command_or_procedure="python scripts/run_pilot.py --changed",
            classification="confirmatory",
            inputs=[{"path": "data/train.csv"}],
            outputs=[{"path": "outputs/e1.json"}],
        )

    # Explicitly exploratory started run cannot close as confirmatory even without command drift.
    record_run_receipt(
        tmp_path,
        run_id="E_EXP_START",
        command_or_procedure="python scripts/explore.py",
        classification="exploratory",
        status="started",
        inputs=[{"path": "data/train.csv", "split_role": "train"}],
        outputs=[{"path": "outputs/e2.json"}],
    )
    with pytest.raises(ValueError, match="Cannot promote an exploratory started run"):
        record_run_receipt(
            tmp_path,
            run_id="E_EXP_START",
            command_or_procedure="python scripts/explore.py",
            classification="confirmatory",
            status="completed",
            inputs=[{"path": "data/train.csv", "split_role": "test"}],
            outputs=[{"path": "outputs/e2.json"}],
        )

    # Updating locked brief to a new confirmatory revision allows starting a new confirmatory plan_version!
    brief.write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Question\n**Sharpened RQ**: Does revised LLM agent beat logit by >= 0.08?\n"
        "**Falsification condition**: AUC gain < 0.08 on held-out fold.\n\n"
        "## 3. Identifiability\nStratified household split v2.\n\n"
        "## 4. Validation plan\nLogit baseline + shuffled negative control v2.\n",
        encoding="utf-8",
    )
    r3 = record_run_receipt(
        tmp_path,
        run_id="E3",
        command_or_procedure="python scripts/run_pilot_v2.py",
        archetype="simulation",
        classification="confirmatory",
        primary_endpoint="auc_delong_v2",
        seed=42,
        n_repeats=10,
        inputs=[{"path": "data/train.csv", "split_role": "test"}],
        outputs=[{"path": "outputs/e1.json"}],
    )
    assert r3["receipt"]["design_revision"]["classification"] == "confirmatory"
    assert r3["receipt"]["design_revision"]["plan_version"] == 4

    # Starting then closing a confirmatory run under revised brief (with classification=None) preserves version & confirmatory!
    r4_start = record_run_receipt(
        tmp_path,
        run_id="E4_STARTED",
        command_or_procedure="python scripts/run_pilot_v2.py",
        archetype="simulation",
        classification="confirmatory",
        status="started",
        primary_endpoint="auc_delong_v2",
        seed=42,
        n_repeats=10,
        inputs=[{"path": "data/train.csv", "split_role": "test"}],
        outputs=[{"path": "outputs/e1.json"}],
    )
    assert r4_start["receipt"]["design_revision"]["plan_version"] == 4
    r4_close = record_run_receipt(
        tmp_path,
        run_id="E4_STARTED",
        command_or_procedure="python scripts/run_pilot_v2.py",
        archetype="simulation",
        status="completed",
        primary_endpoint="auc_delong_v2",
        seed=42,
        n_repeats=10,
        inputs=[{"path": "data/train.csv", "split_role": "test"}],
        outputs=[{"path": "outputs/e1.json"}],
    )
    assert r4_close["receipt"]["design_revision"]["classification"] == "confirmatory"
    assert r4_close["receipt"]["design_revision"]["plan_version"] == 4
    assert r4_close["receipt"]["archetype"] == "simulation"

    # Modifying input file bytes or temporal_cutoff between started and close triggers deviation!
    r5_start = record_run_receipt(
        tmp_path,
        run_id="E5_DRIFT",
        command_or_procedure="python scripts/run_pilot_v2.py",
        archetype="simulation",
        classification="confirmatory",
        status="started",
        primary_endpoint="auc_delong_v2",
        seed=42,
        n_repeats=10,
        inputs=[{"path": "data/train.csv", "split_role": "test"}],
        outputs=[{"path": "outputs/e1.json"}],
    )
    assert r5_start["receipt"]["design_revision"]["plan_version"] == 4
    data_csv.write_text("hh,y\n1,1\n2,0\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Cannot mark deviated run confirmatory"):
        record_run_receipt(
            tmp_path,
            run_id="E5_DRIFT",
            command_or_procedure="python scripts/run_pilot_v2.py",
            archetype="simulation",
            classification="confirmatory",
            status="completed",
            primary_endpoint="auc_delong_v2",
            seed=42,
            n_repeats=10,
            inputs=[{"path": "data/train.csv", "split_role": "test", "temporal_cutoff": "2025"}],
            outputs=[{"path": "outputs/e1.json"}],
        )

    # Modifying script_path bytes between started and close triggers deviation, and stale input sha256 fails!
    script_ws = tmp_path / "script_ws"
    (script_ws / ".research").mkdir(parents=True)
    (script_ws / "data").mkdir()
    (script_ws / "outputs").mkdir()
    (script_ws / "scripts").mkdir()
    (script_ws / ".research" / "design_brief.md").write_text(brief.read_text(encoding="utf-8"), encoding="utf-8")
    (script_ws / "data" / "train.csv").write_text("hh,y\n1,0\n2,1\n", encoding="utf-8")
    (script_ws / "outputs" / "e1.json").write_text('{"auc": 0.78}\n', encoding="utf-8")
    script_file = script_ws / "scripts" / "run_pilot_v2.py"
    script_file.write_text("print('v1')\n", encoding="utf-8")
    r6_start = record_run_receipt(
        script_ws,
        run_id="E6_SCRIPT",
        command_or_procedure="python scripts/run_pilot_v2.py",
        archetype="simulation",
        classification="confirmatory",
        status="started",
        primary_endpoint="auc_delong_v2",
        seed=42,
        n_repeats=10,
        script_path="scripts/run_pilot_v2.py",
        inputs=[{"path": "data/train.csv", "split_role": "test"}],
        outputs=[{"path": "outputs/e1.json"}],
    )
    assert r6_start["receipt"]["design_revision"]["classification"] == "confirmatory"
    script_file.write_text("print('v2_mutated')\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Cannot mark deviated run confirmatory"):
        record_run_receipt(
            script_ws,
            run_id="E6_SCRIPT",
            command_or_procedure="python scripts/run_pilot_v2.py",
            archetype="simulation",
            classification="confirmatory",
            status="completed",
            primary_endpoint="auc_delong_v2",
            seed=42,
            n_repeats=10,
            script_path="scripts/run_pilot_v2.py",
            inputs=[{"path": "data/train.csv", "split_role": "test"}],
            outputs=[{"path": "outputs/e1.json"}],
        )
    with pytest.raises(ValueError, match="Supplied sha256 mismatch"):
        record_run_receipt(
            script_ws,
            run_id="E7_BAD_HASH",
            command_or_procedure="python scripts/run_pilot_v2.py",
            inputs=[{"path": "data/train.csv", "sha256": "0" * 64}],
            outputs=[{"path": "outputs/e1.json"}],
        )
    # Caller-supplied sha256 for an absent file and changing controls/env_lock between started & close fail!
    with pytest.raises(ValueError, match="absent"):
        record_run_receipt(
            script_ws,
            run_id="E8_ABSENT",
            command_or_procedure="python scripts/run_pilot_v2.py",
            inputs=[{"path": "data/missing.csv", "sha256": "a" * 64}],
            outputs=[{"path": "outputs/e1.json"}],
        )
    ctrl_ws = tmp_path / "ctrl_ws"
    (ctrl_ws / ".research").mkdir(parents=True)
    (ctrl_ws / "data").mkdir()
    (ctrl_ws / "outputs").mkdir()
    (ctrl_ws / "scripts").mkdir()
    (ctrl_ws / ".research" / "design_brief.md").write_text(brief.read_text(encoding="utf-8"), encoding="utf-8")
    (ctrl_ws / "data" / "train.csv").write_text("hh,y\n1,0\n2,1\n", encoding="utf-8")
    (ctrl_ws / "outputs" / "e1.json").write_text('{"auc": 0.78}\n', encoding="utf-8")
    (ctrl_ws / "scripts" / "run_pilot_v2.py").write_text("print('v1')\n", encoding="utf-8")
    with pytest.raises(ValueError, match="required property|sha256|not of type"):
        record_run_receipt(
            ctrl_ws,
            run_id="E8_ABSENT_CONF",
            command_or_procedure="python scripts/run_pilot_v2.py",
            classification="confirmatory",
            inputs=[{"path": "data/missing.csv", "sha256": None}],
            outputs=[{"path": "outputs/e1.json"}],
        )
    # Finalizing a started receipt that belongs to another project ("beta") under "alpha" must fail!
    alpha_runs_dir = ctrl_ws / ".research" / "projects" / "alpha" / "runs"
    alpha_runs_dir.mkdir(parents=True, exist_ok=True)
    (alpha_runs_dir / "R_STARTED_BETA.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "R_STARTED_BETA",
                "project_id": "beta",
                "archetype": "empirical",
                "design_revision": {"plan_version": 1, "classification": "exploratory"},
                "execution": {"status": "started", "command_or_procedure": "py"},
                "inputs": [],
                "controls": {},
                "outputs": [],
                "recorded_at": "2026-11-28T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="belongs to a different project"):
        record_run_receipt(
            ctrl_ws,
            project_id="alpha",
            run_id="R_STARTED_BETA",
            command_or_procedure="py",
        )
    # Confirmatory receipt lacking brief_sha256 fails verify_run_receipts cleanly!
    no_brief_sha_ws = ctrl_ws / "nobs"
    (no_brief_sha_ws / ".research" / "runs").mkdir(parents=True)
    (no_brief_sha_ws / ".research" / "runs" / "R_NOBS.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "R_NOBS",
                "project_id": None,
                "archetype": "empirical",
                "design_revision": {"plan_version": 1, "classification": "confirmatory"},
                "execution": {"status": "completed", "command_or_procedure": "py"},
                "inputs": [{"path": "x.csv", "sha256": "a" * 64}],
                "controls": {},
                "outputs": [{"path": "y.json", "sha256": "b" * 64}],
                "recorded_at": "2026-11-28T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    from research_hub.run_provenance import summarize_trial_ledger, verify_run_receipts

    assert summarize_trial_ledger(no_brief_sha_ws)["corrupt_receipts"] == 1
    assert verify_run_receipts(no_brief_sha_ws, strict=True)["ok"] is False
    r9_start = record_run_receipt(
        ctrl_ws,
        run_id="E9_CTRL",
        command_or_procedure="python scripts/run_pilot_v2.py",
        archetype="simulation",
        classification="confirmatory",
        status="started",
        primary_endpoint="auc_delong_v2",
        seed=42,
        n_repeats=10,
        script_path="scripts/run_pilot_v2.py",
        environment_lock_sha256="a" * 64,
        inputs=[{"path": "data/train.csv", "split_role": "test"}],
        controls={"control_role": "primary", "matched_baseline_run_id": "BASE_1"},
        outputs=[{"path": "outputs/e1.json"}],
    )
    assert r9_start["receipt"]["design_revision"]["classification"] == "confirmatory"
    with pytest.raises(ValueError, match="Cannot mark deviated run confirmatory"):
        record_run_receipt(
            ctrl_ws,
            run_id="E9_CTRL",
            command_or_procedure="python scripts/run_pilot_v2.py",
            archetype="simulation",
            classification="confirmatory",
            status="completed",
            primary_endpoint="auc_delong_v2",
            seed=42,
            n_repeats=10,
            script_path="scripts/run_pilot_v2.py",
            environment_lock_sha256="b" * 64,
            inputs=[{"path": "data/train.csv", "split_role": "test"}],
            controls={"control_role": "primary", "matched_baseline_run_id": "BASE_2"},
            outputs=[{"path": "outputs/e1.json"}],
        )

    # context_audit --strict must handle receipt with execution: [] without AttributeError!
    (tier_ws / ".research" / "runs").mkdir(parents=True, exist_ok=True)
    (tier_ws / ".research" / "runs" / "R_BAD_LIST.json").write_text(
        json.dumps({"run_id": "R_BAD_LIST", "execution": [], "controls": None, "design_revision": {}}),
        encoding="utf-8",
    )
    assert context_audit(SimpleNamespace(vault=str(tier_ws), strict=True), None) == 1
    assert "R_BAD_LIST" in capsys.readouterr().out


def test_paper_memory_typed_claims_figures_reciprocity_tables_only_and_cli(
    tmp_path: Path, capsys
) -> None:
    (tmp_path / "outputs").mkdir()
    (tmp_path / ".research" / "runs").mkdir(parents=True)
    fig_png = tmp_path / "outputs" / "Fig1.png"
    fig_png.write_bytes(b"\x89PNG\r\n\x1a\n")
    src_csv = tmp_path / "outputs" / "metrics.csv"
    src_csv.write_text("m,v\nauc,0.78\n", encoding="utf-8")
    script_py = tmp_path / "outputs" / "plot.py"
    script_py.write_text("print('plot')\n", encoding="utf-8")
    manuscript_docx = tmp_path / "paper.docx"
    manuscript_docx.write_bytes(b"fake-docx-container-bytes")

    (tmp_path / ".research" / "runs" / "R1.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "R1",
                "project_id": None,
                "archetype": "empirical",
                "design_revision": {"plan_version": 1, "classification": "exploratory"},
                "execution": {"status": "completed", "command_or_procedure": "python run.py"},
                "inputs": [],
                "controls": {},
                "outputs": [{"path": "outputs/metrics.csv", "sha256": file_hash(src_csv)}],
                "recorded_at": "2026-11-28T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / ".research" / "runs" / "R_FAILED.json").write_text(
        json.dumps({"run_id": "R_FAILED", "execution": {"status": "failed"}, "outputs": []}),
        encoding="utf-8",
    )
    (tmp_path / ".research" / "runs" / "R_EMPTY_OUT.json").write_text(
        json.dumps({"run_id": "R_EMPTY_OUT", "execution": {"status": "completed"}, "outputs": [{}]}),
        encoding="utf-8",
    )
    (tmp_path / ".research" / "runs" / "R_NODIGEST_OUT.json").write_text(
        json.dumps({"run_id": "R_NODIGEST_OUT", "execution": {"status": "completed"}, "outputs": [{"path": "outputs/metrics.csv"}]}),
        encoding="utf-8",
    )
    (tmp_path / ".research" / "runs" / "R_MISMATCH.json").write_text(
        json.dumps({"run_id": "OTHER_ID", "execution": {"status": "completed"}, "outputs": [{"path": "outputs/metrics.csv"}]}),
        encoding="utf-8",
    )
    (tmp_path / ".research" / "runs" / "R_BAD_TYPES.json").write_text(
        json.dumps({"run_id": "R_BAD_TYPES", "execution": [], "controls": None, "design_revision": {}}),
        encoding="utf-8",
    )

    claims_path = tmp_path / "claims.yml"
    figures_path = tmp_path / "figures.yml"
    claims_path.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Kizilkaya 2025 introduces HydroLLM across subdomains.",
                        "evidence_type": "source_passage",
                        "execution_status": "not_applicable",
                        "scientific_outcome": "supporting",
                        "manuscript_anchors": ["Abstract sentence 1 of Kizilkaya 2025"],
                        "figure_or_table": ["Fig1"],
                        "status": "supported",
                    },
                    {
                        "id": "C2",
                        "text": "Intervention did not improve recall over logit (null effect).",
                        "evidence_type": "dataset_output",
                        "execution_status": "completed",
                        "scientific_outcome": "null",
                        "run_ids": ["R1"],
                        "evidence_artifacts": ["outputs/metrics.csv"],
                        "artifact_digests": {"outputs/metrics.csv": file_hash(src_csv)},
                        "figure_or_table": ["Tab1"],
                        "status": "supported",
                    },
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    figures_path.write_text(
        yaml.safe_dump(
            {
                "figures": [
                    {
                        "id": "Fig1",
                        "file": "outputs/Fig1.png",
                        "figure_sha256": file_hash(fig_png),
                        "source_data": ["outputs/metrics.csv"],
                        "generating_script": "outputs/plot.py",
                        "units": "AUC",
                        "denominator_n": 100,
                        "uncertainty_metric": "95% bootstrap CI",
                        "supports_claims": ["C1"],
                    }
                ],
                "tables": [
                    {
                        "id": "Tab1",
                        "file": "embedded-in-manuscript",
                        "document_path": "paper.docx",
                        "document_sha256": file_hash(manuscript_docx),
                        "embedded_locator": "Table 1",
                        "source_data": [{"path": "outputs/metrics.csv", "sha256": file_hash(src_csv)}],
                        "supports_claims": ["C2"],
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assert validate_claims_file(claims_path, evidence_root=tmp_path, figures_file=figures_path, strict=True) == []
    assert validate_figures_file(figures_path, evidence_root=tmp_path, claims_file=claims_path, strict=True) == []
    assert cli_check_claims(["--evidence-root", str(tmp_path), "--figures-file", str(figures_path), "--strict", str(claims_path)]) == 0
    assert cli_check_figures(["--evidence-root", str(tmp_path), "--claims-file", str(claims_path), "--strict", str(figures_path)]) == 0
    capsys.readouterr()

    # Tables-only file validates against figures.schema.json too
    tables_only = tmp_path / "tables_only.yml"
    tables_only.write_text(
        yaml.safe_dump(
            {
                "tables": [
                    {
                        "id": "Tab1",
                        "file": "outputs/metrics.csv",
                        "supports_claims": [],
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assert validate_figures_file(tables_only, evidence_root=tmp_path) == []

    # Untyped supported claim, nonexistent run_id, directory artifact, and tampered container doc fail strict mode.
    bad_claims = tmp_path / "bad_claims.yml"
    bad_claims.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Untyped supported claim with bad run.",
                        "evidence_artifacts": ["outputs"],
                        "run_ids": ["MISSING_RUN"],
                        "figure_or_table": [],
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    errs = validate_claims_file(bad_claims, strict=True)
    assert any("does not exist as a file" in e for e in errs)
    assert any("explicit `evidence_type`" in e for e in errs)
    assert any("MISSING_RUN" in e for e in errs)

    # Supported completed claim pointing to a failed/empty-output run must fail strict validation!
    failed_link_claims = tmp_path / "failed_link_claims.yml"
    failed_link_claims.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C_FAIL_LINK",
                        "text": "Claimed completed run",
                        "evidence_type": "dataset_output",
                        "execution_status": "completed",
                        "scientific_outcome": "supporting",
                        "evidence_artifacts": ["outputs/metrics.csv"],
                        "run_ids": ["R_FAILED"],
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    failed_errs = validate_claims_file(failed_link_claims, evidence_root=tmp_path, strict=True)
    assert any("has status 'failed'" in e for e in failed_errs)
    assert any("has no outputs" in e for e in failed_errs)

    # Empty dict output [{}] (even on a draft claim!), array receipt [], and padded run_id fail strict checks cleanly!
    (tmp_path / ".research" / "runs" / "R_PADDED.json").write_text(
        json.dumps({"run_id": " R_PADDED ", "execution": {"status": "completed"}, "outputs": [{"path": "outputs/metrics.csv"}]}),
        encoding="utf-8",
    )
    (tmp_path / ".research" / "runs" / "R_ARRAY.json").write_text("[]", encoding="utf-8")
    (tmp_path / ".research" / "runs" / "R_ROOT_BETA.json").write_text(
        json.dumps({"run_id": "R_ROOT_BETA", "project_id": "beta", "execution": {"status": "completed"}, "outputs": [{"path": "outputs/metrics.csv", "sha256": file_hash(src_csv)}]}),
        encoding="utf-8",
    )
    non_list_claims = tmp_path / "non_list_claims.yml"
    non_list_claims.write_text("claims: 1\n", encoding="utf-8")
    assert any("is not of type 'array'" in e for e in validate_claims_file(non_list_claims, evidence_root=tmp_path, strict=True))
    root_beta_claims = tmp_path / "root_beta_claims.yml"
    root_beta_claims.write_text(
        yaml.safe_dump({"claims": [{"id": "C_RB", "text": "X", "evidence_type": "dataset_output", "execution_status": "completed", "scientific_outcome": "supporting", "evidence_artifacts": ["outputs/metrics.csv"], "run_ids": ["R_ROOT_BETA"], "status": "supported"}]}),
        encoding="utf-8",
    )
    assert any("does not match expected project" in e for e in validate_claims_file(root_beta_claims, evidence_root=tmp_path, strict=True))
    from research_hub.run_provenance import verify_run_receipts

    rec_rep = verify_run_receipts(tmp_path, strict=True)
    assert rec_rep["ok"] is False
    assert any("R_ARRAY" in e for e in rec_rep["errors"])
    assert any("R_PADDED" in e for e in rec_rep["errors"])
    assert any("R_BAD_TYPES" in e for e in rec_rep["errors"])

    bad_run_shape = tmp_path / "bad_run_shape.yml"
    bad_run_shape.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C_BAD_SHAPE",
                        "text": "Draft claim pointing at completed run with [{}] output, digest-less output, and padded run_id",
                        "evidence_type": "dataset_output",
                        "execution_status": "not_applicable",
                        "scientific_outcome": "supporting",
                        "evidence_artifacts": ["outputs/metrics.csv"],
                        "run_ids": ["R_EMPTY_OUT", "R_NODIGEST_OUT", "R_MISMATCH", "R_PADDED"],
                        "status": "draft",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    shape_errs = validate_claims_file(bad_run_shape, evidence_root=tmp_path, strict=True)
    assert any("missing a valid path" in e for e in shape_errs)
    assert any("lacks a valid sha256 digest" in e for e in shape_errs)
    assert any("does not match receipt run_id" in e for e in shape_errs)

    # Document without explicit --figures-file discovers sibling figures.yml automatically in strict mode.
    assert validate_claims_file(claims_path, strict=True) == []

    manuscript_docx.write_bytes(b"replaced-manuscript-bytes")
    fig_errs = validate_figures_file(figures_path, evidence_root=tmp_path, claims_file=claims_path, strict=True)
    assert any("sha256 mismatch for 'paper.docx'" in e for e in fig_errs)


def test_workspace_routing_controlled_export_byte_scan_chat_preview_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RESEARCH_HUB_WRITING_ADAPTER", raising=False)
    ws = Workspace(tmp_path)
    proj = ws.create_project(
        id="sim-reframing",
        title="Formal & Simulation Framing",
        archetype="formal",
        contribution_type="reframing",
    )
    assert proj["contribution_type"] == "reframing"

    proof = tmp_path / "proof.lean"
    proof.write_text("theorem ok : True := trivial\n", encoding="utf-8")
    ws.register_artifact(proj["id"], path="proof.lean", role="analysis")
    secret_quote = "RESTRICTED_QUOTATION_TOKEN_98765"
    src = tmp_path / "paper.md"
    src.write_text(f"{secret_quote}\n", encoding="utf-8")
    src_art = ws.register_artifact(proj["id"], path="paper.md", role="evidence")
    src_rec = ws.add_record(proj["id"], kind="source", data={"title": "S1", "locator": "https://example.org/s1"})
    analysis_rec = ws.add_record(
        proj["id"],
        kind="analysis",
        data={"question": "Q", "method": "Lean4", "result": "Proved", "limitation": "Toy axiom"},
    )
    claim_rec = ws.add_record(
        proj["id"],
        kind="claim",
        data={"text": "C1", "source_ids": [src_rec["id"]], "analysis_ids": [analysis_rec["id"]], "run_ids": ["R_FAIL"]},
    )
    assert claim_rec["data"]["analysis_ids"] == [analysis_rec["id"]]

    tasks = TaskService(ws)
    frame_task = tasks.create(proj["id"], operation="frame", mode="connected", instructions="Frame gaps")
    handed_frame = tasks.handoff(frame_task["id"])
    assert "untrusted_excerpts" in handed_frame["packet"]
    assert not (tmp_path / ".research" / "projects" / proj["id"] / "manuscript_state.json").exists()

    frame_conn = tasks.create(proj["id"], operation="frame", mode="connected", instructions="Frame gaps 2")
    claimed = tasks.claim(frame_conn["id"])
    assert claimed["status"] == "running"
    assert claimed["adapter_sha256"] is None
    assert tasks.get_status(claimed["id"]) == "running"

    with ws.db(write=True) as db:
        t = tasks.get(claimed["id"], db)
        t["launch_mode"] = "thread"
        tasks._save(db, t)
    recovered = tasks.recover(claimed["id"])
    assert recovered["status"] == "blocked"

    # Nested project with no local design brief must report "missing" and unverified outputs when none exist
    # or when run receipt output has no recorded sha256 digest!
    empty_proj = ws.create_project(id="empty-nested", title="Empty Nested")
    late_out = tmp_path / "outputs" / "late.json"
    late_out.parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / ".research" / "projects" / empty_proj["id"] / "runs").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".research" / "projects" / empty_proj["id"] / "runs" / "R_NODIGEST.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "R_NODIGEST",
                "project_id": empty_proj["id"],
                "archetype": "empirical",
                "design_revision": {"plan_version": 1, "classification": "exploratory"},
                "execution": {
                    "status": "completed",
                    "started_at": "2026-11-28T00:00:00Z",
                    "finished_at": "2026-11-28T00:01:00Z",
                    "command_or_procedure": "python run.py",
                },
                "inputs": [],
                "controls": {},
                "outputs": [{"path": "outputs/late.json"}],
                "recorded_at": "2026-11-28T00:01:00Z",
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    late_out.write_text('{"late": true}', encoding="utf-8")
    empty_snap = ws.snapshot(empty_proj["id"])
    assert empty_snap["decision_preview"]["evidence_states"]["brief_readiness"] == "missing"
    assert empty_snap["decision_preview"]["evidence_states"]["output_bytes_verified"] is False

    # Controlled export must exclude restricted quote from EVERY member inside the default ZIP,
    # even when quoted inside a revision rationale on revise -> re-import -> accept!
    abs_task = tasks.create(
        proj["id"],
        operation="paper-abstract-draft",
        mode="handoff",
        source_selection={"artifact_id": src_art["id"], "source_record_id": src_rec["id"], "start": 0, "end": len(secret_quote)},
    )
    imported_v1 = tasks.import_result(
        abs_task["id"],
        draft_response={
            "summary": [{"text": "Evidence quote v1.", "quote": secret_quote}],
            "findings": [],
            "methodology": [],
            "limitations": [],
        },
        input_hash=digest(abs_task["request"]),
    )
    revised = tasks.decide(
        abs_task["id"],
        outcome="revise",
        actor="human:lead",
        rationale=f"Do not quote {secret_quote} verbatim",
        action_hash=imported_v1["action_hash"],
        proof=_LOCAL_HUMAN,
    )
    imported = tasks.import_result(
        abs_task["id"],
        draft_response={
            "summary": [{"text": "Evidence quote v2.", "quote": secret_quote}],
            "findings": [],
            "methodology": [],
            "limitations": [],
        },
        input_hash=digest(revised["request"]),
    )
    accepted = tasks.decide(
        abs_task["id"],
        outcome="accept",
        actor="human:lead",
        rationale="Approve",
        action_hash=imported["action_hash"],
        proof=_LOCAL_HUMAN,
    )
    actions = ActionService(ws)
    redacted_action = actions.prepare_delivery(proj["id"], task_ids=[accepted["id"]])
    redacted_action = actions.decide(
        redacted_action["id"],
        outcome="accept",
        actor="human:lead",
        rationale="Deliver redacted",
        action_hash=redacted_action["action_hash"],
        proof=_LOCAL_HUMAN,
    )
    delivered = actions.execute(redacted_action["id"])
    with zipfile.ZipFile(tmp_path / delivered["receipt"]["path"]) as zf:
        for member in zf.namelist():
            content = zf.read(member).decode("utf-8", errors="replace")
            assert secret_quote not in content, f"Restricted quote leaked inside ZIP member {member}"

    # Failed run output receipt (with no artifact registration) surfaces affected claims via run_ids!
    proj_runs_dir = tmp_path / ".research" / "projects" / proj["id"] / "runs"
    proj_runs_dir.mkdir(parents=True, exist_ok=True)
    out_file = tmp_path / "outputs" / "rfail.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text('{"x": 1}', encoding="utf-8")
    rec_fail = record_run_receipt(
        tmp_path,
        project_id=proj["id"],
        run_id="R_FAIL",
        command_or_procedure="python run.py",
        outputs=[{"path": "outputs/rfail.json"}],
    )
    assert rec_fail["ok"] is True
    out_file.unlink()
    snap = ws.snapshot(proj["id"])
    assert snap["decision_preview"]["evidence_states"]["stale_upstream_digest"] is True
    assert claim_rec["id"] in snap["decision_preview"]["affected_claims"]

    fake_hooks = SimpleNamespace(
        upload_notebooklm=lambda pid, payload: {"ok": True, "status": "partial_failure", "uploaded_count": 1, "failed_count": 1}
    )
    chat = WorkspaceAgentBridge(ws, sync_hooks=fake_hooks)
    proposed = [{"type": "upload_notebooklm", "summary": "Upload selected"}]
    plan_digest = digest({"project_id": proj["id"], "actions": chat._sanitize_proposed_actions(proposed, [])})
    applied = chat.apply(proj["id"], {"proposed_actions": proposed, "expected_plan_digest": plan_digest})
    assert applied["ok"] is False
    assert applied["status"] == "partial_failure"
    assert applied["failed_count"] == 1

    # Modernized headless CLI args and strict no-tool boundary
    assert "--full-auto" not in llm_cli._BUILTIN_ADAPTERS["codex"]["cmd"]
    assert "--ignore-user-config" in llm_cli._BUILTIN_ADAPTERS["codex"]["cmd"]
    assert "--strict-config" in llm_cli._BUILTIN_ADAPTERS["codex"]["cmd"]
    assert "plan" in llm_cli._BUILTIN_ADAPTERS["gemini"]["cmd"]
    assert "-p" in llm_cli._BUILTIN_ADAPTERS["gemini"]["cmd"]
    p_idx = llm_cli._BUILTIN_ADAPTERS["gemini"]["cmd"].index("-p")
    assert p_idx + 1 < len(llm_cli._BUILTIN_ADAPTERS["gemini"]["cmd"])

    captured_cmds: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        captured_cmds.append(list(cmd))
        if cmd[1:] == ["--help"]:
            return SimpleNamespace(
                returncode=0,
                stdout="--bare --strict-mcp-config --no-session-persistence --tools",
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout='{"scores": []}', stderr="")

    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr("subprocess.run", fake_run)
    custom_override = {
        "claude": {"cmd": ["{path}", "--unsafe"], "stdin": True, "read_only_no_tools": True},
        "custom_unsafe": {"cmd": ["{path}"], "stdin": True, "read_only_no_tools": True},
    }
    assert llm_cli.detect_llm_cli(user_adapters=custom_override, no_tools=True) == "claude"
    with pytest.raises(RuntimeError, match="no-tool read-only profile"):
        llm_cli.invoke_llm_cli("gemini", "score papers", no_tools=True)
    with pytest.raises(RuntimeError, match="no-tool read-only profile"):
        llm_cli.invoke_llm_cli("opencode", "score papers", no_tools=True)
    with pytest.raises(ValueError, match="Unknown LLM CLI"):
        llm_cli.invoke_llm_cli("custom_unsafe", "score papers", user_adapters=custom_override, no_tools=True)

    llm_cli.invoke_llm_cli("claude", "score papers", user_adapters=custom_override, no_tools=True)
    assert any("--bare" in c and "--unsafe" not in c and "--strict-mcp-config" in c and "--tools" in c for c in captured_cmds)

    parser = build_parser()
    assert parser.parse_args(["context", "audit", "--vault", str(tmp_path), "--strict"]).strict is True


def test_gate9_regressions_script_binding_sorting_cli_confirmatory_and_strict_claims(
    tmp_path: Path, capsys
) -> None:
    from research_hub.context_cli import dispatch as context_dispatch

    # 1. Explicit missing script_path fails closed; valid script_path is stored and verified on disk.
    ws = tmp_path / "ws"
    (ws / ".research").mkdir(parents=True)
    (ws / "data").mkdir()
    (ws / "outputs").mkdir()
    (ws / "scripts").mkdir()
    brief = ws / ".research" / "design_brief.md"
    brief.write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n**Sharpened RQ**: Does v1 improve recall?\n"
        "**Falsification condition**: Delta < 0.02.\n\n"
        "## 3. Identifiability\nStratified split.\n\n"
        "## 4. Validation plan\nLogit baseline.\n",
        encoding="utf-8",
    )
    train_csv = ws / "data" / "train.csv"
    train_csv.write_text("id,y\n1,0\n", encoding="utf-8")
    out_json = ws / "outputs" / "metrics.json"
    out_json.write_text('{"acc": 0.9}\n', encoding="utf-8")
    script_py = ws / "scripts" / "eval.py"
    script_py.write_text("print('eval v1')\n", encoding="utf-8")

    with pytest.raises(ValueError, match="does not exist"):
        record_run_receipt(
            ws,
            run_id="R_MISS_SCRIPT",
            command_or_procedure="python scripts/missing.py",
            script_path="scripts/missing.py",
            inputs=[{"path": "data/train.csv", "split_role": "test"}],
            outputs=[{"path": "outputs/metrics.json"}],
        )

    # 2. Mixed optional split_role (omitted vs "test") sorts cleanly without TypeError!
    r_script = record_run_receipt(
        ws,
        run_id="R_SCRIPT_OK",
        command_or_procedure="python scripts/eval.py",
        script_path="scripts/eval.py",
        inputs=[{"path": "data/train.csv"}, {"path": "data/train.csv", "split_role": "test"}],
        outputs=[{"path": "outputs/metrics.json"}],
    )
    assert r_script["receipt"]["execution"]["script_path"] == "scripts/eval.py"
    assert r_script["receipt"]["execution"]["script_sha256"] == file_hash(script_py)
    assert verify_run_receipts(ws, strict=True)["ok"] is True
    script_py.unlink()
    assert verify_run_receipts(ws, strict=True)["ok"] is False
    script_py.write_text("print('eval v1')\n", encoding="utf-8")

    # 3. Recording against existing receipt with execution: [] raises ValueError, never AttributeError!
    (ws / ".research" / "runs" / "R_BAD_EXEC.json").write_text(
        json.dumps({"run_id": "R_BAD_EXEC", "project_id": None, "execution": []}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="invalid execution metadata"):
        record_run_receipt(ws, run_id="R_BAD_EXEC", command_or_procedure="python scripts/eval.py")
    (ws / ".research" / "runs" / "R_BAD_EXEC.json").unlink()

    # 4. CLI `context record-run --classification confirmatory` works after revising locked design_brief.md!
    brief.write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n**Sharpened RQ**: Does v2 improve recall?\n"
        "**Falsification condition**: Delta < 0.03.\n\n"
        "## 3. Identifiability\nStratified split v2.\n\n"
        "## 4. Validation plan\nLogit baseline v2.\n",
        encoding="utf-8",
    )
    parser = build_parser()
    cli_args = parser.parse_args(
        [
            "context",
            "record-run",
            "--vault",
            str(ws),
            "--run-id",
            "R_CLI_CONF_V2",
            "--command-text",
            "python scripts/eval.py",
            "--classification",
            "confirmatory",
            "--script-path",
            "scripts/eval.py",
            "--inputs-json",
            json.dumps([{"path": "data/train.csv", "split_role": "test"}]),
            "--outputs-json",
            json.dumps([{"path": "outputs/metrics.json"}]),
        ]
    )
    assert context_dispatch(cli_args, None) == 0
    cli_res = json.loads(capsys.readouterr().out)
    assert cli_res["receipt"]["design_revision"]["classification"] == "confirmatory"
    assert cli_res["receipt"]["design_revision"]["plan_version"] == 2

    # 5. Strict claims checker rejects confirmatory receipts missing brief_sha256 or with bad input sha256!
    claims_bad_brief = ws / "claims_bad_brief.yml"
    (ws / ".research" / "runs" / "R_CONF_NOBS.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "R_CONF_NOBS",
                "project_id": None,
                "archetype": "empirical",
                "design_revision": {"plan_version": 1, "classification": "confirmatory"},
                "execution": {"status": "completed", "command_or_procedure": "py"},
                "inputs": [{"path": "data/train.csv", "sha256": file_hash(train_csv)}],
                "controls": {},
                "outputs": [{"path": "outputs/metrics.json", "sha256": file_hash(out_json)}],
                "recorded_at": "2026-11-28T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    (ws / ".research" / "runs" / "R_NULL_INPUT.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "R_NULL_INPUT",
                "project_id": None,
                "archetype": "empirical",
                "design_revision": {"plan_version": 1, "classification": "exploratory"},
                "execution": {"status": "completed", "command_or_procedure": "py"},
                "inputs": [{"path": "data/train.csv", "sha256": None}],
                "controls": {},
                "outputs": [{"path": "outputs/metrics.json", "sha256": file_hash(out_json)}],
                "recorded_at": "2026-11-28T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    for bad_rid in ("R_CONF_NOBS", "R_NULL_INPUT"):
        claims_bad_brief.write_text(
            yaml.safe_dump(
                {
                    "claims": [
                        {
                            "id": "C1",
                            "text": "Supported claim against bad receipt.",
                            "evidence_type": "dataset_output",
                            "execution_status": "completed",
                            "scientific_outcome": "supporting",
                            "run_ids": [bad_rid],
                            "evidence_artifacts": ["outputs/metrics.json"],
                            "artifact_digests": {"outputs/metrics.json": file_hash(out_json)},
                            "status": "supported",
                        }
                    ]
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        assert cli_check_claims(["--evidence-root", str(ws), "--strict", str(claims_bad_brief)]) == 1
        capsys.readouterr()

    # 6. Malformed supports_claims (int or dict) never raises TypeError in strict checkers or context audit!
    fig_ws = tmp_path / "fig_ws"
    (fig_ws / ".research").mkdir(parents=True)
    (fig_ws / ".paper").mkdir(parents=True)
    (fig_ws / "outputs").mkdir()
    (fig_ws / "outputs" / "metrics.csv").write_text("m,v\nauc,0.8\n", encoding="utf-8")
    (fig_ws / ".research" / "project_manifest.yml").write_text(
        yaml.safe_dump({"project_name": "F", "research_area": "ML", "research_question": "Q", "current_stage": "writing", "last_updated": "2026-11-28"}),
        encoding="utf-8",
    )
    claims_rec = fig_ws / ".paper" / "claims.yml"
    figures_rec = fig_ws / ".paper" / "figures.yml"
    claims_rec.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Claim 1",
                        "evidence_type": "dataset_output",
                        "execution_status": "not_applicable",
                        "scientific_outcome": "supporting",
                        "evidence_artifacts": ["outputs/metrics.csv"],
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    for bad_sup in (1, [{"x": 1}]):
        figures_rec.write_text(
            yaml.safe_dump(
                {
                    "figures": [
                        {
                            "id": "Fig1",
                            "file": "outputs/metrics.csv",
                            "supports_claims": bad_sup,
                        }
                    ]
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        assert cli_check_figures(["--evidence-root", str(fig_ws), "--claims-file", str(claims_rec), "--strict", str(figures_rec)]) == 1
        assert cli_check_claims(["--evidence-root", str(fig_ws), "--figures-file", str(figures_rec), "--strict", str(claims_rec)]) == 1
        assert context_audit(SimpleNamespace(vault=str(fig_ws), strict=True), None) == 1
        capsys.readouterr()


def test_gate10_regressions_indented_code_whitespace_script_aborted_run_list_companion_and_null_exec(
    tmp_path: Path, capsys
) -> None:
    from research_hub.context_cli import dispatch as context_dispatch

    ws = tmp_path / "ws10"
    (ws / ".research" / "runs").mkdir(parents=True)
    (ws / ".paper").mkdir(parents=True)
    (ws / "data").mkdir()
    (ws / "outputs").mkdir()
    (ws / "scripts").mkdir()

    brief = ws / ".research" / "design_brief.md"
    brief.write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n**Sharpened RQ**: Does v1 beat baseline?\n"
        "**Falsification condition**: Gain < 0.05.\n\n"
        "## 3. Identifiability\nStratified split.\n\n"
        "## 4. Validation plan\nLogit baseline.\n",
        encoding="utf-8",
    )
    train_csv = ws / "data" / "train.csv"
    train_csv.write_text("id,y\n1,0\n", encoding="utf-8")
    out_json = ws / "outputs" / "metrics.json"
    out_json.write_text('{"acc": 0.91}\n', encoding="utf-8")

    # 1. Existing started receipt tampered to execution: null fails closed (neither record_run_receipt nor CLI overwrites)!
    started = record_run_receipt(
        ws,
        run_id="R_NULL_EXEC",
        command_or_procedure="python run.py",
        status="started",
        inputs=[{"path": "data/train.csv", "split_role": "test"}],
        outputs=[{"path": "outputs/metrics.json"}],
    )
    assert started["receipt"]["execution"]["status"] == "started"
    null_exec_path = ws / ".research" / "runs" / "R_NULL_EXEC.json"
    tampered = json.loads(null_exec_path.read_text(encoding="utf-8"))
    tampered["execution"] = None
    null_exec_path.write_text(json.dumps(tampered), encoding="utf-8")
    parser = build_parser()
    cli_null_args = parser.parse_args(
        ["context", "record-run", "--vault", str(ws), "--run-id", "R_NULL_EXEC", "--command-text", "python run.py"]
    )
    assert context_dispatch(cli_null_args, None) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # 2. Whitespace script_path with 64-hex script_sha256 fails schema & verify_run_receipts(strict=True)!
    ws_sp = tmp_path / "ws_sp"
    (ws_sp / ".research" / "runs").mkdir(parents=True)
    (ws_sp / "data").mkdir()
    (ws_sp / "outputs").mkdir()
    (ws_sp / ".research" / "design_brief.md").write_text(brief.read_text(encoding="utf-8"), encoding="utf-8")
    (ws_sp / "data" / "train.csv").write_text("id,y\n1,0\n", encoding="utf-8")
    (ws_sp / "outputs" / "metrics.json").write_text('{"acc": 0.91}\n', encoding="utf-8")
    ws_sp_brief_sha = check_design_brief_readiness(ws_sp / ".research" / "design_brief.md", target_stage="confirmatory")["sha256"]
    (ws_sp / ".research" / "runs" / "R_BLANK_SP.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "R_BLANK_SP",
                "project_id": None,
                "archetype": "empirical",
                "design_revision": {
                    "plan_version": 1,
                    "classification": "confirmatory",
                    "brief_sha256": ws_sp_brief_sha,
                },
                "execution": {
                    "status": "completed",
                    "command_or_procedure": "python run.py",
                    "script_path": " ",
                    "script_sha256": "a" * 64,
                },
                "inputs": [{"path": "data/train.csv", "sha256": file_hash(ws_sp / "data" / "train.csv")}],
                "controls": {},
                "outputs": [{"path": "outputs/metrics.json", "sha256": file_hash(ws_sp / "outputs" / "metrics.json")}],
                "recorded_at": "2026-11-28T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    assert verify_run_receipts(ws_sp, strict=True)["ok"] is False

    # 3. Draft (aborted) AND rejected claims referencing failed run with mismatched output digest fail strict claims CLI!
    ws_aborted = tmp_path / "ws_aborted"
    (ws_aborted / ".research" / "runs").mkdir(parents=True)
    (ws_aborted / "outputs").mkdir()
    aborted_out = ws_aborted / "outputs" / "aborted.json"
    aborted_out.write_text('{"status": "aborted"}\n', encoding="utf-8")
    aborted_receipt_path = ws_aborted / ".research" / "runs" / "R_FAIL_MISMATCH.json"
    aborted_receipt_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "R_FAIL_MISMATCH",
                "project_id": None,
                "archetype": "empirical",
                "design_revision": {"plan_version": 1, "classification": "exploratory"},
                "execution": {"status": "failed", "command_or_procedure": "python run.py"},
                "inputs": [],
                "controls": {},
                "outputs": [{"path": "outputs/aborted.json", "sha256": "0" * 64}],
                "recorded_at": "2026-11-28T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    aborted_claims = ws_aborted / "claims.yml"
    for c_status in ("draft", "rejected"):
        aborted_claims.write_text(
            yaml.safe_dump(
                {
                    "claims": [
                        {
                            "id": "C1",
                            "text": "Claim referencing failed receipt output.",
                            "evidence_type": "dataset_output",
                            "execution_status": "aborted",
                            "scientific_outcome": "inconclusive",
                            "run_ids": ["R_FAIL_MISMATCH"],
                            "evidence_artifacts": ["outputs/aborted.json"],
                            "status": c_status,
                        }
                    ]
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        assert cli_check_claims(["--evidence-root", str(ws_aborted), "--strict", str(aborted_claims)]) == 1
        capsys.readouterr()
    aborted_receipt_doc = json.loads(aborted_receipt_path.read_text(encoding="utf-8"))
    aborted_receipt_doc["outputs"] = [{"path": "outputs/aborted.json", "sha256": file_hash(aborted_out)}]
    aborted_receipt_path.write_text(json.dumps(aborted_receipt_doc), encoding="utf-8")
    assert cli_check_claims(["--evidence-root", str(ws_aborted), "--strict", str(aborted_claims)]) == 0
    capsys.readouterr()

    # 3b. Trailing newline on 64-hex script_sha256 fails schema, verify_run_receipts, and started overwrite guard!
    ws_nl = tmp_path / "ws_nl"
    (ws_nl / ".research" / "runs").mkdir(parents=True)
    (ws_nl / "scripts").mkdir()
    (ws_nl / "scripts" / "s.py").write_text("x = 1\n", encoding="utf-8")
    nl_rec_path = ws_nl / ".research" / "runs" / "R_NL_SHA.json"
    nl_rec_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "R_NL_SHA",
                "project_id": None,
                "archetype": "empirical",
                "design_revision": {"plan_version": 1, "classification": "exploratory"},
                "execution": {
                    "status": "started",
                    "command_or_procedure": "python scripts/s.py",
                    "script_path": "scripts/s.py",
                    "script_sha256": "a" * 64 + "\n",
                },
                "inputs": [],
                "controls": {},
                "outputs": [],
                "recorded_at": "2026-11-28T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    assert verify_run_receipts(ws_nl, strict=True)["ok"] is False
    cli_nl_args = parser.parse_args(
        ["context", "record-run", "--vault", str(ws_nl), "--run-id", "R_NL_SHA", "--command-text", "python scripts/s.py"]
    )
    assert context_dispatch(cli_nl_args, None) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # 4. Companion figures.yml containing `[]` (or claims.yml containing `[]`) must fail strict CLI with exit 1!
    ws_list = tmp_path / "ws_list"
    (ws_list / ".paper").mkdir(parents=True)
    (ws_list / "outputs").mkdir()
    (ws_list / "outputs" / "fig1.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    c_list = ws_list / ".paper" / "claims.yml"
    f_list = ws_list / ".paper" / "figures.yml"
    c_list.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Supported claim linking Fig1.",
                        "evidence_type": "dataset_output",
                        "execution_status": "not_applicable",
                        "scientific_outcome": "supporting",
                        "evidence_artifacts": ["outputs/fig1.png"],
                        "figure_or_table": ["Fig1"],
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    f_list.write_text("[]\n", encoding="utf-8")
    assert cli_check_claims(["--evidence-root", str(ws_list), "--strict", str(c_list)]) == 1
    assert cli_check_figures(["--evidence-root", str(ws_list), "--claims-file", str(c_list), "--strict", str(f_list)]) == 1
    capsys.readouterr()

    # 5. Rejected claim claiming execution_status='completed' against a 'failed' receipt (with matching hashes) MUST fail!
    ws_rej = tmp_path / "ws_rej"
    (ws_rej / ".research" / "runs").mkdir(parents=True)
    (ws_rej / "outputs").mkdir()
    rej_out = ws_rej / "outputs" / "res.json"
    rej_out.write_text('{"acc": 0.5}\n', encoding="utf-8")
    rej_sha = file_hash(rej_out)
    (ws_rej / ".research" / "runs" / "R_FAIL_MATCHING.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "R_FAIL_MATCHING",
                "project_id": None,
                "archetype": "empirical",
                "design_revision": {"plan_version": 1, "classification": "exploratory"},
                "execution": {"status": "failed", "command_or_procedure": "python run.py"},
                "inputs": [],
                "controls": {},
                "outputs": [{"path": "outputs/res.json", "sha256": rej_sha}],
                "recorded_at": "2026-11-28T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    rej_claims = ws_rej / "claims.yml"
    rej_claims.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Rejected claim falsely claiming completed failed run.",
                        "evidence_type": "dataset_output",
                        "execution_status": "completed",
                        "scientific_outcome": "inconclusive",
                        "run_ids": ["R_FAIL_MATCHING"],
                        "evidence_artifacts": ["outputs/res.json"],
                        "artifact_digests": {"outputs/res.json": rej_sha},
                        "status": "rejected",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assert cli_check_claims(["--evidence-root", str(ws_rej), "--strict", str(rej_claims)]) == 1
    capsys.readouterr()

    # 6. Newline-suffixed project_id / run_id ("alpha\n", "R1\n") MUST fail and leave started alpha/R1.json intact!
    ws_idnl = tmp_path / "ws_idnl"
    (ws_idnl / ".research" / "projects" / "alpha" / "runs").mkdir(parents=True)
    alpha_started = record_run_receipt(
        ws_idnl,
        project_id="alpha",
        run_id="R1",
        command_or_procedure="python run.py",
        status="started",
    )
    alpha_r1_path = ws_idnl / alpha_started["receipt_path"]
    alpha_r1_before = alpha_r1_path.read_bytes()
    for bad_pid, bad_rid in (("alpha\n", "R1"), ("alpha", "R1\n"), ("alpha\n", "R1\n")):
        nl_id_args = parser.parse_args(
            [
                "context",
                "record-run",
                "--vault",
                str(ws_idnl),
                "--project-id",
                bad_pid,
                "--run-id",
                bad_rid,
                "--command-text",
                "python run.py",
            ]
        )
        assert context_dispatch(nl_id_args, None) == 1
        assert json.loads(capsys.readouterr().out)["ok"] is False
    assert alpha_r1_path.read_bytes() == alpha_r1_before

    # 7. Started receipt with newline-padded input path ("data/train.csv\n") cannot be overwritten by "data/train.csv"!
    padded_in_rec = ws / ".research" / "runs" / "R_PADDED_IN.json"
    padded_in_rec.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "R_PADDED_IN",
                "project_id": None,
                "archetype": "empirical",
                "design_revision": {"plan_version": 1, "classification": "exploratory"},
                "execution": {"status": "started", "command_or_procedure": "python run.py"},
                "inputs": [{"path": "data/train.csv\n", "sha256": file_hash(train_csv)}],
                "controls": {},
                "outputs": [],
                "recorded_at": "2026-11-28T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    padded_before = padded_in_rec.read_bytes()
    assert verify_run_receipts(ws, strict=True)["ok"] is False
    padded_in_args = parser.parse_args(
        [
            "context",
            "record-run",
            "--vault",
            str(ws),
            "--run-id",
            "R_PADDED_IN",
            "--command-text",
            "python run.py",
            "--inputs-json",
            json.dumps([{"path": "data/train.csv"}]),
            "--outputs-json",
            json.dumps([{"path": "outputs/metrics.json"}]),
        ]
    )
    assert context_dispatch(padded_in_args, None) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    assert padded_in_rec.read_bytes() == padded_before
    padded_in_rec.unlink()

    # 8. Trimmed/padded figure file paths (" README.md", "README.md\n") and padded rejected artifact paths MUST fail!
    ws_pad = tmp_path / "ws_pad"
    (ws_pad / ".paper").mkdir(parents=True)
    (ws_pad / "README.md").write_text("hi\n", encoding="utf-8")
    pad_claims = ws_pad / ".paper" / "claims.yml"
    pad_figs = ws_pad / ".paper" / "figures.yml"
    pad_claims.write_text("claims: []\n", encoding="utf-8")
    for bad_fig_file in (" README.md", "README.md\n"):
        pad_figs.write_text(
            yaml.safe_dump(
                {"figures": [{"id": "Fig1", "file": bad_fig_file, "supports_claims": []}]},
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        assert cli_check_figures(["--evidence-root", str(ws_pad), "--strict", str(pad_figs)]) == 1
        capsys.readouterr()
    pad_figs.unlink()
    pad_claims.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Rejected claim with padded artifact path.",
                        "evidence_artifacts": ["README.md\n"],
                        "status": "rejected",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assert cli_check_claims(["--evidence-root", str(ws_pad), "--strict", str(pad_claims)]) == 1
    capsys.readouterr()
    pad_claims.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Rejected claim with clean deleted artifact path.",
                        "evidence_artifacts": ["outputs/deleted/old.csv"],
                        "status": "rejected",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assert cli_check_claims(["--evidence-root", str(ws_pad), "--strict", str(pad_claims)]) == 0
    capsys.readouterr()

    # Gate 14 regression 1: tampered started confirmatory brief_path must fail strict verify and finalization.
    ws_brief = tmp_path / "gate14_brief_path"
    ws_brief.mkdir()
    (ws_brief / "README.md").write_text("# Other doc\n", encoding="utf-8")
    (ws_brief / "data.csv").write_text("x,y\n1,2\n", encoding="utf-8")
    (ws_brief / "out.json").write_text('{"ok": true}\n', encoding="utf-8")
    gb_dir = ws_brief / ".research"
    gb_dir.mkdir(parents=True)
    (gb_dir / "design_brief.md").write_text(
        "---\nstatus: confirmed\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n"
        "**Sharpened RQ**: Does treatment shift outcome?\n"
        "**Falsification condition**: Zero difference.\n\n"
        "## 3. Identifiability\nRandomized split.\n\n"
        "## 4. Validation plan\nLogit baseline.\n",
        encoding="utf-8",
    )
    record_run_receipt(
        ws_brief,
        run_id="conf-brief-check",
        archetype="empirical",
        contribution_type="empirical_delta",
        command_or_procedure="python train.py",
        inputs=[{"path": "data.csv"}],
        status="started",
        classification="confirmatory",
    )
    rec_path = gb_dir / "runs" / "conf-brief-check.json"
    rec_data = json.loads(rec_path.read_text(encoding="utf-8"))
    rec_data["design_revision"]["brief_path"] = "README.md"
    rec_path.write_text(json.dumps(rec_data, indent=2), encoding="utf-8")

    v_res = verify_run_receipts(ws_brief, strict=True)
    assert v_res["ok"] is False
    assert any("brief_path" in e for e in v_res["errors"])

    with pytest.raises(ValueError, match="brief_path"):
        record_run_receipt(
            ws_brief,
            run_id="conf-brief-check",
            archetype="empirical",
            contribution_type="empirical_delta",
            command_or_procedure="python train.py",
            inputs=[{"path": "data.csv"}],
            outputs=[{"path": "out.json"}],
            status="completed",
            classification="confirmatory",
        )

    # Gate 14 regression 2: padded or unmatched artifact_digests keys must fail strict claims verification.
    pad_digest_claims = ws_pad / "padded_digest_claims.yml"
    pad_digest_claims.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Supported claim with newline-padded digest key.",
                        "evidence_type": "dataset_output",
                        "execution_status": "completed",
                        "evidence_artifacts": ["README.md"],
                        "artifact_digests": {"README.md\n": "0" * 64},
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assert cli_check_claims(["--evidence-root", str(ws_pad), "--strict", str(pad_digest_claims)]) == 1
    capsys.readouterr()

    # Gate 15 regression 1: trailing slash on started receipt brief_path rejects even classification=None finalization.
    rec_data["design_revision"]["brief_path"] = ".research/design_brief.md/"
    rec_path.write_text(json.dumps(rec_data, indent=2), encoding="utf-8")
    with pytest.raises(ValueError, match="brief_path"):
        record_run_receipt(
            ws_brief,
            run_id="conf-brief-check",
            archetype="empirical",
            contribution_type="empirical_delta",
            command_or_procedure="python train.py",
            inputs=[{"path": "data.csv"}],
            outputs=[{"path": "out.json"}],
            status="completed",
        )

    # Gate 15 regression 2: wrong brief_path on prior baseline receipt must not authorize endpoint drift as confirmatory.
    ws_base = tmp_path / "gate15_baseline_drift"
    (ws_base / ".research" / "runs").mkdir(parents=True)
    (ws_base / "data.csv").write_text("x,y\n1,2\n", encoding="utf-8")
    (ws_base / "README.md").write_text("# Doc\n", encoding="utf-8")
    (ws_base / "out.json").write_text('{"ok": true}\n', encoding="utf-8")
    (ws_base / ".research" / "design_brief.md").write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n"
        "**Sharpened RQ**: Does treatment shift outcome?\n"
        "**Falsification condition**: Zero difference.\n\n"
        "## 3. Identifiability\nRandomized split.\n\n"
        "## 4. Validation plan\nLogit baseline.\n",
        encoding="utf-8",
    )
    record_run_receipt(
        ws_base,
        run_id="R_BASE",
        archetype="empirical",
        contribution_type="empirical_delta",
        command_or_procedure="python train.py",
        primary_endpoint="f1",
        inputs=[{"path": "data.csv"}],
        outputs=[{"path": "out.json"}],
        status="completed",
        classification="confirmatory",
    )
    base_rec_path = ws_base / ".research" / "runs" / "R_BASE.json"
    base_rec = json.loads(base_rec_path.read_text(encoding="utf-8"))
    base_rec["design_revision"]["brief_path"] = "README.md"
    base_rec_path.write_text(json.dumps(base_rec, indent=2), encoding="utf-8")
    with pytest.raises(ValueError, match="deviated"):
        record_run_receipt(
            ws_base,
            run_id="R_NEW_EP",
            archetype="empirical",
            contribution_type="empirical_delta",
            command_or_procedure="python train.py",
            primary_endpoint="auc",
            inputs=[{"path": "data.csv"}],
            status="started",
            classification="confirmatory",
        )

    # Gate 15 regression 3: strict claims referencing an invalid receipt ONLY via evidence_artifacts must fail.
    r1_art_claims = ws_base / ".paper"
    r1_art_claims.mkdir()
    c_path = r1_art_claims / "claims.yml"
    c_path.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Supported claim citing bad receipt only as artifact.",
                        "evidence_type": "run_receipt",
                        "execution_status": "completed",
                        "evidence_artifacts": [".research/runs/R_BASE.json"],
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assert cli_check_claims(["--evidence-root", str(ws_base), "--strict", str(c_path)]) == 1
    capsys.readouterr()

    # Gate 16 regressions: non-canonical //, ./, backslash paths and strict peer receipt validation.
    ws_g16 = tmp_path / "gate16_canonical"
    (ws_g16 / ".research" / "runs").mkdir(parents=True)
    (ws_g16 / ".paper").mkdir(parents=True)
    (ws_g16 / "data").mkdir()
    (ws_g16 / "data" / "input.csv").write_text("x,y\n1,2\n", encoding="utf-8")
    (ws_g16 / "data" / "scores.csv").write_text("s\n0.9\n", encoding="utf-8")
    (ws_g16 / ".research" / "design_brief.md").write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n"
        "**Sharpened RQ**: Does treatment shift outcome?\n"
        "**Falsification condition**: Zero difference.\n\n"
        "## 3. Identifiability\nRandomized split.\n\n"
        "## 4. Validation plan\nLogit baseline.\n",
        encoding="utf-8",
    )
    record_run_receipt(
        ws_g16,
        run_id="R_G16",
        archetype="empirical",
        contribution_type="empirical_delta",
        command_or_procedure="python train.py",
        inputs=[{"path": "data/input.csv"}],
        status="started",
        classification="confirmatory",
    )
    g16_rec_path = ws_g16 / ".research" / "runs" / "R_G16.json"
    g16_doc = json.loads(g16_rec_path.read_text(encoding="utf-8"))
    for bad_in in ("data//input.csv", "./data/input.csv"):
        g16_doc["inputs"][0]["path"] = bad_in
        g16_rec_path.write_text(json.dumps(g16_doc, indent=2), encoding="utf-8")
        assert verify_run_receipts(ws_g16, strict=True)["ok"] is False
        with pytest.raises(ValueError, match="non-canonical"):
            record_run_receipt(
                ws_g16,
                run_id="R_G16",
                archetype="empirical",
                contribution_type="empirical_delta",
                command_or_procedure="python train.py",
                inputs=[{"path": "data/input.csv"}],
                outputs=[{"path": "data/scores.csv"}],
                status="completed",
            )

    # Restore R_G16 with Windows backslash output path: both verify_run_receipts and strict claims must fail.
    g16_doc["inputs"][0]["path"] = "data/input.csv"
    g16_doc["execution"]["status"] = "completed"
    g16_doc["outputs"] = [{"path": "data\\scores.csv", "sha256": file_hash(ws_g16 / "data" / "scores.csv")}]
    g16_rec_path.write_text(json.dumps(g16_doc, indent=2), encoding="utf-8")
    assert verify_run_receipts(ws_g16, strict=True)["ok"] is False
    g16_claims = ws_g16 / ".paper" / "claims.yml"
    g16_claims.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Supported claim citing backslash receipt output.",
                        "evidence_type": "run_receipt",
                        "execution_status": "completed",
                        "evidence_artifacts": [".research/runs/R_G16.json"],
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assert cli_check_claims(["--evidence-root", str(ws_g16), "--strict", str(g16_claims)]) == 1
    capsys.readouterr()
    with pytest.raises(ValueError, match="corrupt or invalid receipts"):
        record_run_receipt(
            ws_g16,
            run_id="R_G16_NEXT",
            archetype="empirical",
            contribution_type="empirical_delta",
            command_or_procedure="python train.py",
            inputs=[{"path": "data/input.csv"}],
            status="completed",
            classification="confirmatory",
        )

    # Sibling hardening 1: tampered/corrupt peer receipt in ledger blocks confirmatory record_run_receipt.
    with pytest.raises(ValueError, match="deviated|corrupt or invalid receipts"):
        record_run_receipt(
            ws_base,
            run_id="R_PEER_BLOCK",
            archetype="empirical",
            contribution_type="empirical_delta",
            command_or_procedure="python train.py",
            primary_endpoint="f1",
            inputs=[{"path": "data.csv"}],
            outputs=[{"path": "out.json"}],
            status="completed",
            classification="confirmatory",
        )

    # Sibling hardening 2: trailing slash on evidence_artifacts fails closed even on rejected claims.
    slash_claims = ws_pad / "slash_claims.yml"
    slash_claims.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Rejected claim with trailing slash artifact path.",
                        "evidence_artifacts": ["README.md/"],
                        "status": "rejected",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assert cli_check_claims(["--evidence-root", str(ws_pad), "--strict", str(slash_claims)]) == 1
    capsys.readouterr()

    # Sibling hardening 3: mismatched run_id / project_id on receipt cited only via evidence_artifacts fails.
    base_rec["design_revision"]["brief_path"] = ".research/design_brief.md"
    base_rec["run_id"] = "OTHER_RUN"
    base_rec["project_id"] = "alpha"
    base_rec_path.write_text(json.dumps(base_rec, indent=2), encoding="utf-8")
    assert cli_check_claims(["--evidence-root", str(ws_base), "--strict", str(c_path)]) == 1
    capsys.readouterr()

    # Gate 17 regression: CLI finalization omitting --archetype / --contribution-type preserves started values.
    ws_g17 = tmp_path / "gate17_archetype"
    (ws_g17 / ".research" / "runs").mkdir(parents=True)
    (ws_g17 / "data").mkdir()
    (ws_g17 / "data" / "input.csv").write_text("x\n1\n", encoding="utf-8")
    (ws_g17 / "data" / "scores.csv").write_text("s\n1\n", encoding="utf-8")
    (ws_g17 / ".research" / "design_brief.md").write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n"
        "**Sharpened RQ**: Does simulation convergence hold?\n"
        "**Falsification condition**: Error > 0.1.\n\n"
        "## 3. Identifiability\nAnalytical bound.\n\n"
        "## 4. Validation plan\nConvergence plot.\n",
        encoding="utf-8",
    )
    in_arg = json.dumps([{"path": "data/input.csv"}])
    out_arg = json.dumps([{"path": "data/scores.csv"}])
    cli_g17_start = parser.parse_args(
        [
            "context",
            "record-run",
            "--vault",
            str(ws_g17),
            "--run-id",
            "R_SIM_1",
            "--command-text",
            "python sim.py",
            "--archetype",
            "simulation",
            "--contribution-type",
            "methodological",
            "--status",
            "started",
            "--classification",
            "confirmatory",
            "--inputs-json",
            in_arg,
        ]
    )
    assert context_dispatch(cli_g17_start, None) == 0
    capsys.readouterr()
    cli_g17_close = parser.parse_args(
        [
            "context",
            "record-run",
            "--vault",
            str(ws_g17),
            "--run-id",
            "R_SIM_1",
            "--command-text",
            "python sim.py",
            "--inputs-json",
            in_arg,
            "--outputs-json",
            out_arg,
        ]
    )
    assert context_dispatch(cli_g17_close, None) == 0
    closed_sim = json.loads(capsys.readouterr().out)["receipt"]
    assert closed_sim["archetype"] == "simulation"
    assert closed_sim["contribution_type"] == "methodological"
    assert closed_sim["design_revision"]["classification"] == "confirmatory"
    assert closed_sim["design_revision"]["plan_version"] == 1
    assert verify_run_receipts(ws_g17, strict=True)["ok"] is True

    # Explicit relabeling at close deviates cleanly and fails --classification confirmatory.
    cli_g17_start2 = parser.parse_args(
        [
            "context",
            "record-run",
            "--vault",
            str(ws_g17),
            "--run-id",
            "R_SIM_2",
            "--command-text",
            "python sim.py",
            "--archetype",
            "simulation",
            "--contribution-type",
            "methodological",
            "--status",
            "started",
            "--classification",
            "confirmatory",
            "--inputs-json",
            in_arg,
        ]
    )
    assert context_dispatch(cli_g17_start2, None) == 0
    capsys.readouterr()
    cli_g17_relabel = parser.parse_args(
        [
            "context",
            "record-run",
            "--vault",
            str(ws_g17),
            "--run-id",
            "R_SIM_2",
            "--command-text",
            "python sim.py",
            "--archetype",
            "empirical",
            "--classification",
            "confirmatory",
            "--inputs-json",
            in_arg,
            "--outputs-json",
            out_arg,
        ]
    )
    assert context_dispatch(cli_g17_relabel, None) == 1
    capsys.readouterr()

    # Gate 18 regression 1: new run ID changing only archetype or contribution_type cannot hold confirmatory v1.
    with pytest.raises(ValueError, match="deviated"):
        record_run_receipt(
            ws_g17,
            run_id="R_NEW_ARCH",
            archetype="empirical",
            contribution_type="methodological",
            command_or_procedure="python sim.py",
            inputs=[{"path": "data/input.csv"}],
            outputs=[{"path": "data/scores.csv"}],
            status="completed",
            classification="confirmatory",
        )
    with pytest.raises(ValueError, match="deviated"):
        record_run_receipt(
            ws_g17,
            run_id="R_NEW_CONTRIB",
            archetype="simulation",
            contribution_type="empirical_delta",
            command_or_procedure="python sim.py",
            inputs=[{"path": "data/input.csv"}],
            outputs=[{"path": "data/scores.csv"}],
            status="completed",
            classification="confirmatory",
        )

    # Gate 18 regression 2: workspace run-receipt-save omitting labels preserves simulation/methodological in an empirical project.
    from research_hub.workspace.service import WorkspaceService

    ws_svc_root = tmp_path / "gate18_ws_service"
    ws_svc_root.mkdir()
    svc = WorkspaceService(ws_svc_root)
    svc.dispatch(
        "project",
        "create",
        {"id": "p1", "title": "Empirical Proj", "archetype": "empirical", "contribution_type": "empirical_delta"},
    )
    p1_dir = svc.workspace.project_dir("p1")
    (svc.workspace.root / "in.csv").write_text("x\n1\n", encoding="utf-8")
    (svc.workspace.root / "out.csv").write_text("y\n1\n", encoding="utf-8")
    (p1_dir / "design_brief.md").write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n"
        "**Sharpened RQ**: Does simulation converge?\n"
        "**Falsification condition**: Error > 0.1.\n\n"
        "## 3. Identifiability\nAnalytical bound.\n\n"
        "## 4. Validation plan\nConvergence check.\n",
        encoding="utf-8",
    )
    svc.dispatch(
        "project",
        "run-receipt-save",
        {
            "project_id": "p1",
            "run_id": "R_WS_1",
            "command_or_procedure": "python sim.py",
            "archetype": "simulation",
            "contribution_type": "methodological",
            "status": "started",
            "classification": "confirmatory",
            "inputs": [{"path": "in.csv"}],
        },
    )
    ws_close = svc.dispatch(
        "project",
        "run-receipt-save",
        {
            "project_id": "p1",
            "run_id": "R_WS_1",
            "command_or_procedure": "python sim.py",
            "status": "completed",
            "inputs": [{"path": "in.csv"}],
            "outputs": [{"path": "out.csv"}],
        },
    )
    assert ws_close["receipt"]["archetype"] == "simulation"
    assert ws_close["receipt"]["contribution_type"] == "methodological"
    assert ws_close["receipt"]["design_revision"]["classification"] == "confirmatory"
    assert ws_close["receipt"]["design_revision"]["plan_version"] == 1
    assert verify_run_receipts(svc.workspace.root, project_id="p1", strict=True)["ok"] is True

    # Gate 19 regression 1: duplicate claim IDs fail BOTH check-claims --strict and check-figures --strict.
    dup_claims_ws = tmp_path / "gate19_dup_claims"
    (dup_claims_ws / ".paper").mkdir(parents=True)
    (dup_claims_ws / "data").mkdir()
    (dup_claims_ws / "outputs").mkdir()
    (dup_claims_ws / "data" / "a.csv").write_text("x\n1\n", encoding="utf-8")
    (dup_claims_ws / "data" / "b.csv").write_text("x\n2\n", encoding="utf-8")
    (dup_claims_ws / "outputs" / "fig1.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    dup_claims_p = dup_claims_ws / ".paper" / "claims.yml"
    dup_figs_p = dup_claims_ws / ".paper" / "figures.yml"
    dup_claims_p.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "First C1",
                        "evidence_type": "dataset_output",
                        "execution_status": "completed",
                        "evidence_artifacts": ["data/a.csv"],
                        "status": "supported",
                    },
                    {
                        "id": "C1",
                        "text": "Second duplicate C1",
                        "evidence_type": "dataset_output",
                        "execution_status": "completed",
                        "evidence_artifacts": ["data/b.csv"],
                        "figure_or_table": ["Fig1"],
                        "status": "supported",
                    },
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    dup_figs_p.write_text(
        yaml.safe_dump(
            {
                "figures": [
                    {
                        "id": "Fig1",
                        "file": "outputs/fig1.png",
                        "source_data": ["data/a.csv"],
                        "supports_claims": ["C1"],
                        "status": "draft",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assert cli_check_claims(["--evidence-root", str(dup_claims_ws), "--strict", str(dup_claims_p)]) == 1
    capsys.readouterr()
    assert cli_check_figures(["--evidence-root", str(dup_claims_ws), "--strict", str(dup_figs_p)]) == 1
    capsys.readouterr()

    # Gate 19 regression 2: action prepare requires strict JSON boolean for include_restricted_sources.
    from research_hub.workspace.service import WorkspaceError

    with pytest.raises(WorkspaceError, match="boolean"):
        svc.dispatch(
            "action",
            "prepare",
            {"project_id": "p1", "task_ids": ["t1"], "include_restricted_sources": "false"},
        )

    # Gate 20 regression 1: embedded figure provenance_na_reason: "not-applicable: TODO" fails --strict.
    na_ws = tmp_path / "gate20_na"
    (na_ws / ".paper").mkdir(parents=True)
    (na_ws / "outputs").mkdir()
    (na_ws / "outputs" / "res.csv").write_text("x\n1\n", encoding="utf-8")
    na_claims = na_ws / ".paper" / "claims.yml"
    na_figs = na_ws / ".paper" / "figures.yml"
    na_claims.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Supported claim with embedded figure",
                        "evidence_type": "dataset_output",
                        "execution_status": "completed",
                        "evidence_artifacts": ["outputs/res.csv"],
                        "figure_or_table": ["Fig1"],
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    na_figs.write_text(
        yaml.safe_dump(
            {
                "figures": [
                    {
                        "id": "Fig1",
                        "file": "embedded-in-manuscript",
                        "supports_claims": ["C1"],
                        "provenance_na_reason": "not-applicable: TODO",
                        "status": "draft",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assert cli_check_figures(["--evidence-root", str(na_ws), "--strict", str(na_figs)]) == 1
    capsys.readouterr()

    # Gate 20 regression 2: source-only evidence PDF keeps output_bytes_verified=False; stale source_text_blob doesn't KeyError!
    from research_hub.workspace import text_intake as ws_text_intake

    ws_src_root = tmp_path / "gate20_src_only"
    ws_src_root.mkdir()
    src_svc = WorkspaceService(ws_src_root)
    src_svc.dispatch("project", "create", {"id": "sp1", "title": "Source Only", "archetype": "empirical"})
    (src_svc.workspace.root / "paper.pdf").write_bytes(b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n")
    srec = src_svc.workspace.add_record("sp1", kind="source", data={"title": "Paper", "locator": "paper.pdf"})
    src_svc.workspace.register_artifact("sp1", path="paper.pdf", role="evidence", source_record_id=srec["id"])
    snap_src = src_svc.dispatch("project", "show", {"project_id": "sp1"})
    assert snap_src["decision_preview"]["evidence_states"]["output_bytes_verified"] is False

    # Stale SQLite source_text_blob must not raise KeyError: 'path' in project show or decision-preview.
    from research_hub.workspace import _source_storage
    import hashlib as _hl

    blob_art_id = "art-blob-1"
    blob_bytes = b"Original text."
    blob_sha = _hl.sha256(blob_bytes).hexdigest()
    blob_body = {
        "id": blob_art_id,
        "project_id": "sp1",
        "source_record_id": srec["id"],
        "storage": {"kind": "workspace_blob", "version": 1, "blob_id": blob_art_id},
        "format": "txt",
        "sha256": blob_sha,
        "byte_length": len(blob_bytes),
        "role": "evidence",
        "current": True,
    }
    with src_svc.workspace.db(write=True) as db:
        _source_storage.initialize(db)
        db.execute("INSERT INTO artifacts VALUES (?,?,?)", (blob_art_id, "sp1", json.dumps(blob_body)))
        db.execute(
            "INSERT INTO source_text_blobs VALUES (?,?,?,?,?,?,?,?)",
            (blob_art_id, "sp1", srec["id"], 1, "txt", _hl.sha256(b"Tampered!!").hexdigest(), len(b"Tampered!!"), b"Tampered!!"),
        )
    show_stale = src_svc.dispatch("project", "show", {"project_id": "sp1"})
    prev_stale = src_svc.dispatch("project", "decision-preview", {"project_id": "sp1"})
    assert show_stale["decision_preview"]["evidence_states"]["stale_upstream_digest"] is True
    assert f"hub-source:{srec['id']}" in prev_stale["preview"]["stale_artifacts"]
    assert prev_stale["preview"]["stale_artifacts"] == show_stale["decision_preview"]["stale_artifacts"]


def test_gate21_remediations(tmp_path, capsys, monkeypatch):
    import hashlib
    from pathlib import Path
    import yaml

    from research_hub import run_provenance
    from research_hub.paper_memory import cli_check_figures
    from research_hub.workflow_runtime import (
        WorkflowContractError,
        decide_workflow,
        initialize_workflow,
        load_state,
        prepare_gated_action,
        validate_workflow,
    )
    from research_hub.workspace.service import WorkspaceService
    from research_hub.workspace.core import build_decision_preview

    # 1. Experiment authorization binds canonical design_brief.md SHA-256.
    wf_root = tmp_path / "gate21_wf"
    (wf_root / ".research").mkdir(parents=True)
    brief_path = wf_root / ".research" / "design_brief.md"
    brief_path.write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n"
        "**Sharpened RQ**: Does bounded model lower error?\n"
        "**Falsification condition**: Held-out error >= baseline.\n\n"
        "## 3. Identifiability\nPrimary endpoint: mean absolute error.\n\n"
        "## 4. Validation plan\nSeeded baseline + ablation.\n",
        encoding="utf-8",
    )
    wf_init = initialize_workflow(wf_root, workflow_id="gate21-auth")
    state_path = Path(wf_init["state_path"])
    action = {
        "action_id": "run-pilot",
        "tool": "executor",
        "mode": "write",
        "scope": ["scripts/run_pilot.py"],
        "input_hashes": [],
        "parameters_hash": "b" * 64,
        "validation_contract": "pytest passes",
    }
    prep1 = prepare_gated_action(state_path, action, gate="experiment_authorization")
    assert validate_workflow(state_path)["ok"] is True

    # Replacing primary endpoint in locked brief invalidates pending action and decision.
    brief_path.write_text(
        brief_path.read_text(encoding="utf-8").replace("mean absolute error", "maximum absolute error"),
        encoding="utf-8",
    )
    assert validate_workflow(state_path)["ok"] is False
    with pytest.raises(WorkflowContractError, match="does not match current design_brief.md"):
        decide_workflow(
            state_path,
            outcome="accept",
            actor="human:lead",
            rationale="Stale endpoint",
            action_hash=prep1["action_hash"],
            _local_confirmation=_LOCAL_TTY_CONFIRMATION,
        )

    # Omitting bound digest in state fails validate_workflow too.
    missing_bound = load_state(state_path)
    missing_bound["pending_action"]["resource_bounds"].pop("design_brief_sha256", None)
    state_path.write_text(yaml.safe_dump(missing_bound, sort_keys=False), encoding="utf-8")
    assert validate_workflow(state_path)["ok"] is False

    # Recording human revision clears stale pending_action, and re-preparing emits a new action_hash and validates cleanly.
    decide_workflow(
        state_path,
        outcome="revise",
        actor="human:lead",
        rationale="Brief updated; re-prepare gated action",
        action_hash=prep1["action_hash"],
    )
    prep2 = prepare_gated_action(state_path, action, gate="experiment_authorization")
    assert prep2["action_hash"] != prep1["action_hash"]
    assert validate_workflow(state_path)["ok"] is True

    # 2. Strict figure validation rejects placeholder provenance_na_reason and embedded_locator tokens.
    fig_ws = tmp_path / "gate21_figs"
    (fig_ws / ".research").mkdir(parents=True)
    (fig_ws / "outputs").mkdir(parents=True)
    (fig_ws / "manuscript").mkdir(parents=True)
    (fig_ws / "outputs" / "res.csv").write_text("x,y\n1,2\n", encoding="utf-8")
    doc_file = fig_ws / "manuscript" / "paper.md"
    doc_bytes = b"# Paper\n\nFigure 1 inline.\n"
    doc_file.write_bytes(doc_bytes)
    doc_sha = hashlib.sha256(doc_bytes).hexdigest()

    (fig_ws / ".research" / "claims.yml").write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Supported claim with embedded figure",
                        "evidence_type": "dataset_output",
                        "execution_status": "completed",
                        "evidence_artifacts": ["outputs/res.csv"],
                        "figure_or_table": ["Fig1"],
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    fig_yaml = fig_ws / ".research" / "figures.yml"
    fig_yaml.write_text(
        yaml.safe_dump(
            {
                "figures": [
                    {
                        "id": "Fig1",
                        "file": "embedded-in-manuscript",
                        "supports_claims": ["C1"],
                        "provenance_na_reason": "not-applicable: <reason>",
                        "status": "draft",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assert cli_check_figures(["--evidence-root", str(fig_ws), "--strict", str(fig_yaml)]) == 1
    assert "provenance_na_reason" in capsys.readouterr().err

    for bad_loc in ("N/A", "pending"):
        fig_yaml.write_text(
            yaml.safe_dump(
                {
                    "figures": [
                        {
                            "id": "Fig1",
                            "file": "embedded-in-manuscript",
                            "supports_claims": ["C1"],
                            "document_path": "manuscript/paper.md",
                            "document_sha256": doc_sha,
                            "source_data": ["outputs/res.csv"],
                            "embedded_locator": bad_loc,
                            "status": "draft",
                        }
                    ]
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        assert cli_check_figures(["--evidence-root", str(fig_ws), "--strict", str(fig_yaml)]) == 1
        assert "embedded_locator" in capsys.readouterr().err

    fig_yaml.write_text(
        yaml.safe_dump(
            {
                "figures": [
                    {
                        "id": "Fig1",
                        "file": "embedded-in-manuscript",
                        "supports_claims": ["C1"],
                        "document_path": "manuscript/paper.md",
                        "document_sha256": doc_sha,
                        "source_data": ["outputs/res.csv"],
                        "embedded_locator": "Section 4, Figure 1 (p. 6)",
                        "status": "draft",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assert cli_check_figures(["--evidence-root", str(fig_ws), "--strict", str(fig_yaml)]) == 0
    capsys.readouterr()

    # 3. Stale source marks only its own claims affected (both explicit source_record_id and locator fallback),
    # and build_decision_preview reads run receipts only once.
    for mode in ("explicit", "locator"):
        ws_root = tmp_path / f"gate21_claims_{mode}"
        ws_root.mkdir()
        svc = WorkspaceService(ws_root)
        svc.dispatch("project", "create", {"id": "p1", "title": "Isolated Claims", "archetype": "empirical"})
        (ws_root / "s1.txt").write_text("source 1 v1", encoding="utf-8")
        (ws_root / "s2.txt").write_text("source 2 v1", encoding="utf-8")
        s1 = svc.workspace.add_record("p1", kind="source", data={"title": "Source 1", "locator": "s1.txt"})
        s2 = svc.workspace.add_record("p1", kind="source", data={"title": "Source 2", "locator": "s2.txt"})
        if mode == "explicit":
            svc.workspace.register_artifact("p1", path="s1.txt", role="evidence", source_record_id=s1["id"])
            svc.workspace.register_artifact("p1", path="s2.txt", role="evidence", source_record_id=s2["id"])
        else:
            svc.workspace.register_artifact("p1", path="s1.txt", role="evidence")
            svc.workspace.register_artifact("p1", path="s2.txt", role="evidence")
        c1 = svc.workspace.add_record("p1", kind="claim", data={"text": "Claim 1", "source_ids": [s1["id"]]})
        c2 = svc.workspace.add_record("p1", kind="claim", data={"text": "Claim 2", "source_ids": [s2["id"]]})

        (ws_root / "s1.txt").write_text("source 1 modified", encoding="utf-8")
        preview = svc.dispatch("project", "decision-preview", {"project_id": "p1"})["preview"]
        assert c1["id"] in preview["affected_claims"]
        assert c2["id"] not in preview["affected_claims"]

        if mode == "explicit":
            calls = 0
            orig_load = run_provenance.load_run_receipts

            def _counting_load(*args, **kwargs):
                nonlocal calls
                calls += 1
                return orig_load(*args, **kwargs)

            monkeypatch.setattr(run_provenance, "load_run_receipts", _counting_load)
            snap_preview = build_decision_preview(svc.workspace, "p1")
            monkeypatch.undo()
            assert calls == 1
            assert snap_preview["affected_claims"] == preview["affected_claims"]


def test_gate22_remediations(tmp_path, capsys, monkeypatch):
    import hashlib
    import json
    from pathlib import Path
    from types import SimpleNamespace
    import yaml

    from research_hub import run_provenance
    from research_hub.context_cli import context_audit
    from research_hub.paper_memory import cli_check_figures
    from research_hub.workflow_runtime import (
        WorkflowContractError,
        initialize_workflow,
        load_state,
        prepare_gated_action,
        validate_workflow,
    )
    from research_hub.workspace.service import WorkspaceService

    # 1. Symlink / out-of-scope design_brief.md never raises ValueError or reads outside bytes.
    wf_root = tmp_path / "gate22_wf"
    (wf_root / ".research").mkdir(parents=True)
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_brief = outside_dir / "design_brief.md"
    outside_brief.write_text("# secret\n", encoding="utf-8")
    brief_path = wf_root / ".research" / "design_brief.md"
    brief_path.write_text("# placeholder\n", encoding="utf-8")

    wf_init = initialize_workflow(wf_root, workflow_id="gate22-scope")
    state_path = Path(wf_init["state_path"])
    action = {
        "action_id": "run-pilot",
        "tool": "executor",
        "mode": "write",
        "scope": ["scripts/run_pilot.py"],
        "input_hashes": [],
        "parameters_hash": "b" * 64,
        "validation_contract": "pytest passes",
    }

    orig_resolve = Path.resolve
    orig_read_bytes = Path.read_bytes

    def _escaped_resolve(self, *args, **kwargs):
        if self == brief_path:
            return outside_brief
        return orig_resolve(self, *args, **kwargs)

    def _guarded_read_bytes(self):
        if self in {brief_path, outside_brief}:
            raise AssertionError(f"must not read out-of-scope brief: {self}")
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "resolve", _escaped_resolve)
    monkeypatch.setattr(Path, "read_bytes", _guarded_read_bytes)
    with pytest.raises(WorkflowContractError, match="canonical design_brief.md"):
        prepare_gated_action(state_path, action, gate="experiment_authorization")
    exec_doc = load_state(state_path)
    exec_doc["current_stage"] = "execute"
    state_path.write_text(yaml.safe_dump(exec_doc, sort_keys=False), encoding="utf-8")
    report = validate_workflow(state_path)
    assert report["ok"] is False
    assert any("escapes allowed workflow root" in f["message"] for f in report["findings"])
    monkeypatch.undo()

    # 2. Formatted and partial placeholder embedded_locators fail strict figure check.
    fig_ws = tmp_path / "gate22_figs"
    (fig_ws / ".research").mkdir(parents=True)
    (fig_ws / "outputs").mkdir(parents=True)
    (fig_ws / "manuscript").mkdir(parents=True)
    (fig_ws / "outputs" / "res.csv").write_text("x,y\n1,2\n", encoding="utf-8")
    doc_bytes = b"# Paper\n\nFigure 1 inline.\n"
    (fig_ws / "manuscript" / "paper.md").write_bytes(doc_bytes)
    doc_sha = hashlib.sha256(doc_bytes).hexdigest()
    (fig_ws / ".research" / "claims.yml").write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Supported claim with embedded figure",
                        "evidence_type": "dataset_output",
                        "execution_status": "completed",
                        "evidence_artifacts": ["outputs/res.csv"],
                        "figure_or_table": ["Fig1"],
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    fig_yml = fig_ws / ".research" / "figures.yml"
    for bad_loc in ("**N/A**", "Figure <number>", "Section [number]"):
        fig_yml.write_text(
            yaml.safe_dump(
                {
                    "figures": [
                        {
                            "id": "Fig1",
                            "file": "embedded-in-manuscript",
                            "supports_claims": ["C1"],
                            "document_path": "manuscript/paper.md",
                            "document_sha256": doc_sha,
                            "source_data": ["outputs/res.csv"],
                            "embedded_locator": bad_loc,
                            "status": "draft",
                        }
                    ]
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        assert cli_check_figures(["--evidence-root", str(fig_ws), "--strict", str(fig_yml)]) == 1
        assert "embedded_locator" in capsys.readouterr().err

    # 3. context_audit reads run receipts only once (single verified snapshot).
    audit_ws = tmp_path / "gate22_audit"
    (audit_ws / ".research" / "runs").mkdir(parents=True)
    (audit_ws / ".research" / "project_manifest.yml").write_text(
        yaml.safe_dump(
            {
                "project_name": "Audit",
                "research_area": "ML",
                "research_question": "Q",
                "current_stage": "experiments",
                "last_updated": "2026-11-29",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (audit_ws / ".research" / "experiment_matrix.yml").write_text(
        "experiments:\n  - id: E1\n    status: complete\n",
        encoding="utf-8",
    )
    audit_calls = 0
    orig_audit_load = run_provenance.load_run_receipts

    def _counting_audit_load(*args, **kwargs):
        nonlocal audit_calls
        audit_calls += 1
        return orig_audit_load(*args, **kwargs)

    monkeypatch.setattr(run_provenance, "load_run_receipts", _counting_audit_load)
    assert context_audit(SimpleNamespace(vault=str(audit_ws), strict=True), None) == 1
    monkeypatch.undo()
    capsys.readouterr()
    assert audit_calls == 1

    # 4. Malformed receipt ('inputs': 1) and rejected receipt referencing stale analysis.csv do not crash or mask affected_claims.
    pv_ws = tmp_path / "gate22_preview"
    pv_ws.mkdir()
    svc = WorkspaceService(pv_ws)
    svc.dispatch("project", "create", {"id": "p2", "title": "Rejected Receipt", "archetype": "empirical"})
    (pv_ws / "outputs").mkdir(parents=True)
    (pv_ws / "outputs" / "analysis.csv").write_text("metric\n0.8\n", encoding="utf-8")
    svc.workspace.register_artifact("p2", path="outputs/analysis.csv", role="analysis")
    ana = svc.workspace.add_record(
        "p2",
        kind="analysis",
        data={"question": "Q", "method": "M", "result": "0.8", "limitation": "L"},
    )
    c_ana = svc.workspace.add_record("p2", kind="claim", data={"text": "Analysis Claim", "analysis_ids": [ana["id"]]})
    runs_dir = pv_ws / ".research" / "projects" / "p2" / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    (runs_dir / "R_BAD.json").write_text(
        json.dumps({"run_id": "R_BAD", "project_id": "p2", "inputs": 1}),
        encoding="utf-8",
    )
    (runs_dir / "R_STALE.json").write_text(
        json.dumps({"run_id": "R_STALE", "project_id": "p2", "inputs": [{"path": "outputs/analysis.csv"}]}),
        encoding="utf-8",
    )
    (pv_ws / "outputs" / "analysis.csv").write_text("metric\n0.5\n", encoding="utf-8")
    preview = svc.dispatch("project", "decision-preview", {"project_id": "p2"})
    assert preview["ok"] is True
    assert c_ana["id"] in preview["preview"]["affected_claims"]


def test_gate23_remediations(tmp_path, capsys, monkeypatch):
    import hashlib
    import json
    from pathlib import Path
    from types import SimpleNamespace
    import yaml

    from research_hub import paper_memory, run_provenance
    from research_hub.context_cli import context_audit
    from research_hub.design_brief import check_design_brief_readiness
    from research_hub.paper_memory import cli_check_figures
    from research_hub.workflow_runtime import (
        WorkflowContractError,
        initialize_workflow,
        prepare_gated_action,
        validate_workflow,
    )
    from research_hub.workspace.service import WorkspaceService

    # 1. Sibling project symlink / redirect on state path cannot read sibling design_brief.md or mutate sibling state.
    sib_ws = tmp_path / "gate23_sib"
    proj_a_dir = sib_ws / ".research" / "projects" / "proj-a"
    proj_b_dir = sib_ws / ".research" / "projects" / "proj-b"
    proj_a_dir.mkdir(parents=True)
    proj_b_dir.mkdir(parents=True)
    sib_brief = proj_b_dir / "design_brief.md"
    sib_brief.write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n**Sharpened RQ**: Sibling RQ.\n**Falsification condition**: Sibling fails.\n\n"
        "## 3. Identifiability\nStratified split.\n\n## 4. Validation plan\nSeeded baseline.\n",
        encoding="utf-8",
    )
    sib_state_b = Path(
        initialize_workflow(
            sib_ws,
            workflow_id="workspace-proj-b",
            state_path=proj_b_dir / "workflow_state.yml",
        )["state_path"]
    )
    before_b_bytes = sib_state_b.read_bytes()
    linked_state_a = proj_a_dir / "workflow_state.yml"

    orig_is_symlink = Path.is_symlink
    orig_resolve = Path.resolve
    orig_read_bytes = Path.read_bytes

    def _sib_symlink(self):
        if self == proj_a_dir:
            return True
        return orig_is_symlink(self)

    def _sib_resolve(self, *args, **kwargs):
        if self == proj_a_dir:
            return proj_b_dir
        if self == linked_state_a:
            return sib_state_b
        return orig_resolve(self, *args, **kwargs)

    def _guard_sib_brief(self):
        if self == sib_brief:
            raise AssertionError("must not read sibling design_brief.md across linked project dir")
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "is_symlink", _sib_symlink)
    monkeypatch.setattr(Path, "resolve", _sib_resolve)
    monkeypatch.setattr(Path, "read_bytes", _guard_sib_brief)
    report = validate_workflow(linked_state_a)
    assert report["ok"] is False
    assert any("symlink" in f["message"] for f in report["findings"])
    with pytest.raises(WorkflowContractError, match="symlink"):
        prepare_gated_action(
            linked_state_a,
            {
                "action_id": "run-pilot",
                "tool": "executor",
                "mode": "write",
                "scope": ["scripts/run_pilot.py"],
                "input_hashes": [],
                "parameters_hash": "b" * 64,
                "validation_contract": "pytest passes",
            },
            gate="experiment_authorization",
        )
    monkeypatch.undo()
    assert sib_state_b.read_bytes() == before_b_bytes

    # 2. Design brief pipe table without outer pipes flags not-applicable placeholder cells.
    tbl_brief = tmp_path / "tbl_design_brief.md"
    tbl_brief.write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n"
        "**Sharpened RQ**: Does model beat baseline?\n"
        "**Falsification condition**: Held-out score <= baseline.\n\n"
        "## 3. Identifiability\nStratified split.\n\n"
        "## 4. Validation plan\n\n"
        "Metric | Threshold\n"
        "Calibration | not-applicable: [reason]\n",
        encoding="utf-8",
    )
    tbl_info = check_design_brief_readiness(tbl_brief, target_stage="confirmatory")
    assert tbl_info["ready_for_confirmatory"] is False

    # 3. Partial placeholder embedded_locator tokens fail strict figure check.
    fig_ws = tmp_path / "gate23_figs"
    (fig_ws / ".research").mkdir(parents=True)
    (fig_ws / "outputs").mkdir(parents=True)
    (fig_ws / "manuscript").mkdir(parents=True)
    (fig_ws / "outputs" / "res.csv").write_text("x,y\n1,2\n", encoding="utf-8")
    doc_bytes = b"# Paper\n\nFigure 1 inline.\n"
    (fig_ws / "manuscript" / "paper.md").write_bytes(doc_bytes)
    doc_sha = hashlib.sha256(doc_bytes).hexdigest()
    (fig_ws / ".research" / "claims.yml").write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Supported claim with embedded figure",
                        "evidence_type": "dataset_output",
                        "execution_status": "completed",
                        "evidence_artifacts": ["outputs/res.csv"],
                        "figure_or_table": ["Fig1"],
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    fig_yml = fig_ws / ".research" / "figures.yml"
    for bad_loc in ("p. NA", "Figure NONE", "Section NOT APPLICABLE"):
        fig_yml.write_text(
            yaml.safe_dump(
                {
                    "figures": [
                        {
                            "id": "Fig1",
                            "file": "embedded-in-manuscript",
                            "supports_claims": ["C1"],
                            "document_path": "manuscript/paper.md",
                            "document_sha256": doc_sha,
                            "source_data": ["outputs/res.csv"],
                            "embedded_locator": bad_loc,
                            "status": "draft",
                        }
                    ]
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        assert cli_check_figures(["--evidence-root", str(fig_ws), "--strict", str(fig_yml)]) == 1
        assert "embedded_locator" in capsys.readouterr().err

    # 4. context_audit with .paper/claims.yml does not re-open run receipts via _load_known_runs.
    aud_ws = tmp_path / "gate23_audit_claims"
    (aud_ws / ".research").mkdir(parents=True)
    (aud_ws / ".paper").mkdir(parents=True)
    (aud_ws / "outputs").mkdir(parents=True)
    (aud_ws / "outputs" / "res.csv").write_text("x,y\n1,2\n", encoding="utf-8")
    (aud_ws / "data").mkdir(parents=True)
    (aud_ws / "data" / "train.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    brief_bytes = (
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n"
        "**Sharpened RQ**: Does bounded model beat baseline?\n"
        "**Falsification condition**: Held-out score <= baseline.\n\n"
        "## 3. Identifiability\nStratified split.\n\n"
        "## 4. Validation plan\nSeeded baseline.\n"
    ).encode("utf-8")
    (aud_ws / ".research" / "design_brief.md").write_bytes(brief_bytes)
    (aud_ws / ".research" / "project_manifest.yml").write_text(
        yaml.safe_dump(
            {
                "project_name": "AuditClaims",
                "research_area": "ML",
                "research_question": "Does bounded model beat baseline?",
                "current_stage": "experiments",
                "last_updated": "2026-11-29",
                "provenance": {
                    "brief_sha256": hashlib.sha256(brief_bytes).hexdigest(),
                    "brief_status": "locked",
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    run_provenance.record_run_receipt(
        aud_ws,
        run_id="R1",
        command_or_procedure="python run.py",
        archetype="empirical",
        inputs=[{"path": "data/train.csv", "split_role": "train"}],
        controls={"control_role": "primary", "outcome_polarity": "supporting"},
        outputs=[{"path": "outputs/res.csv", "metric_summary": "AUC=0.8"}],
    )
    (aud_ws / ".research" / "experiment_matrix.yml").write_text(
        "experiments:\n  - id: R1\n    status: complete\n",
        encoding="utf-8",
    )
    (aud_ws / ".research" / "run_log.md").write_text("# Run log\n- R1\n", encoding="utf-8")
    (aud_ws / ".paper" / "claims.yml").write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Model wins",
                        "evidence_type": "dataset_output",
                        "execution_status": "completed",
                        "scientific_outcome": "supporting",
                        "evidence_artifacts": ["outputs/res.csv"],
                        "run_ids": ["R1"],
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    load_calls = 0
    known_run_calls = 0
    orig_load = run_provenance.load_run_receipts
    orig_known = paper_memory._load_known_runs

    def _count_load(*args, **kwargs):
        nonlocal load_calls
        load_calls += 1
        return orig_load(*args, **kwargs)

    def _count_known(*args, **kwargs):
        nonlocal known_run_calls
        known_run_calls += 1
        return orig_known(*args, **kwargs)

    monkeypatch.setattr(run_provenance, "load_run_receipts", _count_load)
    monkeypatch.setattr(paper_memory, "_load_known_runs", _count_known)
    assert context_audit(SimpleNamespace(vault=str(aud_ws), strict=True), None) == 0
    monkeypatch.undo()
    aud_out = capsys.readouterr().out
    assert "[OK]   .paper/claims.yml validated" in aud_out
    assert load_calls == 1
    assert known_run_calls == 0

    # 5. Claim referencing an absent/disappeared run receipt is marked affected and stale in decision-preview.
    gone_ws = tmp_path / "gate23_gone_run"
    gone_ws.mkdir()
    svc_gone = WorkspaceService(gone_ws)
    svc_gone.dispatch("project", "create", {"id": "p3", "title": "Gone Run", "archetype": "empirical"})
    c_gone = svc_gone.workspace.add_record("p3", kind="claim", data={"text": "Missing Receipt Claim", "run_ids": ["R_GONE"]})
    prev_gone = svc_gone.dispatch("project", "decision-preview", {"project_id": "p3"})["preview"]
    assert c_gone["id"] in prev_gone["affected_claims"]
    assert prev_gone["evidence_states"]["stale_upstream_digest"] is True
    assert prev_gone["evidence_states"]["output_bytes_verified"] is False
    assert any("R_GONE" in err for err in prev_gone["run_errors"])


def test_gate24_remediations(tmp_path, capsys, monkeypatch):
    import hashlib
    import json
    from pathlib import Path
    from types import SimpleNamespace
    import yaml

    from research_hub import paper_memory, run_provenance
    from research_hub.context_cli import context_audit
    from research_hub.design_brief import check_design_brief_readiness
    from research_hub.workflow_runtime import (
        WorkflowContractError,
        initialize_workflow,
        prepare_external_action,
        workflow_status,
    )
    from research_hub.workspace.core import WorkspaceError
    from research_hub.workspace.service import WorkspaceService, call_workspace

    # 1. workflow_status / prepare_external_action reject linked state path before reading/writing sibling state.
    sib_ws = tmp_path / "gate24_sib"
    proj_a_dir = sib_ws / ".research" / "projects" / "proj-a"
    proj_b_dir = sib_ws / ".research" / "projects" / "proj-b"
    proj_a_dir.mkdir(parents=True)
    proj_b_dir.mkdir(parents=True)
    sib_state_b = Path(
        initialize_workflow(
            sib_ws,
            workflow_id="workspace-proj-b",
            state_path=proj_b_dir / "workflow_state.yml",
        )["state_path"]
    )
    sib_doc = yaml.safe_load(sib_state_b.read_text(encoding="utf-8"))
    sib_doc["pending_action"] = {
        "action_id": "sib-secret",
        "action_hash": "a" * 64,
        "gate": "scope_commitment",
        "tool": "executor",
        "mode": "write",
        "scope": ["scripts/sib.py"],
        "input_hashes": [],
        "parameters_hash": "b" * 64,
        "resource_bounds": {},
        "retry_count": 0,
        "max_retries": 1,
        "validation_contract": "secret sibling contract",
    }
    sib_state_b.write_text(yaml.safe_dump(sib_doc, sort_keys=False), encoding="utf-8")
    before_b_bytes = sib_state_b.read_bytes()
    linked_state_a = proj_a_dir / "workflow_state.yml"

    orig_is_symlink = Path.is_symlink
    orig_resolve = Path.resolve
    orig_read_text = Path.read_text

    def _sib_is_symlink(self):
        if self == proj_a_dir:
            return True
        return orig_is_symlink(self)

    def _sib_resolve(self, *args, **kwargs):
        if self == proj_a_dir:
            return proj_b_dir
        if self == linked_state_a:
            return sib_state_b
        return orig_resolve(self, *args, **kwargs)

    def _guard_sib_state_read(self, *args, **kwargs):
        if self == sib_state_b:
            raise AssertionError("must not read sibling workflow_state.yml")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_symlink", _sib_is_symlink)
    monkeypatch.setattr(Path, "resolve", _sib_resolve)
    monkeypatch.setattr(Path, "read_text", _guard_sib_state_read)
    st = workflow_status(linked_state_a)
    assert st["ok"] is False
    assert st["pending_action"] is None
    with pytest.raises(WorkflowContractError, match="symlink"):
        prepare_external_action(
            linked_state_a,
            {
                "action_id": "ext-1",
                "tool": "zotero",
                "mode": "write",
                "scope": ["zotero:collection/1"],
                "input_hashes": [],
                "parameters_hash": "c" * 64,
                "validation_contract": "ext ok",
            },
        )
    monkeypatch.undo()
    assert sib_state_b.read_bytes() == before_b_bytes

    # 2. decision-preview rejects linked child brief/workflow, and context_audit rejects linked project dir before reading sibling files.
    (proj_b_dir / "project_manifest.yml").write_text(
        yaml.safe_dump(
            {
                "project_name": "SibB",
                "research_area": "ML",
                "research_question": "Secret Sib RQ",
                "current_stage": "experiments",
                "last_updated": "2026-11-29",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    sib_manifest = proj_b_dir / "project_manifest.yml"

    def _guard_sib_manifest(self, *args, **kwargs):
        if self == sib_manifest:
            raise AssertionError("context_audit must not read sibling project_manifest.yml")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_symlink", _sib_is_symlink)
    monkeypatch.setattr(Path, "resolve", _sib_resolve)
    monkeypatch.setattr(Path, "read_text", _guard_sib_manifest)
    assert context_audit(SimpleNamespace(vault=str(sib_ws), project_id="proj-a", strict=True), None) == 1
    monkeypatch.undo()
    capsys.readouterr()

    pv_ws = tmp_path / "gate24_child_link"
    pv_ws.mkdir()
    svc_pv = WorkspaceService(pv_ws)
    svc_pv.dispatch("project", "create", {"id": "p1", "title": "Child Link", "archetype": "empirical"})
    child_brief = pv_ws / ".research" / "projects" / "p1" / "design_brief.md"
    outside_secret = tmp_path / "outside_brief.md"
    outside_secret.write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Sharpened RQ**: Secret.\n",
        encoding="utf-8",
    )
    child_brief.write_text("# placeholder\n", encoding="utf-8")

    def _child_symlink(self):
        if self == child_brief:
            return True
        return orig_is_symlink(self)

    def _child_resolve(self, *args, **kwargs):
        if self == child_brief:
            return outside_secret
        return orig_resolve(self, *args, **kwargs)

    def _guard_child_read(self, *args, **kwargs):
        if self in {child_brief, outside_secret}:
            raise AssertionError("decision-preview must not read linked child design_brief.md")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_symlink", _child_symlink)
    monkeypatch.setattr(Path, "resolve", _child_resolve)
    monkeypatch.setattr(Path, "read_text", _guard_child_read)
    res_bad = call_workspace(pv_ws, "project", "decision-preview", {"project_id": "p1"})
    assert res_bad["ok"] is False
    assert res_bad["code"] == "unsafe_path"
    monkeypatch.undo()

    # 3. Single-column table and unmatched-backtick table row reject placeholder cells.
    for row_md in (
        "| Validation |\n| --- |\n| not-applicable: [reason] |\n",
        "Step | Outcome\n--- | ---\n`Calibration | not-applicable: [reason]\n",
    ):
        tb = tmp_path / "tbl_edge.md"
        tb.write_text(
            "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
            "## 1. Research Question\n"
            "**Sharpened RQ**: Does model beat baseline?\n"
            "**Falsification condition**: Held-out score <= baseline.\n\n"
            "## 3. Identifiability\nStratified split.\n\n"
            f"## 4. Validation plan\n\n{row_md}",
            encoding="utf-8",
        )
        assert check_design_brief_readiness(tb, target_stage="confirmatory")["ready_for_confirmatory"] is False

    # 4. Artifact-only receipt ref (.research/runs/R1.json in evidence_artifacts without run_ids) reads R1.json only once.
    art_ws = tmp_path / "gate24_art_only_receipt"
    (art_ws / ".research").mkdir(parents=True)
    (art_ws / ".paper").mkdir(parents=True)
    (art_ws / "outputs").mkdir(parents=True)
    (art_ws / "data").mkdir(parents=True)
    (art_ws / "outputs" / "res.csv").write_text("x,y\n1,2\n", encoding="utf-8")
    (art_ws / "data" / "train.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    ab_bytes = (
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n"
        "**Sharpened RQ**: Does bounded model beat baseline?\n"
        "**Falsification condition**: Held-out score <= baseline.\n\n"
        "## 3. Identifiability\nStratified split.\n\n"
        "## 4. Validation plan\nSeeded baseline.\n"
    ).encode("utf-8")
    (art_ws / ".research" / "design_brief.md").write_bytes(ab_bytes)
    (art_ws / ".research" / "project_manifest.yml").write_text(
        yaml.safe_dump(
            {
                "project_name": "ArtReceipt",
                "research_area": "ML",
                "research_question": "Does bounded model beat baseline?",
                "current_stage": "experiments",
                "last_updated": "2026-11-29",
                "provenance": {"brief_sha256": hashlib.sha256(ab_bytes).hexdigest(), "brief_status": "locked"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    run_provenance.record_run_receipt(
        art_ws,
        run_id="R1",
        command_or_procedure="python run.py",
        archetype="empirical",
        inputs=[{"path": "data/train.csv", "split_role": "train"}],
        controls={"control_role": "primary", "outcome_polarity": "supporting"},
        outputs=[{"path": "outputs/res.csv", "metric_summary": "AUC=0.8"}],
    )
    (art_ws / ".research" / "experiment_matrix.yml").write_text("experiments:\n  - id: R1\n    status: complete\n", encoding="utf-8")
    (art_ws / ".research" / "run_log.md").write_text("# Run log\n- R1\n", encoding="utf-8")
    r1_json_path = (art_ws / ".research" / "runs" / "R1.json").resolve()
    r1_sha = hashlib.sha256(r1_json_path.read_bytes()).hexdigest()
    (art_ws / ".paper" / "claims.yml").write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Model wins",
                        "evidence_type": "run_receipt",
                        "execution_status": "completed",
                        "scientific_outcome": "supporting",
                        "evidence_artifacts": [".research/runs/R1.json", "outputs/res.csv"],
                        "artifact_digests": {".research/runs/R1.json": r1_sha},
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    r1_io_reads = 0
    orig_read_bytes = Path.read_bytes

    def _count_r1_text(self, *args, **kwargs):
        nonlocal r1_io_reads
        if self.resolve() == r1_json_path:
            r1_io_reads += 1
        return orig_read_text(self, *args, **kwargs)

    def _count_r1_bytes(self):
        nonlocal r1_io_reads
        if self.resolve() == r1_json_path:
            r1_io_reads += 1
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_text", _count_r1_text)
    monkeypatch.setattr(Path, "read_bytes", _count_r1_bytes)
    assert context_audit(SimpleNamespace(vault=str(art_ws), strict=True), None) == 0
    monkeypatch.undo()
    art_out = capsys.readouterr().out
    assert "[OK]   .paper/claims.yml validated" in art_out
    assert r1_io_reads == 1

    # 5. Draft brief & empty questions never claim human approval; locked brief + matching question aligns cleanly.
    rq_ws = tmp_path / "gate24_rq_approval"
    rq_ws.mkdir()
    svc_rq = WorkspaceService(rq_ws)
    svc_rq.dispatch("project", "create", {"id": "p2", "title": "RQ Approval", "archetype": "empirical"})
    rq_brief = rq_ws / ".research" / "projects" / "p2" / "design_brief.md"
    rq_brief.write_text(
        "---\nstatus: draft\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n"
        "**Sharpened RQ**: Draft unapproved RQ.\n"
        "**Falsification condition**: Metric <= baseline.\n\n"
        "## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nBaseline.\n",
        encoding="utf-8",
    )
    prev_draft = svc_rq.dispatch("project", "decision-preview", {"project_id": "p2"})["preview"]
    assert prev_draft["approved_question"] == ""
    assert prev_draft["rq_aligned"] is False

    rq_brief.write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n"
        "**Sharpened RQ**: Approved locked RQ.\n"
        "**Falsification condition**: Metric <= baseline.\n\n"
        "## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nBaseline.\n",
        encoding="utf-8",
    )
    prev_no_q = svc_rq.dispatch("project", "decision-preview", {"project_id": "p2"})["preview"]
    assert prev_no_q["approved_question"] == "Approved locked RQ."
    assert prev_no_q["rq_aligned"] is False

    svc_rq.workspace.add_record("p2", kind="question", data={"text": "Approved locked RQ."})
    prev_aligned = svc_rq.dispatch("project", "decision-preview", {"project_id": "p2"})["preview"]
    assert prev_aligned["approved_question"] == "Approved locked RQ."
    assert prev_aligned["rq_aligned"] is True

    # 6. Legacy stored claim with numeric run_ids does not crash project show or decision-preview.
    with svc_rq.workspace.db(write=True) as db:
        db.execute(
            "INSERT INTO records VALUES (?,?,?,?)",
            ("legacy-num-claim", "p2", "claim", json.dumps({"text": "Legacy Claim", "run_ids": 7})),
        )
    show_legacy = svc_rq.dispatch("project", "show", {"project_id": "p2"})
    assert show_legacy["ok"] is True
    assert "legacy-num-claim" in show_legacy["decision_preview"]["affected_claims"]
    assert any("legacy-num-claim" in err for err in show_legacy["decision_preview"]["run_errors"])


def test_gate25_remediations(tmp_path, capsys, monkeypatch):
    import json
    from pathlib import Path
    from types import SimpleNamespace
    import yaml

    from research_hub import run_provenance
    from research_hub.context_cli import context_audit
    from research_hub.design_brief import check_design_brief_readiness
    from research_hub.paper_memory import validate_claims_file
    from research_hub.workflow_runtime import WorkflowContractError, initialize_workflow
    from research_hub.workspace.service import WorkspaceService

    # 1. initialize_workflow with omitted --state rejects symlinked/redirected .research before resolving.
    init_ws = tmp_path / "gate25_init"
    init_ws.mkdir()
    redirected_dir = init_ws / "redirected"
    redirected_dir.mkdir()
    dot_research = init_ws / ".research"
    dot_research.mkdir()

    orig_is_symlink = Path.is_symlink
    orig_resolve = Path.resolve
    orig_read_text = Path.read_text

    def _redir_symlink(self):
        if self == dot_research:
            return True
        return orig_is_symlink(self)

    def _redir_resolve(self, *args, **kwargs):
        if self == dot_research:
            return redirected_dir
        if self == dot_research / "workflow_state.yml":
            return redirected_dir / "workflow_state.yml"
        return orig_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_symlink", _redir_symlink)
    monkeypatch.setattr(Path, "resolve", _redir_resolve)
    with pytest.raises(WorkflowContractError, match="symlink"):
        initialize_workflow(init_ws, workflow_id="wf-redir")
    monkeypatch.undo()
    assert not (redirected_dir / "workflow_state.yml").exists()

    # 2. context_audit rejects linked companion figures.yml and linked topic_dossier.gaps.yml without reading them;
    # run_provenance rejects Windows junction runs dirs redirecting inside .research.
    aud_ws = tmp_path / "gate25_aud"
    (aud_ws / ".research").mkdir(parents=True)
    (aud_ws / ".paper").mkdir(parents=True)
    (aud_ws / "outputs").mkdir()
    (aud_ws / "outputs" / "res.csv").write_text("x\n1\n", encoding="utf-8")
    gaps_file = aud_ws / ".research" / "topic_dossier.gaps.yml"
    gaps_file.write_text("gaps:\n  - id: G1\n    statement: Gap\n", encoding="utf-8")
    (aud_ws / ".research" / "design_brief.md").write_text(
        "---\nstatus: draft\nsource: \"#G1\"\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n**Sharpened RQ**: Gap\n\n## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nBase.\n",
        encoding="utf-8",
    )
    (aud_ws / ".research" / "project_manifest.yml").write_text(
        yaml.safe_dump(
            {
                "project_name": "Gate25",
                "research_area": "ML",
                "research_question": "Gap",
                "current_stage": "experiments",
                "last_updated": "2026-11-29",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (aud_ws / ".paper" / "claims.yml").write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Claim",
                        "evidence_type": "dataset_output",
                        "execution_status": "completed",
                        "scientific_outcome": "supporting",
                        "evidence_artifacts": ["outputs/res.csv"],
                        "figure_or_table": ["Fig1"],
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    figs_file = aud_ws / ".paper" / "figures.yml"
    figs_file.write_text("figures: []\n", encoding="utf-8")

    def _link_comp_symlink(self):
        if self in {gaps_file, figs_file}:
            return True
        return orig_is_symlink(self)

    def _guard_comp_read(self, *args, **kwargs):
        if self in {gaps_file, figs_file}:
            raise AssertionError(f"must not read linked companion file: {self}")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_symlink", _link_comp_symlink)
    monkeypatch.setattr(Path, "read_text", _guard_comp_read)
    rc_aud = context_audit(SimpleNamespace(vault=str(aud_ws), strict=True), None)
    monkeypatch.undo()
    aud_out = capsys.readouterr().out
    assert rc_aud == 1
    assert "topic_dossier.gaps.yml must not be a symlink" in aud_out
    assert ".paper/figures.yml must not be a symlink" in aud_out
    assert "companion figures.yml is missing" in aud_out

    # runs dir redirecting inside .research fails runs_dir_for_project even without is_symlink.
    junc_ws = tmp_path / "gate25_junc"
    pa_runs = junc_ws / ".research" / "projects" / "proj-a" / "runs"
    pb_runs = junc_ws / ".research" / "projects" / "proj-b" / "runs"
    pa_runs.mkdir(parents=True)
    pb_runs.mkdir(parents=True)

    def _junc_resolve(self, *args, **kwargs):
        if self == pa_runs:
            return orig_resolve(pb_runs, *args, **kwargs)
        return orig_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", _junc_resolve)
    with pytest.raises(ValueError, match="escapes"):
        run_provenance.runs_dir_for_project(junc_ws, "proj-a")
    monkeypatch.undo()

    # 3. Trailing escaped pipe 'Calibration | TODO value \\|' does not drop the cell from validation.
    esc_brief = tmp_path / "esc_pipe_brief.md"
    esc_brief.write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n"
        "**Sharpened RQ**: Does model beat baseline?\n"
        "**Falsification condition**: Held-out score <= baseline.\n\n"
        "## 3. Identifiability\nStratified split.\n\n"
        "## 4. Validation plan\n\n"
        "Calibration | TODO value \\|\n",
        encoding="utf-8",
    )
    assert check_design_brief_readiness(esc_brief, target_stage="confirmatory")["ready_for_confirmatory"] is False

    # 4. Out-of-canonical-runs receipt artifact (even with artifact_digests) does not fall through to read_text() or open('rb').
    import hashlib as _h25

    out_ws = tmp_path / "gate25_out_runs"
    (out_ws / ".research" / "other" / "runs").mkdir(parents=True)
    (out_ws / ".paper").mkdir(parents=True)
    rogue_json = (out_ws / ".research" / "other" / "runs" / "R2.json").resolve()
    rogue_bytes = json.dumps({"run_id": "R2"}).encode("utf-8")
    rogue_json.write_bytes(rogue_bytes)
    rogue_sha = _h25.sha256(rogue_bytes).hexdigest()
    claims_out = out_ws / ".paper" / "claims.yml"
    claims_out.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Claim",
                        "evidence_type": "run_receipt",
                        "execution_status": "completed",
                        "scientific_outcome": "supporting",
                        "evidence_artifacts": [".research/other/runs/R2.json"],
                        "artifact_digests": {".research/other/runs/R2.json": rogue_sha},
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    orig_open = Path.open

    def _guard_rogue_read(self, *args, **kwargs):
        if self.resolve() == rogue_json:
            raise AssertionError("must not read outside-canonical receipt via read_text()")
        return orig_read_text(self, *args, **kwargs)

    def _guard_rogue_open(self, *args, **kwargs):
        if self.resolve() == rogue_json:
            raise AssertionError("must not open outside-canonical receipt via Path.open()")
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _guard_rogue_read)
    monkeypatch.setattr(Path, "open", _guard_rogue_open)
    out_errs = validate_claims_file(claims_out, evidence_root=out_ws, strict=True, run_receipts=[])
    monkeypatch.undo()
    assert any("outside canonical runs directory" in e for e in out_errs)

    # 5. Explicit null in run_ids / source_ids / analysis_ids surfaces errors and marks affected_claims.
    null_ws = tmp_path / "gate25_null_links"
    null_ws.mkdir()
    svc_null = WorkspaceService(null_ws)
    svc_null.dispatch("project", "create", {"id": "pnull", "title": "Null Links", "archetype": "empirical"})
    (null_ws / "outputs").mkdir()
    (null_ws / "outputs" / "ana.csv").write_text("x\n1\n", encoding="utf-8")
    svc_null.workspace.register_artifact("pnull", path="outputs/ana.csv", role="analysis")
    for idx, field in enumerate(("run_ids", "source_ids", "analysis_ids"), start=1):
        cid = f"null-claim-{field}"
        with svc_null.workspace.db(write=True) as db:
            db.execute(
                "INSERT INTO records VALUES (?,?,?,?)",
                (cid, "pnull", "claim", json.dumps({"text": f"Null {field}", field: None})),
            )
        show_n = svc_null.dispatch("project", "show", {"project_id": "pnull"})
        assert show_n["ok"] is True
        assert show_n["decision_preview"]["evidence_states"]["output_bytes_verified"] is False
        assert cid in show_n["decision_preview"]["affected_claims"]
        assert any(field in err and cid in err for err in show_n["decision_preview"]["run_errors"])
        with svc_null.workspace.db(write=True) as db:
            db.execute("DELETE FROM records WHERE id=?", (cid,))


def test_gate26_remediations(tmp_path, capsys, monkeypatch):
    import hashlib
    import json
    from pathlib import Path
    import subprocess
    import yaml

    from research_hub import run_provenance
    from research_hub.design_brief import check_design_brief_readiness
    from research_hub.paper_memory import cli_check_claims
    from research_hub.workspace.service import WorkspaceService

    # 1. Standalone cli_check_claims --strict uses single-snapshot loader (1 read even with artifact_digests)
    # and rejects redirected runs directory inside .research.
    sc_ws = tmp_path / "gate26_standalone"
    (sc_ws / ".research").mkdir(parents=True)
    (sc_ws / ".paper").mkdir(parents=True)
    (sc_ws / "outputs").mkdir(parents=True)
    (sc_ws / "data").mkdir(parents=True)
    (sc_ws / "outputs" / "res.csv").write_text("x,y\n1,2\n", encoding="utf-8")
    (sc_ws / "data" / "train.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    (sc_ws / ".research" / "design_brief.md").write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n**Sharpened RQ**: Does model win?\n**Falsification condition**: Score <= baseline.\n\n"
        "## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nSeeded baseline.\n",
        encoding="utf-8",
    )
    run_provenance.record_run_receipt(
        sc_ws,
        run_id="R1",
        command_or_procedure="python run.py",
        archetype="empirical",
        inputs=[{"path": "data/train.csv", "split_role": "train"}],
        controls={"control_role": "primary", "outcome_polarity": "supporting"},
        outputs=[{"path": "outputs/res.csv", "metric_summary": "AUC=0.8"}],
    )
    r1_path = (sc_ws / ".research" / "runs" / "R1.json").resolve()
    r1_sha = hashlib.sha256(r1_path.read_bytes()).hexdigest()
    claims_yml = sc_ws / ".paper" / "claims.yml"
    claims_yml.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Model wins",
                        "evidence_type": "run_receipt",
                        "execution_status": "completed",
                        "scientific_outcome": "supporting",
                        "evidence_artifacts": [".research/runs/R1.json", "outputs/res.csv"],
                        "artifact_digests": {".research/runs/R1.json": r1_sha},
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    open_count = 0
    orig_read_text = Path.read_text
    orig_open = Path.open
    orig_resolve = Path.resolve

    def _c_open(self, *args, **kwargs):
        nonlocal open_count
        if orig_resolve(self) == r1_path:
            open_count += 1
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _c_open)
    assert cli_check_claims(["--evidence-root", str(sc_ws), "--strict", str(claims_yml)]) == 0
    monkeypatch.undo()
    capsys.readouterr()
    assert open_count == 1

    sib_runs = (sc_ws / ".research" / "sib_runs").resolve()
    sib_runs.mkdir()
    raw_runs = sc_ws / ".research" / "runs"

    def _redir_runs(self, *args, **kwargs):
        if self == raw_runs:
            return sib_runs
        return orig_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", _redir_runs)
    rc_redir = cli_check_claims(["--evidence-root", str(sc_ws), "--strict", str(claims_yml)])
    monkeypatch.undo()
    assert rc_redir == 1
    assert "escapes" in capsys.readouterr().err

    # 2. Intermediate linked subdir in dossier_gaps_path rejects dossier read cleanly.
    gap_ws = tmp_path / "gate26_gap_sub"
    res_dir = gap_ws / ".research"
    sub_dir = res_dir / "linked_sub"
    sub_dir.mkdir(parents=True)
    brief_g = res_dir / "design_brief.md"
    brief_g.write_text(
        "---\nstatus: draft\nsource: \"#G1\"\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n**Sharpened RQ**: Gap RQ\n\n## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nBase.\n",
        encoding="utf-8",
    )
    target_gaps = sub_dir / "topic_dossier.gaps.yml"
    target_gaps.write_text("gaps:\n  - id: G1\n    statement: Gap\n", encoding="utf-8")

    def _sub_symlink(self):
        if self == sub_dir:
            return True
        return False

    def _guard_gap_read(self, *args, **kwargs):
        if self.resolve() == target_gaps.resolve():
            raise AssertionError("must not read dossier through linked intermediate dir")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_symlink", _sub_symlink)
    monkeypatch.setattr(Path, "read_text", _guard_gap_read)
    g_info = check_design_brief_readiness(brief_g, dossier_gaps_path=target_gaps)
    monkeypatch.undo()
    assert any("escapes design brief directory" in w for w in g_info["advisory_warnings"])

    # 3. Ignored / failed git status records git_dirty=None (never False).
    ig_ws = tmp_path / "gate26_git_ignored"
    (ig_ws / ".research").mkdir(parents=True)
    (ig_ws / "outputs").mkdir(parents=True)
    (ig_ws / "data").mkdir(parents=True)
    (ig_ws / "outputs" / "res.csv").write_text("x\n1\n", encoding="utf-8")
    (ig_ws / "data" / "train.csv").write_text("a\n1\n", encoding="utf-8")
    (ig_ws / ".research" / "design_brief.md").write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n**Sharpened RQ**: RQ?\n**Falsification condition**: Fail.\n\n"
        "## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nBase.\n",
        encoding="utf-8",
    )
    orig_run = subprocess.run

    def _fake_git(cmd, *args, **kwargs):
        if cmd[:2] == ["git", "-C"] and "rev-parse" in cmd and "HEAD" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="deadbeef" * 5 + "\n", stderr="")
        if cmd[:2] == ["git", "-C"] and "--show-toplevel" in cmd:
            return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="not a git repo")
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _fake_git)
    rec_ig = run_provenance.record_run_receipt(
        ig_ws,
        run_id="R_IG",
        command_or_procedure="python run.py",
        archetype="empirical",
        inputs=[{"path": "data/train.csv", "split_role": "train"}],
        controls={"control_role": "primary", "outcome_polarity": "supporting"},
        outputs=[{"path": "outputs/res.csv", "metric_summary": "AUC=0.8"}],
    )
    monkeypatch.undo()
    assert rec_ig["receipt"]["execution"]["git_commit"] == "deadbeef" * 5
    assert rec_ig["receipt"]["execution"]["git_dirty"] is None

    # Calling validate_claims_file with run_receipts=[...] but WITHOUT receipt_digests still rejects bad artifact_digests.
    from research_hub.paper_memory import validate_claims_file

    bad_dig_claims = sc_ws / ".paper" / "claims_bad_dig.yml"
    bad_dig_claims.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C_BAD_DIG",
                        "text": "Model wins",
                        "evidence_type": "run_receipt",
                        "execution_status": "completed",
                        "scientific_outcome": "supporting",
                        "evidence_artifacts": [".research/runs/R1.json", "outputs/res.csv"],
                        "artifact_digests": {".research/runs/R1.json": "0" * 64},
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    loaded_r1 = run_provenance.load_run_receipts(sc_ws)
    assert any(
        "sha256 mismatch" in err
        for err in validate_claims_file(
            bad_dig_claims,
            evidence_root=sc_ws,
            strict=True,
            run_receipts=loaded_r1,
        )
    )

    # 4. Wholly null claim body triggers output_bytes_verified=False, run_errors, and affected_claims.
    wb_ws = tmp_path / "gate26_null_body"
    wb_ws.mkdir()
    svc_wb = WorkspaceService(wb_ws)
    svc_wb.dispatch("project", "create", {"id": "pwb", "title": "Null Body", "archetype": "empirical"})
    (wb_ws / "outputs").mkdir()
    (wb_ws / "outputs" / "ana.csv").write_text("x\n1\n", encoding="utf-8")
    svc_wb.workspace.register_artifact("pwb", path="outputs/ana.csv", role="analysis")
    with svc_wb.workspace.db(write=True) as db:
        db.execute("INSERT INTO records VALUES (?,?,?,?)", ("C1", "pwb", "claim", "null"))
    prev_wb = svc_wb.dispatch("project", "decision-preview", {"project_id": "pwb"})["preview"]
    assert prev_wb["evidence_states"]["output_bytes_verified"] is False
    assert "C1" in prev_wb["affected_claims"]
    assert any("C1" in err and "malformed body" in err for err in prev_wb["run_errors"])


def test_gate27_remediations(tmp_path, monkeypatch):
    import hashlib
    import json
    from pathlib import Path
    import yaml

    from research_hub import run_provenance
    from research_hub.design_brief import check_design_brief_readiness
    from research_hub.paper_memory import validate_claims_file, validate_figures_file

    # 1. Nested project receipt inputs/outputs/script_path and figures.yml source_data cannot escape into sibling .research/.
    sib_ws = tmp_path / "gate27_sib_scope"
    pa_dir = sib_ws / ".research" / "projects" / "proj-a"
    pb_dir = sib_ws / ".research" / "projects" / "proj-b"
    (pa_dir / "runs").mkdir(parents=True)
    (pa_dir / ".paper").mkdir(parents=True)
    (pb_dir / "runs").mkdir(parents=True)
    (pb_dir / "outputs").mkdir(parents=True)
    sib_out = pb_dir / "outputs" / "secret.csv"
    sib_out_bytes = b"secret,val\n1,2\n"
    sib_out.write_bytes(sib_out_bytes)
    sib_out_sha = hashlib.sha256(sib_out_bytes).hexdigest()
    sib_rec = pb_dir / "runs" / "R_SIB.json"
    sib_rec_bytes = json.dumps({"run_id": "R_SIB", "project_id": "proj-b"}).encode("utf-8")
    sib_rec.write_bytes(sib_rec_bytes)
    sib_rec_sha = hashlib.sha256(sib_rec_bytes).hexdigest()

    (pa_dir / "design_brief.md").write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n**Sharpened RQ**: RQ?\n**Falsification condition**: Fail.\n\n"
        "## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nBase.\n",
        encoding="utf-8",
    )
    pa_brief_sha = hashlib.sha256((pa_dir / "design_brief.md").read_bytes()).hexdigest()
    pa_receipt = {
        "schema_version": "1.0",
        "run_id": "R_A",
        "project_id": "proj-a",
        "archetype": "empirical",
        "design_revision": {
            "brief_path": ".research/projects/proj-a/design_brief.md",
            "brief_sha256": pa_brief_sha,
            "brief_status": "locked",
            "plan_version": 1,
            "classification": "confirmatory",
        },
        "execution": {"status": "completed", "command_or_procedure": "python run.py"},
        "inputs": [{"path": ".research/projects/proj-b/outputs/secret.csv", "sha256": sib_out_sha}],
        "controls": {"control_role": "primary", "outcome_polarity": "supporting"},
        "outputs": [{"path": ".research/projects/proj-b/outputs/secret.csv", "sha256": sib_out_sha}],
        "recorded_at": "2026-11-29T00:00:00Z",
    }
    (pa_dir / "runs" / "R_A.json").write_text(json.dumps(pa_receipt), encoding="utf-8")
    pa_claims = pa_dir / ".paper" / "claims.yml"
    pa_claims.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Claim",
                        "evidence_type": "run_receipt",
                        "execution_status": "completed",
                        "scientific_outcome": "supporting",
                        "evidence_artifacts": [".research/projects/proj-a/runs/R_A.json"],
                        "run_ids": ["R_A"],
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    pa_figs = pa_dir / ".paper" / "figures.yml"
    pa_figs.write_text(
        yaml.safe_dump(
            {
                "figures": [
                    {
                        "id": "Fig1",
                        "file": "embedded-in-manuscript",
                        "supports_claims": ["C1"],
                        "source_data": [{"path": ".research/projects/proj-b/runs/R_SIB.json", "sha256": sib_rec_sha}],
                        "embedded_locator": "Figure 1",
                        "status": "draft",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    orig_open = Path.open

    def _guard_sib_open(self, *args, **kwargs):
        if self.resolve() in {sib_out.resolve(), sib_rec.resolve()}:
            raise AssertionError(f"must not open/hash sibling file: {self}")
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _guard_sib_open)
    v_rep = run_provenance.verify_run_receipts(sib_ws, project_id="proj-a", strict=True)
    assert v_rep["ok"] is False
    assert any("outside project .research/ scope" in e for e in v_rep["errors"])
    c_errs = validate_claims_file(pa_claims, evidence_root=sib_ws, figures_file=None, strict=True)
    assert any("outside .research/projects/proj-a/" in e or "must belong to .research/projects/proj-a/" in e for e in c_errs)
    f_errs = validate_figures_file(pa_figs, evidence_root=sib_ws, claims_file=pa_claims, strict=True)
    monkeypatch.undo()
    assert any("must belong to .research/projects/proj-a/" in e for e in f_errs)

    # 2. Incomplete supplied receipt_digests={} fails closed without reopening R_A.json.
    r_a_resolved = (pa_dir / "runs" / "R_A.json").resolve()
    r_a_sha = hashlib.sha256(r_a_resolved.read_bytes()).hexdigest()
    pa_claims_dig = pa_dir / ".paper" / "claims_dig.yml"
    pa_claims_dig.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Claim",
                        "evidence_type": "run_receipt",
                        "execution_status": "completed",
                        "scientific_outcome": "supporting",
                        "evidence_artifacts": [".research/projects/proj-a/runs/R_A.json"],
                        "artifact_digests": {".research/projects/proj-a/runs/R_A.json": r_a_sha},
                        "run_ids": ["R_A"],
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    def _guard_ra_reopen(self, *args, **kwargs):
        if self.resolve() == r_a_resolved:
            raise AssertionError("must not reopen receipt when receipt_digests is incomplete")
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _guard_ra_reopen)
    dig_errs = validate_claims_file(
        pa_claims_dig,
        evidence_root=sib_ws,
        strict=True,
        run_receipts=[pa_receipt],
        receipt_digests={},
    )
    monkeypatch.undo()
    assert any("digest unavailable" in e for e in dig_errs)

    # 3. Dossier '..' traversal after subpath (linked_sub/../other.yml) rejected before YAML read.
    trav_ws = tmp_path / "gate27_dossier_dotdot"
    res_d = trav_ws / ".research"
    (res_d / "linked_sub").mkdir(parents=True)
    other_gaps = res_d / "other.yml"
    other_gaps.write_text("gaps:\n  - id: G1\n    statement: Gap\n", encoding="utf-8")
    b_trav = res_d / "design_brief.md"
    b_trav.write_text(
        "---\nstatus: draft\nsource: \"#G1\"\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n**Sharpened RQ**: Gap\n\n## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nBase.\n",
        encoding="utf-8",
    )
    dotdot_gaps = res_d / "linked_sub" / ".." / "other.yml"
    orig_read_text = Path.read_text

    def _guard_other_read(self, *args, **kwargs):
        if self.resolve() == other_gaps.resolve():
            raise AssertionError("must not read dossier referenced through '..' traversal")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _guard_other_read)
    trav_info = check_design_brief_readiness(b_trav, dossier_gaps_path=dotdot_gaps)
    monkeypatch.undo()
    assert any("escapes design brief directory" in w for w in trav_info["advisory_warnings"])

    # 4. dispose_candidate_paths skips children under previously unreadable snapshot directories.
    disp_ws = tmp_path / "gate27_dispose"
    (disp_ws / "restricted").mkdir(parents=True)
    preexisting = disp_ws / "restricted" / "preexisting.txt"
    preexisting.write_text("keep me", encoding="utf-8")
    disp_res = run_provenance.dispose_candidate_paths(
        disp_ws,
        paths=["restricted/preexisting.txt"],
        before_snapshot={"restricted": "__unreadable__:PermissionError"},
    )
    assert preexisting.exists()
    assert disp_res["removed"] == []
    assert "restricted/preexisting.txt" in disp_res["skipped"]


def test_gate28_remediations(tmp_path, capsys, monkeypatch):
    import hashlib
    import json
    from pathlib import Path
    from types import SimpleNamespace
    import yaml

    from research_hub import run_provenance
    from research_hub.context_cli import context_audit
    from research_hub.design_brief import check_design_brief_readiness
    from research_hub.paper_memory import validate_claims_file, validate_figures_file

    # 1. record_run_receipt refuses sibling-project .research/ inputs/outputs/script_path before hashing or writing.
    ws = tmp_path / "gate28_ws"
    pa = ws / ".research" / "projects" / "proj-a"
    pb = ws / ".research" / "projects" / "proj-b"
    (pa / ".paper").mkdir(parents=True)
    (pa / "runs").mkdir(parents=True)
    (pb / "outputs").mkdir(parents=True)
    (pb / "runs").mkdir(parents=True)
    sib_secret = pb / "outputs" / "secret.csv"
    sib_secret_bytes = b"k,v\n1,2\n"
    sib_secret.write_bytes(sib_secret_bytes)
    sib_sha = hashlib.sha256(sib_secret_bytes).hexdigest()
    sib_rec = pb / "runs" / "R_SIB.json"
    sib_rec_bytes = json.dumps({"run_id": "R_SIB", "project_id": "proj-b"}).encode("utf-8")
    sib_rec.write_bytes(sib_rec_bytes)
    sib_rec_sha = hashlib.sha256(sib_rec_bytes).hexdigest()

    (pa / "design_brief.md").write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n**Sharpened RQ**: RQ?\n**Falsification condition**: Fail.\n\n"
        "## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nBase.\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="escapes project .research/projects/proj-a/ scope"):
        run_provenance.record_run_receipt(
            ws,
            project_id="proj-a",
            run_id="R_SIB_REF",
            command_or_procedure="python run.py",
            archetype="empirical",
            inputs=[{"path": ".research/projects/proj-b/outputs/secret.csv"}],
            controls={"control_role": "primary", "outcome_polarity": "supporting"},
        )
    assert not (pa / "runs" / "R_SIB_REF.json").exists()

    # 2. Mixed-case .Research/ in sibling receipt/figure references is blocked without opening sibling files.
    pa_figs = pa / ".paper" / "figures.yml"
    pa_figs.write_text(
        yaml.safe_dump(
            {
                "figures": [
                    {
                        "id": "Fig1",
                        "file": "embedded-in-manuscript",
                        "source_data": [{"path": ".Research/projects/proj-b/runs/R_SIB.json", "sha256": sib_rec_sha}],
                        "embedded_locator": "Figure 1",
                        "status": "draft",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    orig_open = Path.open

    def _guard_sib_open(self, *args, **kwargs):
        if self.resolve() in {sib_secret.resolve(), sib_rec.resolve()}:
            raise AssertionError(f"must not open sibling file: {self}")
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _guard_sib_open)
    fig_errs = validate_figures_file(pa_figs, evidence_root=ws, strict=True)
    monkeypatch.undo()
    assert any("must belong to .research/projects/proj-a/" in e for e in fig_errs)

    # 3. Default advisory context_audit (strict=False) enforces project isolation on nested claims without opening sibling files.
    (pa / "project_manifest.yml").write_text(
        yaml.safe_dump(
            {
                "project_name": "Gate28",
                "research_area": "ML",
                "research_question": "RQ?",
                "current_stage": "experiments",
                "last_updated": "2026-11-29",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (pa / ".paper" / "claims.yml").write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Claim",
                        "evidence_type": "dataset_output",
                        "execution_status": "completed",
                        "evidence_artifacts": [".research/projects/proj-b/outputs/secret.csv"],
                        "artifact_digests": {".research/projects/proj-b/outputs/secret.csv": sib_sha},
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "open", _guard_sib_open)
    context_audit(SimpleNamespace(vault=str(ws), project_id="proj-a", strict=False), None)
    monkeypatch.undo()
    adv_out = capsys.readouterr().out
    assert "must belong to .research/projects/proj-a/" in adv_out

    # 4. Caller-supplied receipt_digests={} with run_receipts=None is not overwritten by live snapshot digests.
    top_ws = tmp_path / "gate28_top_dig"
    (top_ws / ".research").mkdir(parents=True)
    (top_ws / ".paper").mkdir(parents=True)
    (top_ws / "outputs").mkdir(parents=True)
    (top_ws / "data").mkdir(parents=True)
    (top_ws / "outputs" / "res.csv").write_text("x\n1\n", encoding="utf-8")
    (top_ws / "data" / "train.csv").write_text("a\n1\n", encoding="utf-8")
    (top_ws / ".research" / "design_brief.md").write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n**Sharpened RQ**: RQ?\n**Falsification condition**: Fail.\n\n"
        "## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nBase.\n",
        encoding="utf-8",
    )
    run_provenance.record_run_receipt(
        top_ws,
        run_id="R1",
        command_or_procedure="python run.py",
        archetype="empirical",
        inputs=[{"path": "data/train.csv", "split_role": "train"}],
        controls={"control_role": "primary", "outcome_polarity": "supporting"},
        outputs=[{"path": "outputs/res.csv", "metric_summary": "AUC=0.8"}],
    )
    r1_sha = hashlib.sha256((top_ws / ".research" / "runs" / "R1.json").read_bytes()).hexdigest()
    top_claims = top_ws / ".paper" / "claims.yml"
    top_claims.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Claim",
                        "evidence_type": "run_receipt",
                        "execution_status": "completed",
                        "scientific_outcome": "supporting",
                        "evidence_artifacts": [".research/runs/R1.json", "outputs/res.csv"],
                        "artifact_digests": {".research/runs/R1.json": r1_sha},
                        "run_ids": ["R1"],
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assert any(
        "digest unavailable" in err
        for err in validate_claims_file(
            top_claims,
            evidence_root=top_ws,
            strict=True,
            run_receipts=None,
            receipt_digests={},
        )
    )

    # 5. Relative dossier_gaps_path resolves/validates from CWD cleanly when intermediate subdir is linked.
    rel_ws = tmp_path / "gate28_rel_gap"
    res_d = rel_ws / ".research"
    sub_d = res_d / "linked_sub"
    sub_d.mkdir(parents=True)
    rel_gaps = sub_d / "topic_dossier.gaps.yml"
    rel_gaps.write_text("gaps:\n  - id: G1\n    statement: Gap\n", encoding="utf-8")
    b_rel = res_d / "design_brief.md"
    b_rel.write_text(
        "---\nstatus: draft\nsource: \"#G1\"\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n**Sharpened RQ**: Gap\n\n## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nBase.\n",
        encoding="utf-8",
    )
    orig_is_symlink = Path.is_symlink
    orig_read_text = Path.read_text

    def _rel_sub_symlink(self):
        if self.resolve() == sub_d.resolve():
            return True
        return orig_is_symlink(self)

    def _guard_rel_read(self, *args, **kwargs):
        if self.resolve() == rel_gaps.resolve():
            raise AssertionError("must not read relative dossier through linked intermediate dir")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.chdir(res_d)
    monkeypatch.setattr(Path, "is_symlink", _rel_sub_symlink)
    monkeypatch.setattr(Path, "read_text", _guard_rel_read)
    rel_info = check_design_brief_readiness(b_rel, dossier_gaps_path=Path("linked_sub/topic_dossier.gaps.yml"))
    monkeypatch.undo()
    assert any("escapes design brief directory" in w for w in rel_info["advisory_warnings"])

    # 6. dispose_candidate_paths refuses deletion when root walk error marker '.' is present in before_snapshot.
    root_err_ws = tmp_path / "gate28_root_unreadable"
    root_err_ws.mkdir()
    keep_file = root_err_ws / "preexisting.txt"
    keep_file.write_text("keep", encoding="utf-8")
    disp_root = run_provenance.dispose_candidate_paths(
        root_err_ws,
        paths=["preexisting.txt"],
        before_snapshot={".": "__unreadable__:PermissionError"},
    )
    assert keep_file.exists()
    assert disp_root["removed"] == []
    assert "preexisting.txt" in disp_root["skipped"]


def test_gate29_remediations(tmp_path: Path, monkeypatch, capsys) -> None:
    from research_hub import auto as auto_mod
    from research_hub import context_cli, paper_memory, summarize
    from research_hub.workflow_runtime import _nested_project_owned_paths

    # 1. Case-insensitive _infer_expected_pid / _infer_evidence_root / advisory project isolation
    case_ws = tmp_path / "gate29_case_ws"
    proj_a_paper = case_ws / ".Research" / "Projects" / "proj-a" / ".paper"
    proj_b_art = case_ws / ".Research" / "Projects" / "proj-b" / "outputs" / "sib.json"
    proj_a_paper.mkdir(parents=True)
    proj_b_art.parent.mkdir(parents=True)
    proj_b_art.write_text('{"x": 1}', encoding="utf-8")
    claims_a = proj_a_paper / "claims.yml"
    claims_a.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "statement": "Cross-project sibling read must fail.",
                        "type": "result",
                        "strength": "exploratory",
                        "evidence_artifacts": [".Research/Projects/proj-b/outputs/sib.json"],
                        "artifact_digests": {
                            ".Research/Projects/proj-b/outputs/sib.json": file_hash(proj_b_art),
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    assert paper_memory._infer_evidence_root(claims_a).resolve() == case_ws.resolve()
    assert paper_memory._infer_expected_pid(case_ws, claims_a) == "proj-a"
    adv_errors = validate_claims_file(claims_a, evidence_root=case_ws, strict=False, run_receipts=[])
    assert any("proj-a" in e and ".research/projects/proj-a/" in e for e in adv_errors)

    # 2. dispose_candidate_paths protects nested .git / __pycache__ omitted from snapshot
    disp_ws = tmp_path / "gate29_dispose_subtrees"
    nested_git_head = disp_ws / "subrepo" / ".git" / "HEAD"
    nested_pycache = disp_ws / "pkg" / "__pycache__" / "mod.cpython-314.pyc"
    new_tmp = disp_ws / "pkg" / "scratch.py"
    nested_git_head.parent.mkdir(parents=True)
    nested_pycache.parent.mkdir(parents=True)
    nested_git_head.write_text("ref: refs/heads/main\n", encoding="utf-8")
    nested_pycache.write_bytes(b"\x00\x01")
    snap = capture_tree_snapshot(disp_ws)
    assert not any(".git" in k or "__pycache__" in k for k in snap)
    new_tmp.write_text("x = 1\n", encoding="utf-8")
    disp_res = dispose_candidate_paths(
        disp_ws,
        paths=["subrepo/.git/HEAD", "pkg/__pycache__/mod.cpython-314.pyc", "pkg/scratch.py"],
        before_snapshot=snap,
    )
    assert nested_git_head.exists()
    assert nested_pycache.exists()
    assert not new_tmp.exists()
    assert disp_res["removed"] == ["pkg/scratch.py"]
    assert "subrepo/.git/HEAD" in disp_res["skipped"]
    assert "pkg/__pycache__/mod.cpython-314.pyc" in disp_res["skipped"]

    # 3. Missing workspace fails capture_tree_snapshot, verify_delegate_scope, and --write-snapshot
    missing_ws = tmp_path / "does_not_exist_ws"
    missing_snap = capture_tree_snapshot(missing_ws)
    assert missing_snap.get(".", "").startswith("__unreadable__:")
    missing_scope = verify_delegate_scope(missing_ws, allowed_paths=["src/"], before_snapshot={})
    assert missing_scope["ok"] is False
    assert missing_scope["inventory_error"] is not None
    snap_out = tmp_path / "missing_snap.json"
    rc_missing = context_cli.context_check_scope(
        SimpleNamespace(vault=str(missing_ws), write_snapshot=str(snap_out)),
        None,
    )
    capsys.readouterr()
    assert rc_missing == 1
    assert not snap_out.exists()

    # 4. Protected directories filtered case-insensitively during staging and scope checks
    stage_ws = tmp_path / "gate29_stage_case"
    (stage_ws / ".Research").mkdir(parents=True)
    (stage_ws / ".Research" / "top.txt").write_text("top-secret", encoding="utf-8")
    (stage_ws / "src" / ".Research").mkdir(parents=True)
    (stage_ws / "src" / ".Research" / "secret.txt").write_text("secret", encoding="utf-8")
    (stage_ws / "src" / "main.py").write_text("x = 1\n", encoding="utf-8")
    scratch_case = tmp_path / "gate29_scratch_case"
    stage_isolated_workspace(stage_ws, copy_paths=["src"], scratch_dir=scratch_case)
    assert (scratch_case / "src" / "main.py").is_file()
    assert not (scratch_case / "src" / ".Research").exists()
    with pytest.raises(ValueError, match="protected"):
        stage_isolated_workspace(stage_ws, copy_paths=[".Research/top.txt"], scratch_dir=tmp_path / "gate29_scratch2")
    mixed_scope = verify_delegate_scope(
        stage_ws,
        allowed_paths=[".Research/", "src/"],
        before_snapshot={},
        compile_python=False,
    )
    assert mixed_scope["ok"] is False
    assert any(".Research/" in p for p in mixed_scope["protected_violations"])

    # 5. _nested_project_owned_paths preserves leading dots in .results/data.csv
    dot_ws = tmp_path / "gate29_dotfile_owned"
    proj_dir = dot_ws / ".research" / "projects" / "proj-a"
    proj_dir.mkdir(parents=True)
    dot_res = dot_ws / ".results" / "data.csv"
    plain_res = dot_ws / "results" / "data.csv"
    dot_res.parent.mkdir(parents=True)
    plain_res.parent.mkdir(parents=True)
    dot_res.write_text("a\n1\n", encoding="utf-8")
    plain_res.write_text("b\n2\n", encoding="utf-8")
    (dot_ws / ".research" / "design_brief.md").write_text(
        "---\nstatus: locked\n---\n\n## 1. Research Question\n**Sharpened RQ**: Dotfile check\n"
        "**Falsification condition**: p < 0.05\n\n## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nOLS.\n",
        encoding="utf-8",
    )
    (proj_dir / "design_brief.md").write_text(
        (dot_ws / ".research" / "design_brief.md").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    record_run_receipt(
        dot_ws,
        project_id="proj-a",
        run_id="r-dot-1",
        command_or_procedure="python run.py",
        archetype="empirical",
        status="completed",
        outputs=[{"path": ".results/data.csv"}],
        controls={"control_role": "primary", "outcome_polarity": "supporting"},
    )
    owned = _nested_project_owned_paths(proj_dir, dot_ws.resolve())
    assert ".results/data.csv" in owned
    assert "results/data.csv" not in owned

    # 6. Auto summary (Layer 1 + Layer 2) and crystal steps enforce no_tools=True end-to-end
    captured_cmds: list[tuple[list[str], str]] = []

    def fake_subprocess_run(cmd, input=None, **_kwargs):
        cmd_list = [str(c) for c in cmd]
        if cmd_list[1:] == ["--help"]:
            return SimpleNamespace(
                returncode=0,
                stdout="--bare --strict-mcp-config --no-session-persistence --tools",
                stderr="",
            )
        prompt_text = str(input or "")
        captured_cmds.append((cmd_list, prompt_text))
        if "Output exactly four sections" in prompt_text:
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    "SUMMARY: The study links household water decisions to institutional trust.\n\n"
                    "KEY_FINDINGS:\n- Finding 1.\n\n"
                    "METHODOLOGY: Mixed-methods survey and interview study.\n\n"
                    "RELEVANCE: Supports the cluster with quantitative evidence."
                ),
                stderr="",
            )
        if '"crystals"' in prompt_text or "crystal" in prompt_text.lower():
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"generator": "test", "crystals": []}),
                stderr="",
            )
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"summaries": [{"paper_slug": "p1", "summary": "S1", "relevance": "R1"}]}),
            stderr="",
        )

    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}" if name == "claude" else None)
    monkeypatch.setattr("subprocess.run", fake_subprocess_run)

    hub_dir = tmp_path / "gate29_hub"
    raw_dir = hub_dir / "raw" / "topic-a"
    raw_dir.mkdir(parents=True)
    note_p = raw_dir / "p1.md"
    note_p.write_text(
        "---\ntitle: Test Paper\nyear: 2026\ntopic_cluster: topic-a\nsummarize_status: pending\n---\n\n"
        "# Test Paper\n\n"
        "## Summary\n\n> [!warning] Summary pending\n> Run `research-hub paper summarize --pending` to fill this\n> section from the abstract via paper-summarize.\n^summary\n\n"
        "## Abstract\n\n"
        "A sufficiently long abstract measuring out-of-sample generalization across controlled benchmarks with clear quantitative findings and ablation checks.\n\n"
        "## Key Findings\n\n> [!warning] Summary pending\n> Run `research-hub paper summarize --pending` to fill this\n> section from the abstract via paper-summarize.\n^findings\n\n"
        "## Methodology\n\n> [!warning] Summary pending\n> Run `research-hub paper summarize --pending` to fill this\n> section from the abstract via paper-summarize.\n^methodology\n\n"
        "## Relevance\n\n> [!warning] Summary pending\n> Run `research-hub paper summarize --pending` to fill this\n> section from the abstract via paper-summarize.\n^relevance\n",
        encoding="utf-8",
    )
    cfg = SimpleNamespace(raw=raw_dir.parent, hub=hub_dir / "hub", research_hub_dir=hub_dir)
    monkeypatch.setattr(summarize, "apply_summaries", lambda *a, **kw: summarize.SummaryApplyResult(cluster_slug="topic-a", applied=["p1"], errors=[]))
    rep = auto_mod.AutoReport(cluster_slug="topic-a", cluster_created=False)
    auto_mod._run_summary_step(cfg, "topic-a", None, rep, 0.0, False)
    assert len(captured_cmds) == 2
    for cmd_list, _pt in captured_cmds:
        assert "--bare" in cmd_list
        assert "--strict-mcp-config" in cmd_list
        assert "--no-session-persistence" in cmd_list
        assert "--tools" in cmd_list
    assert rep.steps and rep.steps[-1].ok is True

    monkeypatch.setattr("research_hub.crystal.emit_crystal_prompt", lambda *_a: "Generate crystals JSON for topic-a")
    monkeypatch.setattr("research_hub.crystal.apply_crystals", lambda *_a: {"applied": 0})
    auto_mod._run_crystal_step(cfg, "topic-a", None, rep, 0.0, False)
    assert len(captured_cmds) == 3
    assert "--bare" in captured_cmds[-1][0]
    assert "--strict-mcp-config" in captured_cmds[-1][0]
    assert "--no-session-persistence" in captured_cmds[-1][0]
    assert "--tools" in captured_cmds[-1][0]


def test_gate30_remediations(tmp_path: Path, monkeypatch, capsys) -> None:
    from research_hub import auto as auto_mod
    from research_hub import cluster_overview, context_cli, paper_memory, run_provenance
    from research_hub.workflow_runtime import _nested_project_owned_paths

    # 1. Exact-case project_id matching prevents case-folding across distinct dirs
    case_id_ws = tmp_path / "gate30_exact_pid"
    (case_id_ws / ".research" / "projects" / "PROJ-A" / "outputs").mkdir(parents=True)
    upper_sib = case_id_ws / ".research" / "projects" / "PROJ-A" / "outputs" / "sib.json"
    upper_sib.write_text('{"x": 1}', encoding="utf-8")
    _res, pid_errs = paper_memory._resolve_safe_file(
        root_resolved=case_id_ws.resolve(),
        rel_str=".research/projects/PROJ-A/outputs/sib.json",
        prefix="claim",
        expected_pid="proj-a",
        require_exists=False,
    )
    assert any("proj-a" in e for e in pid_errs)
    with pytest.raises(ValueError, match="proj-a"):
        run_provenance._validate_rel_member_path(
            ".research/projects/PROJ-A/outputs/sib.json",
            "outputs[0].path",
            case_id_ws.resolve(),
            project_id="proj-a",
        )

    # 2. dispose_candidate_paths checks linked raw project_root BEFORE resolve()
    linked_disp_ws = tmp_path / "gate30_linked_disp"
    linked_disp_ws.mkdir()
    victim = linked_disp_ws / "new_victim.txt"
    victim.write_text("keep", encoding="utf-8")
    orig_is_linked = run_provenance._is_linked_node
    monkeypatch.setattr(
        run_provenance,
        "_is_linked_node",
        lambda p: True if Path(p) == linked_disp_ws else orig_is_linked(p),
    )
    disp_linked = dispose_candidate_paths(
        linked_disp_ws,
        paths=["new_victim.txt"],
        before_snapshot={},
    )
    monkeypatch.undo()
    assert victim.exists()
    assert disp_linked["removed"] == []
    assert "new_victim.txt" in disp_linked["skipped"]

    # 3. context_check_scope --before-snapshot rejects linked --vault
    linked_scope_ws = tmp_path / "gate30_linked_scope"
    linked_scope_ws.mkdir()
    before_json = tmp_path / "before_empty.json"
    before_json.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        context_cli,
        "_is_linked_or_escaped",
        lambda raw, _base: True if Path(raw) == linked_scope_ws else False,
    )
    rc_linked = context_cli.context_check_scope(
        SimpleNamespace(vault=str(linked_scope_ws), before_snapshot=str(before_json), allowed=["src/"], protected=None, expected=[]),
        None,
    )
    monkeypatch.undo()
    scope_out = json.loads(capsys.readouterr().out)
    assert rc_linked == 1
    assert scope_out["ok"] is False

    # 4. capture_tree_snapshot detects Windows reparse-point directory junctions
    junc_ws = tmp_path / "gate30_junction"
    junc_dir = junc_ws / "src" / "linked_sub"
    junc_dir.mkdir(parents=True)
    (junc_dir / "hidden.py").write_text("x = 1\n", encoding="utf-8")
    orig_path_lstat = Path.lstat
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda self: (
            SimpleNamespace(st_mode=orig_path_lstat(self).st_mode, st_file_attributes=0x400)
            if Path(self) == junc_dir
            else orig_path_lstat(self)
        ),
    )
    junc_snap = capture_tree_snapshot(junc_ws)
    snap_junc_out = tmp_path / "junc_snap.json"
    rc_junc = context_cli.context_check_scope(
        SimpleNamespace(vault=str(junc_ws), write_snapshot=str(snap_junc_out)),
        None,
    )
    monkeypatch.undo()
    capsys.readouterr()
    assert any(k == "src/linked_sub" and v.startswith(("__symlink__:", "__symlink_error__:")) for k, v in junc_snap.items())
    assert rc_junc == 1
    assert not snap_junc_out.exists()

    # 5. verify_delegate_scope catches nested protected src/.Research/ even with src/ allowed and no top-level .Research/
    nested_prot_ws = tmp_path / "gate30_nested_prot"
    (nested_prot_ws / "src" / ".Research").mkdir(parents=True)
    (nested_prot_ws / "src" / ".Research" / "secret.txt").write_text("secret", encoding="utf-8")
    nested_prot_report = verify_delegate_scope(
        nested_prot_ws,
        allowed_paths=["src/"],
        before_snapshot={},
        compile_python=False,
    )
    assert nested_prot_report["ok"] is False
    assert "src/.Research/secret.txt" in nested_prot_report["protected_violations"]

    # 6. Replaced shared output invalidates nested-project write-stage grounding
    sha_ws = tmp_path / "gate30_shared_replaced"
    proj_s = sha_ws / ".research" / "projects" / "proj-a"
    proj_s.mkdir(parents=True)
    shared_out = sha_ws / "outputs" / "shared.csv"
    shared_out.parent.mkdir(parents=True)
    shared_out.write_text("v1\n1\n", encoding="utf-8")
    brief_text = (
        "---\nstatus: locked\n---\n\n## 1. Research Question\n**Sharpened RQ**: Shared output check\n"
        "**Falsification condition**: p < 0.05\n\n## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nOLS.\n"
    )
    (sha_ws / ".research" / "design_brief.md").write_text(brief_text, encoding="utf-8")
    (proj_s / "design_brief.md").write_text(brief_text, encoding="utf-8")
    record_run_receipt(
        sha_ws,
        project_id="proj-a",
        run_id="r-shared-1",
        command_or_procedure="python run.py",
        archetype="empirical",
        status="completed",
        outputs=[{"path": "outputs/shared.csv"}],
        controls={"control_role": "primary", "outcome_polarity": "supporting"},
    )
    assert "outputs/shared.csv" in _nested_project_owned_paths(proj_s, sha_ws.resolve())
    shared_out.write_text("tampered_by_other_run\n999\n", encoding="utf-8")
    assert "outputs/shared.csv" not in _nested_project_owned_paths(proj_s, sha_ws.resolve())

    # 7. _run_cluster_overview_step enforces no_tools=True end-to-end
    ov_cmds: list[list[str]] = []

    def fake_ov_run(cmd, **_kwargs):
        cmd_list = [str(c) for c in cmd]
        if cmd_list[1:] == ["--help"]:
            return SimpleNamespace(
                returncode=0,
                stdout="--bare --strict-mcp-config --no-session-persistence --tools",
                stderr="",
            )
        ov_cmds.append(cmd_list)
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "tldr": "Overview TLDR.",
                    "core_question": "What drives generalization?",
                    "scope_covers": ["Benchmarks"],
                    "scope_excludes": ["Unrelated"],
                    "themes": [{"name": "T1", "summary": "Theme 1 summary."}],
                }
            ),
            stderr="",
        )

    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}" if name == "claude" else None)
    monkeypatch.setattr("subprocess.run", fake_ov_run)
    ov_hub = tmp_path / "gate30_ov_hub"
    ov_cfg = SimpleNamespace(raw=ov_hub / "raw", hub=ov_hub / "hub", research_hub_dir=ov_hub)
    monkeypatch.setattr(cluster_overview, "build_overview_prompt", lambda *_a: "Overview prompt")
    monkeypatch.setattr(cluster_overview, "apply_overview", lambda *_a, **_kw: SimpleNamespace(written=True, skipped=False, ok=True, error=""))
    ov_rep = auto_mod.AutoReport(cluster_slug="topic-a", cluster_created=False)
    auto_mod._run_cluster_overview_step(ov_cfg, "topic-a", None, ov_rep, 0.0, False)
    assert len(ov_cmds) == 1
    assert "--bare" in ov_cmds[0]
    assert "--strict-mcp-config" in ov_cmds[0]
    assert "--no-session-persistence" in ov_cmds[0]
    assert "--tools" in ov_cmds[0]
    assert ov_rep.steps and ov_rep.steps[-1].ok is True

    monkeypatch.undo()
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/gemini" if name == "gemini" else None)
    assert llm_cli.detect_llm_cli(no_tools=True) is None
    rh_dry = tmp_path / "gate30_dry_hub"
    rh_dry.mkdir()
    monkeypatch.setattr(
        auto_mod,
        "get_config",
        lambda: SimpleNamespace(
            root=tmp_path,
            raw=rh_dry / "raw",
            hub=rh_dry / "hub",
            research_hub_dir=rh_dry,
            clusters_file=rh_dry / "clusters.yml",
            llm_cli_adapters={},
        ),
    )
    capsys.readouterr()
    auto_mod.auto_pipeline("dry topic", dry_run=True, do_fit_check=True, print_progress=True)
    dry_out = capsys.readouterr().out
    assert "[fit-check] LLM CLI: none" in dry_out
    assert "gemini" not in dry_out.lower()


def test_gate31_remediations(tmp_path: Path, monkeypatch) -> None:
    from research_hub import run_provenance
    from research_hub.workflow_runtime import _nested_project_owned_paths, _strict_project_member

    # 1. _strict_project_member rejects case-folded sibling PROJ-A on Windows
    strict_ws = tmp_path / "gate31_strict_ws"
    proj_a = strict_ws / ".research" / "projects" / "proj-a"
    proj_upper = strict_ws / ".research" / "projects" / "PROJ-A"
    (proj_a / ".paper").mkdir(parents=True)
    proj_upper.mkdir(parents=True, exist_ok=True)
    sib_file = proj_upper / "sib.csv"
    sib_file.write_text("x\n1\n", encoding="utf-8")
    assert not _strict_project_member(
        sib_file.resolve(),
        proj_a.resolve(),
        strict_ws.resolve(),
        Path(".research/projects/PROJ-A/sib.csv"),
    )

    # 2. dispose_candidate_paths checks linked ancestors BEFORE resolve()
    anc_parent = tmp_path / "gate31_anc_parent"
    anc_ws = anc_parent / "ws"
    anc_ws.mkdir(parents=True)
    victim = anc_ws / "new_file.txt"
    victim.write_text("keep", encoding="utf-8")
    orig_linked = run_provenance._is_linked_node
    monkeypatch.setattr(
        run_provenance,
        "_is_linked_node",
        lambda p: True if Path(p) == anc_parent else orig_linked(p),
    )
    anc_res = dispose_candidate_paths(anc_ws, paths=["new_file.txt"], before_snapshot={})
    monkeypatch.undo()
    assert victim.exists()
    assert anc_res["removed"] == []

    # 3. stage_isolated_workspace checks scratch_dir BEFORE resolve()
    stg_ws = tmp_path / "gate31_stg_ws"
    (stg_ws / "src").mkdir(parents=True)
    (stg_ws / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    linked_scratch = tmp_path / "gate31_linked_scratch"
    linked_scratch.mkdir()
    monkeypatch.setattr(
        run_provenance,
        "_is_linked_node",
        lambda p: True if Path(p) == linked_scratch else orig_linked(p),
    )
    with pytest.raises(ValueError, match="symlink or junction"):
        stage_isolated_workspace(stg_ws, copy_paths=["src/a.py"], scratch_dir=linked_scratch)
    monkeypatch.undo()
    assert not (linked_scratch / "src").exists()

    # 4 & 5. Git scope mode: catches ignored protected dirs (src/.Research/) & lexical changed links
    git_ws = tmp_path / "gate31_git_ws"
    (git_ws / "src").mkdir(parents=True)
    (git_ws / ".gitignore").write_text(".Research/\n", encoding="utf-8")
    (git_ws / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", str(git_ws)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(git_ws), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(git_ws), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(git_ws), "add", "."], check=True)
    subprocess.run(["git", "-C", str(git_ws), "commit", "-m", "init"], check=True, capture_output=True)

    (git_ws / "src" / ".Research").mkdir(parents=True)
    (git_ws / "src" / ".Research" / "secret.txt").write_text("secret", encoding="utf-8")
    ignored_prot_report = verify_delegate_scope(git_ws, allowed_paths=["src/"], compile_python=False)
    assert ignored_prot_report["ok"] is False
    assert any(".Research" in p for p in ignored_prot_report["protected_violations"])

    # Mock a changed symlink reported by git status pointing out of scope -> lexical path checked
    orig_run = subprocess.run

    def fake_git_run(cmd, *args, **kwargs):
        cmd_s = [str(c) for c in cmd]
        if cmd_s[:3] == ["git", "-C", str(git_ws.resolve())] and "rev-parse" in cmd_s:
            return SimpleNamespace(returncode=0, stdout=str(git_ws.resolve()) + "\n", stderr=b"")
        if cmd_s[:3] == ["git", "-C", str(git_ws.resolve())] and "status" in cmd_s:
            return SimpleNamespace(returncode=0, stdout=b"?? out_link\x00", stderr=b"")
        return orig_run(cmd, *args, **kwargs)

    (git_ws / "out_link").write_text("link", encoding="utf-8")
    monkeypatch.setattr("subprocess.run", fake_git_run)
    monkeypatch.setattr(
        run_provenance,
        "_is_linked_node",
        lambda p: True if Path(p) == (git_ws.resolve() / "out_link") else orig_linked(p),
    )
    link_report = verify_delegate_scope(git_ws, allowed_paths=["src/"], compile_python=False)
    monkeypatch.undo()
    assert link_report["ok"] is False
    assert link_report["inventory_error"] is not None

    # 6. Tampered receipt input invalidates shared-output ownership in _nested_project_owned_paths
    tamper_ws = tmp_path / "gate31_tamper_in"
    proj_t = tamper_ws / ".research" / "projects" / "proj-a"
    proj_t.mkdir(parents=True)
    (tamper_ws / "data").mkdir()
    (tamper_ws / "outputs").mkdir()
    in_csv = tamper_ws / "data" / "in.csv"
    out_csv = tamper_ws / "outputs" / "out.csv"
    in_csv.write_text("x\n1\n", encoding="utf-8")
    out_csv.write_text("y\n2\n", encoding="utf-8")
    b_txt = (
        "---\nstatus: locked\n---\n\n## 1. Research Question\n**Sharpened RQ**: RQ\n"
        "**Falsification condition**: p < 0.05\n\n## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nOLS.\n"
    )
    (tamper_ws / ".research" / "design_brief.md").write_text(b_txt, encoding="utf-8")
    (proj_t / "design_brief.md").write_text(b_txt, encoding="utf-8")
    record_run_receipt(
        tamper_ws,
        project_id="proj-a",
        run_id="r-in-tamper",
        command_or_procedure="python run.py",
        archetype="empirical",
        status="completed",
        inputs=[{"path": "data/in.csv"}],
        outputs=[{"path": "outputs/out.csv"}],
        controls={"control_role": "primary", "outcome_polarity": "supporting"},
    )
    assert "outputs/out.csv" in _nested_project_owned_paths(proj_t, tamper_ws.resolve())
    in_csv.write_text("x\n999\n", encoding="utf-8")
    assert "outputs/out.csv" not in _nested_project_owned_paths(proj_t, tamper_ws.resolve())

    # 7. detect_llm_cli(no_tools=True) skips incompatible claude binary and falls back to compatible codex
    bad_claude = tmp_path / "claude"
    good_codex = tmp_path / "codex"
    bad_claude.write_text("old", encoding="utf-8")
    good_codex.write_text("ok", encoding="utf-8")
    monkeypatch.setattr(
        "shutil.which",
        lambda name: str(bad_claude) if name == "claude" else (str(good_codex) if name == "codex" else None),
    )

    def fake_probe_run(cmd, **_kw):
        cmd_s = [str(c) for c in cmd]
        if cmd_s[0] == str(bad_claude):
            return SimpleNamespace(returncode=0, stdout="--print only (no bare/tools)", stderr="")
        if cmd_s[0] == str(good_codex) and cmd_s[1:3] == ["exec", "--help"]:
            return SimpleNamespace(returncode=0, stdout="--ignore-user-config --strict-config --sandbox --ephemeral", stderr="")
        if cmd_s[0] == str(good_codex) and cmd_s[1:3] == ["features", "list"]:
            feats = "\n".join(f"{feat} disabled" for feat in llm_cli._CODEX_DISABLED_FEATURES)
            return SimpleNamespace(returncode=0, stdout=feats, stderr="")
        raise AssertionError(f"Unexpected probe command: {cmd_s}")

    monkeypatch.setattr("subprocess.run", fake_probe_run)
    assert llm_cli.detect_llm_cli(no_tools=True) == "codex"


def test_gate32_remediations(tmp_path: Path, monkeypatch) -> None:
    from research_hub import run_provenance
    from research_hub.workflow_runtime import _nested_project_owned_paths

    # 1. validate_state_document brief branch uses _strict_project_member (rejects PROJ-A sibling brief)
    b_ws = tmp_path / "gate32_brief_case"
    proj_a = b_ws / ".research" / "projects" / "proj-a"
    proj_upper = b_ws / ".research" / "projects" / "PROJ-A"
    proj_a.mkdir(parents=True)
    proj_upper.mkdir(parents=True, exist_ok=True)
    ready_brief = (
        "---\nstatus: locked\n---\n\n## 1. Research Question\n**Sharpened RQ**: Test\n"
        "**Falsification condition**: p < 0.05\n\n## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nOLS.\n"
    )
    (proj_upper / "design_brief.md").write_text(ready_brief, encoding="utf-8")
    (proj_a / "design_brief.md").write_text("---\nstatus: draft\nplaceholder_segments: ['todo']\n---\n", encoding="utf-8")
    state_a = proj_a / "workflow_state.yml"
    initialize_workflow(b_ws, state_path=state_a)
    doc_a = load_state(state_a)
    doc_a["current_stage"] = "execute"
    doc_a["artifacts"] = [
        {
            "path": ".research/projects/PROJ-A/design_brief.md",
            "stage": "design",
            "sha256": hashlib.sha256(ready_brief.encode("utf-8")).hexdigest(),
            "created_at": "2026-11-29T00:00:00Z",
        }
    ]
    b_findings = validate_state_document(doc_a, state_path=state_a)
    b_msgs = [f["message"] for f in b_findings]
    assert any("canonical design_brief.md" in m for m in b_msgs)
    assert any("not ready for downstream execution" in m for m in b_msgs)

    # 2. _has_any_linked_ancestor catches symlink/../target BEFORE abspath collapses '..'
    sym_ws_base = tmp_path / "gate32_dotdot_anc"
    sym_node = sym_ws_base / "sym_link"
    target_dir = sym_ws_base / "real_target"
    sym_node.mkdir(parents=True)
    target_dir.mkdir(parents=True)
    orig_linked = run_provenance._is_linked_node
    monkeypatch.setattr(
        run_provenance,
        "_is_linked_node",
        lambda p: True if Path(p) == sym_node else orig_linked(p),
    )
    assert run_provenance._has_any_linked_ancestor(sym_node / ".." / "real_target") is True
    monkeypatch.undo()

    # 3. stage_isolated_workspace catches Windows junctions inside selected inputs via _is_linked_node
    j_ws = tmp_path / "gate32_stg_junc"
    j_src = j_ws / "src"
    j_sub = j_src / "junc_sub"
    j_sub.mkdir(parents=True)
    (j_sub / "x.txt").write_text("hidden", encoding="utf-8")
    monkeypatch.setattr(
        run_provenance,
        "_is_linked_node",
        lambda p: True if Path(p) == j_sub else orig_linked(p),
    )
    with pytest.raises(ValueError, match="junction"):
        stage_isolated_workspace(j_ws, copy_paths=["src"], scratch_dir=tmp_path / "gate32_scratch_j")
    monkeypatch.undo()

    # 4. verify_delegate_scope skips py_compile when inventory_error is present
    inv_ws = tmp_path / "gate32_no_compile_on_err"
    (inv_ws / "src").mkdir(parents=True)
    bad_py = inv_ws / "src" / "linked_mod.py"
    bad_py.write_text("x = 1\n", encoding="utf-8")
    compiled_called: list[str] = []
    monkeypatch.setattr("py_compile.compile", lambda path, **_kw: compiled_called.append(str(path)))
    monkeypatch.setattr(
        run_provenance,
        "_is_linked_node",
        lambda p: True if Path(p) == bad_py else orig_linked(p),
    )
    err_scope = verify_delegate_scope(inv_ws, allowed_paths=["src/"], before_snapshot={}, compile_python=True)
    monkeypatch.undo()
    assert err_scope["ok"] is False
    assert err_scope["inventory_error"] is not None
    assert compiled_called == []

    # 5. Ignored parent dir containing nested .git triggers protected_violations in Git mode
    ig_git_ws = tmp_path / "gate32_ignored_nested_git"
    (ig_git_ws / "src").mkdir(parents=True)
    (ig_git_ws / ".gitignore").write_text("nested_ignored/\n", encoding="utf-8")
    (ig_git_ws / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", str(ig_git_ws)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(ig_git_ws), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(ig_git_ws), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(ig_git_ws), "add", "."], check=True)
    subprocess.run(["git", "-C", str(ig_git_ws), "commit", "-m", "init"], check=True, capture_output=True)
    (ig_git_ws / "nested_ignored" / ".git").mkdir(parents=True)
    (ig_git_ws / "nested_ignored" / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    ig_report = verify_delegate_scope(ig_git_ws, allowed_paths=["src/"], compile_python=False)
    assert ig_report["ok"] is False
    assert any(p.endswith(".git") for p in ig_report["protected_violations"])

    # 6. Confirmatory receipt with altered/mismatched brief_sha256 cannot establish shared-output ownership
    conf_ws = tmp_path / "gate32_brief_sha_own"
    proj_c = conf_ws / ".research" / "projects" / "proj-a"
    proj_c.mkdir(parents=True)
    (conf_ws / "data").mkdir()
    (conf_ws / "outputs").mkdir()
    in_c = conf_ws / "data" / "in.csv"
    in_c.write_text("x\n1\n", encoding="utf-8")
    shared_out = conf_ws / "outputs" / "res.csv"
    shared_out.write_text("y\n1\n", encoding="utf-8")
    conf_brief = (
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Research Question\n**Sharpened RQ**: RQ\n"
        "**Falsification condition**: p < 0.05\n\n## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nOLS.\n"
    )
    (conf_ws / ".research" / "design_brief.md").write_text(conf_brief, encoding="utf-8")
    (proj_c / "design_brief.md").write_text(conf_brief, encoding="utf-8")
    record_run_receipt(
        conf_ws,
        project_id="proj-a",
        run_id="r-conf-1",
        command_or_procedure="python run.py",
        archetype="empirical",
        classification="confirmatory",
        primary_endpoint="y",
        status="completed",
        inputs=[{"path": "data/in.csv"}],
        outputs=[{"path": "outputs/res.csv"}],
        controls={"control_role": "primary", "outcome_polarity": "supporting"},
    )
    assert "outputs/res.csv" in _nested_project_owned_paths(proj_c, conf_ws.resolve())
    rec_path = proj_c / "runs" / "r-conf-1.json"
    rec_data = json.loads(rec_path.read_text(encoding="utf-8"))
    rec_data["design_revision"]["brief_sha256"] = "0" * 64
    rec_path.write_text(json.dumps(rec_data, indent=2), encoding="utf-8")
    assert "outputs/res.csv" not in _nested_project_owned_paths(proj_c, conf_ws.resolve())

    # 7. Vanished executable between shutil.which and probe is skipped to compatible fallback
    ghost_claude = tmp_path / "ghost_claude"
    good_codex = tmp_path / "good_codex"
    good_codex.write_text("ok", encoding="utf-8")
    monkeypatch.setattr(
        "shutil.which",
        lambda name: str(ghost_claude) if name == "claude" else (str(good_codex) if name == "codex" else None),
    )

    def fake_vanished_run(cmd, **_kw):
        cmd_s = [str(c) for c in cmd]
        if cmd_s[0] == str(ghost_claude):
            raise FileNotFoundError("vanished binary")
        if cmd_s[0] == str(good_codex) and cmd_s[1:3] == ["exec", "--help"]:
            return SimpleNamespace(returncode=0, stdout="--ignore-user-config --strict-config --sandbox --ephemeral", stderr="")
        if cmd_s[0] == str(good_codex) and cmd_s[1:3] == ["features", "list"]:
            feats = "\n".join(f"{feat} disabled" for feat in llm_cli._CODEX_DISABLED_FEATURES)
            return SimpleNamespace(returncode=0, stdout=feats, stderr="")
        raise AssertionError(f"Unexpected probe cmd: {cmd_s}")

    monkeypatch.setattr("subprocess.run", fake_vanished_run)
    assert llm_cli.detect_llm_cli(no_tools=True) == "codex"


def test_gate33_remediations(tmp_path: Path, monkeypatch) -> None:
    from research_hub import paper_memory, run_provenance, workflow_runtime
    from research_hub.workflow_runtime import _nested_project_owned_paths

    # 1. _state_path_is_linked catches linked component followed by '..'
    wf_ws = tmp_path / "gate33_wf_dotdot"
    sym_dir = wf_ws / ".research" / "sym_proj"
    real_proj = wf_ws / ".research" / "projects" / "proj-a"
    sym_dir.mkdir(parents=True)
    real_proj.mkdir(parents=True)
    orig_wf_linked = workflow_runtime._is_linked_path
    monkeypatch.setattr(
        workflow_runtime,
        "_is_linked_path",
        lambda p: True if Path(p) == sym_dir else orig_wf_linked(p),
    )
    assert workflow_runtime._state_path_is_linked(sym_dir / ".." / "projects" / "proj-a" / "workflow_state.yml") is True
    monkeypatch.undo()

    # 2 & 3. dispose_candidate_paths, stage_isolated_workspace, and --expected reject 'sym/../file'
    raw_ws = tmp_path / "gate33_raw_dotdot"
    (raw_ws / "sym_link").mkdir(parents=True)
    (raw_ws / "src").mkdir(parents=True)
    victim = raw_ws / "src" / "new.py"
    victim.write_text("x = 1\n", encoding="utf-8")
    orig_rp_linked = run_provenance._is_linked_node
    monkeypatch.setattr(
        run_provenance,
        "_is_linked_node",
        lambda p: True if Path(p) == (raw_ws / "sym_link") else orig_rp_linked(p),
    )
    disp_dd = dispose_candidate_paths(raw_ws, paths=["sym_link/../src/new.py"], before_snapshot={})
    assert victim.exists()
    assert "src/new.py" in disp_dd["skipped"]
    with pytest.raises(ValueError, match="junction"):
        stage_isolated_workspace(raw_ws, copy_paths=["sym_link/../src/new.py"], scratch_dir=tmp_path / "g33_scr")
    exp_dd_report = verify_delegate_scope(
        raw_ws,
        allowed_paths=["src/"],
        expected_files=["sym_link/../src/new.py"],
        before_snapshot={"src/new.py": _sha256_text("x = 1\n")},
        compile_python=True,
    )
    monkeypatch.undo()
    assert exp_dd_report["ok"] is False
    assert exp_dd_report["inventory_error"] is not None

    # 4. Linked __pycache__ detected in snapshot capture and refused cleanly during py_compile
    cache_ws = tmp_path / "gate33_pycache_link"
    (cache_ws / "src" / "__pycache__").mkdir(parents=True)
    good_py = cache_ws / "src" / "ok.py"
    good_py.write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(
        run_provenance,
        "_is_linked_node",
        lambda p: True if Path(p) == (cache_ws.resolve() / "src" / "__pycache__") else orig_rp_linked(p),
    )
    c_snap = capture_tree_snapshot(cache_ws)
    assert any(k == "src/__pycache__" and v.startswith(("__symlink__:", "__symlink_error__:")) for k, v in c_snap.items())
    compiled_cache_paths: list[str] = []
    monkeypatch.setattr("py_compile.compile", lambda path, **_kw: compiled_cache_paths.append(str(path)))
    c_scope = verify_delegate_scope(
        cache_ws,
        allowed_paths=["src/"],
        expected_files=["src/ok.py"],
        before_snapshot={},
        compile_python=True,
    )
    monkeypatch.undo()
    assert c_scope["ok"] is False
    assert compiled_cache_paths == []

    # 5. Ignored directory walk failure sets inventory_error
    ign_err_ws = tmp_path / "gate33_ign_walk_err"
    (ign_err_ws / "src").mkdir(parents=True)
    (ign_err_ws / ".gitignore").write_text("ignored_sub/\n", encoding="utf-8")
    (ign_err_ws / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", str(ign_err_ws)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(ign_err_ws), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(ign_err_ws), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(ign_err_ws), "add", "."], check=True)
    subprocess.run(["git", "-C", str(ign_err_ws), "commit", "-m", "init"], check=True, capture_output=True)
    (ign_err_ws / "ignored_sub").mkdir()
    orig_walk = run_provenance.os.walk

    def fake_walk(top, *args, onerror=None, **kwargs):
        if Path(top) == (ign_err_ws.resolve() / "ignored_sub"):
            if onerror is not None:
                onerror(PermissionError(13, "denied", str(top)))
            return iter(())
        return orig_walk(top, *args, onerror=onerror, **kwargs)

    monkeypatch.setattr(run_provenance.os, "walk", fake_walk)
    ign_walk_rep = verify_delegate_scope(ign_err_ws, allowed_paths=["src/"], compile_python=False)
    monkeypatch.undo()
    assert ign_walk_rep["ok"] is False
    assert ign_walk_rep["inventory_error"] is not None

    # 6. Exploratory receipt with missing/null brief_sha256 alongside brief_path loses shared ownership
    exp_ws = tmp_path / "gate33_exp_brief_sha"
    proj_e = exp_ws / ".research" / "projects" / "proj-a"
    proj_e.mkdir(parents=True)
    (exp_ws / "outputs").mkdir()
    shared_e = exp_ws / "outputs" / "exp.csv"
    shared_e.write_text("x\n1\n", encoding="utf-8")
    exp_brief = (
        "---\nstatus: draft\n---\n\n## 1. Research Question\n**Sharpened RQ**: Explore\n\n"
        "## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nBase.\n"
    )
    (exp_ws / ".research" / "design_brief.md").write_text(exp_brief, encoding="utf-8")
    (proj_e / "design_brief.md").write_text(exp_brief, encoding="utf-8")
    record_run_receipt(
        exp_ws,
        project_id="proj-a",
        run_id="r-exp-1",
        command_or_procedure="python run.py",
        archetype="empirical",
        classification="exploratory",
        status="completed",
        outputs=[{"path": "outputs/exp.csv"}],
        controls={"control_role": "primary", "outcome_polarity": "supporting"},
    )
    assert "outputs/exp.csv" in _nested_project_owned_paths(proj_e, exp_ws.resolve())
    exp_rec_file = proj_e / "runs" / "r-exp-1.json"
    exp_rec = json.loads(exp_rec_file.read_text(encoding="utf-8"))
    exp_rec["design_revision"]["brief_sha256"] = None
    exp_rec_file.write_text(json.dumps(exp_rec, indent=2), encoding="utf-8")
    assert "outputs/exp.csv" not in _nested_project_owned_paths(proj_e, exp_ws.resolve())

    # 7. Exact-case _is_exact_canonical_run_receipt rejects PROJ-A receipt path even on Windows
    pm_ws = tmp_path / "gate33_pm_exact"
    runs_a = pm_ws / ".research" / "projects" / "proj-a" / "runs"
    runs_a.mkdir(parents=True)
    r_file = runs_a / "R1.json"
    r_file.write_text("{}", encoding="utf-8")
    assert paper_memory._is_exact_canonical_run_receipt(
        pm_ws.resolve(), runs_a.resolve(), r_file.resolve(), ".research/projects/PROJ-A/runs/R1.json", "proj-a"
    ) is False
    assert paper_memory._is_exact_canonical_run_receipt(
        pm_ws.resolve(), runs_a.resolve(), r_file.resolve(), ".research/projects/proj-a/runs/R1.json", "proj-a"
    ) is True

    # 8. Clean Git checkout with ignored cache sets git_dirty=False (not True)
    clean_ws = tmp_path / "gate33_clean_git_ignored"
    (clean_ws / ".research").mkdir(parents=True)
    (clean_ws / "outputs").mkdir()
    (clean_ws / ".gitignore").write_text("__pycache__/\noutputs/*.tmp\n", encoding="utf-8")
    (clean_ws / ".research" / "design_brief.md").write_text(exp_brief, encoding="utf-8")
    out_clean = clean_ws / "outputs" / "metric.json"
    out_clean.write_text('{"ok": true}\n', encoding="utf-8")
    subprocess.run(["git", "init", str(clean_ws)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(clean_ws), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(clean_ws), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(clean_ws), "add", "."], check=True)
    subprocess.run(["git", "-C", str(clean_ws), "commit", "-m", "init"], check=True, capture_output=True)
    (clean_ws / "outputs" / "scratch.tmp").write_text("ignored cache", encoding="utf-8")
    clean_rec = record_run_receipt(
        clean_ws,
        run_id="r-clean-1",
        command_or_procedure="python run.py",
        archetype="empirical",
        status="completed",
        outputs=[{"path": "outputs/metric.json"}],
        controls={"control_role": "primary", "outcome_polarity": "supporting"},
    )
    assert clean_rec["receipt"]["execution"]["git_dirty"] is False


def test_gate34_remediations(tmp_path: Path, monkeypatch) -> None:
    from research_hub import run_provenance, workflow_runtime
    from research_hub.workflow_runtime import _nested_project_owned_paths

    # 1. initialize_workflow rejects linked intermediate ancestor of project_root when state_path is omitted
    linked_parent = tmp_path / "gate34_linked_parent"
    sub_ws = linked_parent / "ws"
    sub_ws.mkdir(parents=True)
    orig_wf_linked = workflow_runtime._is_linked_path
    monkeypatch.setattr(
        workflow_runtime,
        "_is_linked_path",
        lambda p: True if Path(p) == linked_parent else orig_wf_linked(p),
    )
    with pytest.raises(WorkflowContractError, match="symlink or escape"):
        initialize_workflow(sub_ws)
    monkeypatch.undo()
    assert not (sub_ws / ".research" / "workflow_state.yml").exists()

    # 2. record_run_receipt rejects 'sym/../data/in.csv' BEFORE normalizing '..'
    rp_ws = tmp_path / "gate34_rec_dotdot"
    (rp_ws / ".research").mkdir(parents=True)
    (rp_ws / "sym_dir").mkdir()
    (rp_ws / "data").mkdir()
    (rp_ws / "data" / "in.csv").write_text("x\n1\n", encoding="utf-8")
    (rp_ws / ".research" / "design_brief.md").write_text(
        "---\nstatus: draft\n---\n\n## 1. Research Question\n**Sharpened RQ**: RQ\n\n"
        "## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nOLS.\n",
        encoding="utf-8",
    )
    orig_rp_linked = run_provenance._is_linked_node
    monkeypatch.setattr(
        run_provenance,
        "_is_linked_node",
        lambda p: True if Path(p) == (rp_ws.resolve() / "sym_dir") else orig_rp_linked(p),
    )
    with pytest.raises(ValueError, match="symlink or junction"):
        record_run_receipt(
            rp_ws,
            run_id="r-dd-1",
            command_or_procedure="python run.py",
            archetype="empirical",
            inputs=[{"path": "sym_dir/../data/in.csv"}],
            controls={"control_role": "primary", "outcome_polarity": "supporting"},
        )
    monkeypatch.undo()

    # 3. validate_state_document rejects evidence_packet_refs outside RESEARCH_HUB_WORKFLOW_ROOT before reading JSON
    wf_root = tmp_path / "gate34_wf_outer"
    narrow_root = wf_root / "allowed_proj"
    outer_pkt = wf_root / "other_dir" / "outside_pkt.json"
    narrow_root.mkdir(parents=True)
    outer_pkt.parent.mkdir(parents=True)
    (wf_root / ".research").mkdir(parents=True)
    (wf_root / ".research" / "design_brief.md").write_text(
        "---\nstatus: draft\n---\n\n## 1. Research Question\n**Sharpened RQ**: RQ\n\n"
        "## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nOLS.\n",
        encoding="utf-8",
    )
    outer_pkt.write_text('{"should_never_be_read": true}', encoding="utf-8")
    state_sub = wf_root / ".research" / "workflow_state.yml"
    initialize_workflow(wf_root, state_path=state_sub)
    doc_sub = load_state(state_sub)
    doc_sub["current_stage"] = "execute"
    doc_sub["evidence_packet_refs"] = ["other_dir/outside_pkt.json"]
    doc_sub["artifacts"] = [
        {
            "path": ".research/design_brief.md",
            "stage": "design",
            "sha256": hashlib.sha256((wf_root / ".research" / "design_brief.md").read_bytes()).hexdigest(),
            "created_at": "2026-11-29T00:00:00Z",
        }
    ]
    monkeypatch.setenv("RESEARCH_HUB_WORKFLOW_ROOT", str(narrow_root))
    orig_read_text = Path.read_text
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda self, *a, **kw: (_ for _ in ()).throw(AssertionError("must not read outside packet"))
        if Path(self).resolve() == outer_pkt.resolve()
        else orig_read_text(self, *a, **kw),
    )
    wf_findings = validate_state_document(doc_sub, state_path=state_sub)
    monkeypatch.undo()
    assert any("escapes workflow root" in f["message"] or "must stay inside workflow root" in f["message"] for f in wf_findings)

    # 4. Unreadable canonical design_brief.md fails closed in _nested_project_owned_paths
    unr_ws = tmp_path / "gate34_unreadable_brief"
    proj_u = unr_ws / ".research" / "projects" / "proj-a"
    proj_u.mkdir(parents=True)
    (unr_ws / "outputs").mkdir()
    out_u = unr_ws / "outputs" / "u.csv"
    out_u.write_text("x\n1\n", encoding="utf-8")
    (unr_ws / ".research" / "design_brief.md").write_text(
        "---\nstatus: draft\n---\n\n## 1. Research Question\n**Sharpened RQ**: U\n\n"
        "## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nOLS.\n",
        encoding="utf-8",
    )
    (proj_u / "design_brief.md").write_text((unr_ws / ".research" / "design_brief.md").read_text(encoding="utf-8"), encoding="utf-8")
    record_run_receipt(
        unr_ws,
        project_id="proj-a",
        run_id="r-unr-1",
        command_or_procedure="python run.py",
        archetype="empirical",
        classification="exploratory",
        status="completed",
        outputs=[{"path": "outputs/u.csv"}],
        controls={"control_role": "primary", "outcome_polarity": "supporting"},
    )
    rec_u_path = proj_u / "runs" / "r-unr-1.json"
    rec_u = json.loads(rec_u_path.read_text(encoding="utf-8"))
    rec_u["design_revision"]["brief_path"] = None
    rec_u["design_revision"]["brief_sha256"] = None
    rec_u_path.write_text(json.dumps(rec_u, indent=2), encoding="utf-8")
    orig_read_bytes = Path.read_bytes
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda self: (_ for _ in ()).throw(PermissionError("unreadable brief"))
        if Path(self) == (proj_u.resolve() / "design_brief.md")
        else orig_read_bytes(self),
    )
    assert _nested_project_owned_paths(proj_u, unr_ws.resolve()) == set()
    monkeypatch.undo()

    # 5. Tracking repo with no ignore on .research/runs still records git_dirty=False
    trk_ws = tmp_path / "gate34_clean_tracked_runs"
    (trk_ws / ".research" / "runs").mkdir(parents=True)
    (trk_ws / "outputs").mkdir()
    (trk_ws / ".research" / "design_brief.md").write_text(
        "---\nstatus: draft\n---\n\n## 1. Research Question\n**Sharpened RQ**: T\n\n"
        "## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nOLS.\n",
        encoding="utf-8",
    )
    (trk_ws / ".research" / "runs" / ".gitkeep").write_text("", encoding="utf-8")
    (trk_ws / "outputs" / "res.json").write_text('{"ok": true}\n', encoding="utf-8")
    subprocess.run(["git", "init", str(trk_ws)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(trk_ws), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(trk_ws), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(trk_ws), "add", "."], check=True)
    subprocess.run(["git", "-C", str(trk_ws), "commit", "-m", "init"], check=True, capture_output=True)
    trk_rec = record_run_receipt(
        trk_ws,
        run_id="r-trk-1",
        command_or_procedure="python run.py",
        archetype="empirical",
        status="completed",
        outputs=[{"path": "outputs/res.json"}],
        controls={"control_role": "primary", "outcome_polarity": "supporting"},
    )
    assert trk_rec["receipt"]["execution"]["git_dirty"] is False


def test_gate35_remediations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Gate 35 fixes: raw CLI/verify receipt ancestors, lazy trusted_wf_root receipt scoping, execute evidence check, unreadable confirmatory brief fail-closed, ledger lock link check, and stop-decision availability."""
    from research_hub.context_cli import context_record_run
    from research_hub.run_provenance import _is_linked_node
    from research_hub.workflow_runtime import _nested_project_owned_paths

    # 1. context_record_run and verify_run_receipts pass raw vault ancestors before .resolve()
    real_v = tmp_path / "gate35_real_vault"
    (real_v / ".research" / "runs").mkdir(parents=True)
    alias_v = tmp_path / "gate35_alias_vault"
    alias_v.mkdir()
    orig_lstat = Path.lstat
    orig_is_symlink = Path.is_symlink
    monkeypatch.setattr(
        Path,
        "is_symlink",
        lambda self: True if Path(self) == alias_v else orig_is_symlink(self),
    )
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda self: SimpleNamespace(
            st_mode=orig_lstat(self).st_mode,
            st_file_attributes=(0x400 if Path(self) == alias_v else 0),
        ),
    )
    args = SimpleNamespace(
        vault=str(alias_v),
        run_id="r-link-cli",
        command_text="python run.py",
        archetype="empirical",
        project_id=None,
        contribution_type=None,
        status="completed",
        classification="exploratory",
        primary_endpoint=None,
        deviation_reason=None,
        seed=None,
        n_repeats=None,
        delegate_model=None,
        experimental_model=None,
        prompt_sha256=None,
        environment_lock_sha256=None,
        script_path=None,
        inputs_json="[]",
        outputs_json="[]",
        controls_json="{}",
        notes=None,
    )
    assert context_record_run(args, None) == 1
    with pytest.raises(ValueError, match="symlink or junction"):
        verify_run_receipts(alias_v)
    monkeypatch.undo()

    # 2. Nested workflow validation does not read files outside RESEARCH_HUB_WORKFLOW_ROOT
    scope_ws = tmp_path / "gate35_wf_scope"
    proj_s = scope_ws / ".research" / "projects" / "proj-s"
    (proj_s / "workflow").mkdir(parents=True)
    (proj_s / "runs").mkdir(parents=True)
    (scope_ws / "sub").mkdir()
    (scope_ws / "outside").mkdir()
    outside_secret = scope_ws / "outside" / "secret.csv"
    outside_secret.write_text("secret\n", encoding="utf-8")
    (proj_s / "design_brief.md").write_text(
        "---\nstatus: draft\n---\n\n## 1. Research Question\n**Sharpened RQ**: T\n\n"
        "## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nOLS.\n",
        encoding="utf-8",
    )
    record_run_receipt(
        scope_ws,
        project_id="proj-s",
        run_id="r-scope-1",
        command_or_procedure="python run.py",
        archetype="empirical",
        classification="exploratory",
        status="completed",
        outputs=[{"path": "outside/secret.csv"}],
        controls={"control_role": "primary", "outcome_polarity": "supporting"},
    )
    wf_path_s = proj_s / "workflow_state.yml"
    initialize_workflow(scope_ws, workflow_id="wf-scope-nested", state_path=wf_path_s)
    doc_s = load_state(wf_path_s)
    doc_s["current_stage"] = "execute"
    doc_s["artifacts"] = [
        {
            "path": "outside/secret.csv",
            "stage": "execute",
            "sha256": _sha256_text("secret\n"),
            "created_at": "2026-11-29T00:00:00Z",
        }
    ]
    read_log: list[Path] = []
    orig_read_bytes = Path.read_bytes

    def _spy_read(self: Path) -> bytes:
        read_log.append(Path(self))
        return orig_read_bytes(self)

    monkeypatch.setenv("RESEARCH_HUB_WORKFLOW_ROOT", str(scope_ws / "sub"))
    monkeypatch.setattr(Path, "read_bytes", _spy_read)
    scope_findings = validate_state_document(doc_s, state_path=wf_path_s)
    assert any("escapes allowed workflow root" in f["message"] for f in scope_findings)
    assert outside_secret.resolve() not in {p.resolve() for p in read_log}
    assert (
        _nested_project_owned_paths(
            proj_s, scope_ws.resolve(), trusted_wf_root=proj_s.resolve()
        )
        == set()
    )
    assert outside_secret.resolve() not in {p.resolve() for p in read_log}

    # 3. Execute stage rejects non-.json evidence_packet_refs outside RESEARCH_HUB_WORKFLOW_ROOT
    doc_exec_esc = load_state(wf_path_s)
    doc_exec_esc["current_stage"] = "execute"
    doc_exec_esc["artifacts"] = []
    doc_exec_esc["evidence_packet_refs"] = ["outside/secret.txt"]
    (scope_ws / "outside" / "secret.txt").write_text("out\n", encoding="utf-8")
    exec_findings = validate_state_document(doc_exec_esc, state_path=wf_path_s)
    assert any(f["path"] == "$.evidence_packet_refs[0]" for f in exec_findings)
    assert any(f["path"] == "$.current_stage" for f in exec_findings)
    monkeypatch.undo()

    # 4. Unreadable canonical brief with a confirmatory receipt fails closed without raising PermissionError
    conf_ws = tmp_path / "gate35_conf_unreadable"
    proj_c = conf_ws / ".research" / "projects" / "proj-c"
    (proj_c / "runs").mkdir(parents=True)
    (conf_ws / "inputs").mkdir()
    (conf_ws / "inputs" / "in.csv").write_text("k\n1\n", encoding="utf-8")
    (conf_ws / "outputs").mkdir()
    (conf_ws / "outputs" / "c.csv").write_text("v\n1\n", encoding="utf-8")
    (proj_c / "design_brief.md").write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n"
        "**Sharpened RQ**: Estimate X.\n"
        "**Falsification condition**: Held-out AUC < 0.5.\n\n"
        "## 3. Identifiability\nStratified split.\n\n"
        "## 4. Validation plan\nSeeded baseline + ablation.\n",
        encoding="utf-8",
    )
    record_run_receipt(
        conf_ws,
        project_id="proj-c",
        run_id="r-conf-unr",
        command_or_procedure="python run.py",
        archetype="empirical",
        classification="confirmatory",
        primary_endpoint="AUC",
        status="completed",
        inputs=[{"path": "inputs/in.csv"}],
        outputs=[{"path": "outputs/c.csv"}],
        controls={"control_role": "primary", "outcome_polarity": "supporting"},
    )
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda self: (_ for _ in ()).throw(PermissionError("unreadable brief"))
        if Path(self) == (proj_c.resolve() / "design_brief.md")
        else orig_read_bytes(self),
    )
    assert _nested_project_owned_paths(proj_c, conf_ws.resolve()) == set()
    monkeypatch.undo()

    # 5. Ledger lock file itself cannot be a symlink/junction
    lock_ws = tmp_path / "gate35_lock_link"
    (lock_ws / ".research" / "runs").mkdir(parents=True)
    lock_target = (lock_ws / ".research" / "runs" / ".run_ledger.lock").resolve()
    from research_hub import run_provenance as rp_mod

    orig_rp_link = rp_mod._is_linked_node
    monkeypatch.setattr(
        rp_mod,
        "_is_linked_node",
        lambda node: True if Path(node).resolve() == lock_target else orig_rp_link(node),
    )
    with pytest.raises(ValueError, match="Run ledger lock path"):
        record_run_receipt(
            lock_ws,
            run_id="r-lock-1",
            command_or_procedure="python run.py",
            archetype="empirical",
            status="completed",
            controls={"control_role": "primary", "outcome_polarity": "supporting"},
        )
    monkeypatch.undo()

    # 6. Human stop decisions succeed even when RESEARCH_HUB_WORKFLOW_ROOT traverses a linked path
    stop_ws = tmp_path / "gate35_stop_wf_root"
    (stop_ws / ".research").mkdir(parents=True)
    (stop_ws / ".research" / "design_brief.md").write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n"
        "**Sharpened RQ**: Estimate X.\n"
        "**Falsification condition**: Held-out AUC < 0.5.\n\n"
        "## 3. Identifiability\nStratified split.\n\n"
        "## 4. Validation plan\nSeeded baseline + ablation.\n",
        encoding="utf-8",
    )
    stop_wf = Path(initialize_workflow(stop_ws, workflow_id="wf-stop-root")["state_path"])
    brief_sha = hashlib.sha256((stop_ws / ".research" / "design_brief.md").read_bytes()).hexdigest()
    prep = prepare_gated_action(
        stop_wf,
        {
            "action_id": "exp-stop-1",
            "tool": "python",
            "mode": "write",
            "scope": ["scripts/run.py"],
            "input_hashes": [brief_sha],
            "parameters_hash": "e" * 64,
            "validation_contract": "AUC",
        },
        gate="experiment_authorization",
    )
    linked_wf_root = tmp_path / "linked_wf_root_setting"
    linked_wf_root.mkdir()
    monkeypatch.setenv("RESEARCH_HUB_WORKFLOW_ROOT", str(linked_wf_root))
    from research_hub import workflow_runtime as wr_mod

    orig_raw_link = wr_mod._raw_path_is_linked
    monkeypatch.setattr(
        wr_mod,
        "_raw_path_is_linked",
        lambda p: True if Path(p) == linked_wf_root else orig_raw_link(p),
    )
    with pytest.raises(WorkflowContractError, match="RESEARCH_HUB_WORKFLOW_ROOT"):
        decide_workflow(
            stop_wf,
            outcome="accept",
            actor="human:lead",
            rationale="Accept should still reject linked RESEARCH_HUB_WORKFLOW_ROOT",
            action_hash=prep["action_hash"],
            _local_confirmation=_LOCAL_TTY_CONFIRMATION,
        )
    stop_wf_rev = stop_ws / ".research" / "workflow_revise.yml"
    stop_wf_rev.write_text(stop_wf.read_text(encoding="utf-8"), encoding="utf-8")
    revised = decide_workflow(
        stop_wf_rev,
        outcome="revise",
        actor="human:lead",
        rationale="Human revise must still work even if RESEARCH_HUB_WORKFLOW_ROOT is broken",
        action_hash=prep["action_hash"],
    )
    assert revised["state"]["status"] == "blocked"
    cancelled = decide_workflow(
        stop_wf,
        outcome="cancel",
        actor="human:lead",
        rationale="Human stop must still work even if RESEARCH_HUB_WORKFLOW_ROOT is broken",
        action_hash=prep["action_hash"],
    )
    assert cancelled["state"]["status"] == "cancelled"


def test_gate36_remediations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Gate 36 fixes: context_audit linked ancestor early bailout, Workspace ancestor check, design-stage external_write acceptance under linked wf root, stopped-workflow zero external reads, unreadable brief structured findings, JSON array evidence packet, and atomic no-follow file_lock."""
    from research_hub.evidence_harness import validate_evidence_packet
    from research_hub.locks import file_lock
    from research_hub.workflow_runtime import validate_workflow
    from research_hub.workspace.core import WorkspaceError

    # 1. context_audit rejects linked vault ancestor BEFORE reading design_brief or workspace metadata
    real_aud = tmp_path / "gate36_real_aud"
    (real_aud / ".research").mkdir(parents=True)
    brief_aud = real_aud / ".research" / "design_brief.md"
    brief_aud.write_text("# SECRET_BRIEF_SHOULD_NOT_BE_READ\n", encoding="utf-8")
    alias_aud = tmp_path / "gate36_alias_aud"
    alias_aud.mkdir()
    orig_lstat = Path.lstat
    orig_is_symlink = Path.is_symlink
    orig_read_text = Path.read_text
    brief_read_hit: list[Path] = []

    def _spy_text(self: Path, *a, **kw) -> str:
        if Path(self).name == "design_brief.md":
            brief_read_hit.append(Path(self))
        return orig_read_text(self, *a, **kw)

    monkeypatch.setattr(
        Path,
        "is_symlink",
        lambda self: True if Path(self) == alias_aud else orig_is_symlink(self),
    )
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda self: SimpleNamespace(
            st_mode=orig_lstat(self).st_mode,
            st_file_attributes=(0x400 if Path(self) == alias_aud else 0),
        ),
    )
    monkeypatch.setattr(Path, "read_text", _spy_text)
    aud_args = SimpleNamespace(vault=str(alias_aud), strict=True, project_id=None, target_stage=None)
    assert context_audit(aud_args, None) == 1
    assert not brief_read_hit
    out_aud = capsys.readouterr().out
    assert "must not be or traverse a symlink or junction" in out_aud
    assert "SECRET_BRIEF_SHOULD_NOT_BE_READ" not in out_aud
    monkeypatch.undo()

    # 2. Workspace rejects linked ancestors before resolve (protects run-receipt-save / run-receipt-list)
    ws_parent = tmp_path / "gate36_ws_alias_parent"
    ws_child = ws_parent / "ws"
    ws_child.mkdir(parents=True)
    monkeypatch.setattr(
        Path,
        "is_symlink",
        lambda self: True if Path(self) == ws_parent else orig_is_symlink(self),
    )
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda self: SimpleNamespace(
            st_mode=orig_lstat(self).st_mode,
            st_file_attributes=(0x400 if Path(self) == ws_parent else 0),
        ),
    )
    with pytest.raises(WorkspaceError) as exc_ws:
        Workspace(ws_child)
    assert exc_ws.value.code == "unsafe_path"
    monkeypatch.undo()

    # 3. Linked RESEARCH_HUB_WORKFLOW_ROOT blocks external_write acceptance even in design stage
    ext_ws = tmp_path / "gate36_design_external_accept"
    (ext_ws / ".research").mkdir(parents=True)
    ext_wf = Path(initialize_workflow(ext_ws, workflow_id="wf-design-ext")["state_path"])
    prep_ext = prepare_gated_action(
        ext_wf,
        {
            "action_id": "upload-nlm",
            "tool": "notebooklm",
            "mode": "write",
            "scope": ["outputs/summary.md"],
            "input_hashes": [],
            "parameters_hash": "a" * 64,
            "validation_contract": "confirm upload",
        },
        gate="external_write",
    )
    bad_wf_root = tmp_path / "gate36_linked_wf_root"
    bad_wf_root.mkdir()
    monkeypatch.setenv("RESEARCH_HUB_WORKFLOW_ROOT", str(bad_wf_root))
    from research_hub import workflow_runtime as wr_mod

    orig_raw_link = wr_mod._raw_path_is_linked
    monkeypatch.setattr(
        wr_mod,
        "_raw_path_is_linked",
        lambda p: True if Path(p) == bad_wf_root else orig_raw_link(p),
    )
    with pytest.raises(WorkflowContractError, match="RESEARCH_HUB_WORKFLOW_ROOT"):
        decide_workflow(
            ext_wf,
            outcome="accept",
            actor="human:lead",
            rationale="Cannot accept external_write while wf root is linked",
            action_hash=prep_ext["action_hash"],
            _local_confirmation=_LOCAL_TTY_CONFIRMATION,
        )

    # 4. Inspecting a stopped (cancelled) workflow in execute stage with linked wf root reads NO external files
    stop_exec_ws = tmp_path / "gate36_stopped_execute"
    proj_se = stop_exec_ws / ".research" / "projects" / "proj-se"
    (proj_se / "runs").mkdir(parents=True)
    (stop_exec_ws / "outputs").mkdir()
    shared_csv = stop_exec_ws / "outputs" / "shared.csv"
    shared_csv.write_text("v\n1\n", encoding="utf-8")
    (proj_se / "design_brief.md").write_text(
        "---\nstatus: draft\n---\n\n## 1. Research Question\n**Sharpened RQ**: T\n\n"
        "## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nOLS.\n",
        encoding="utf-8",
    )
    wf_se = proj_se / "workflow_state.yml"
    initialize_workflow(stop_exec_ws, workflow_id="wf-stopped-exec", state_path=wf_se)
    doc_se = load_state(wf_se)
    doc_se["current_stage"] = "execute"
    doc_se["status"] = "cancelled"
    doc_se["decisions"] = [
        {
            "action_id": "stop-1",
            "action_hash": "b" * 64,
            "preview_hash": "b" * 64,
            "gate": "experiment_authorization",
            "outcome": "cancel",
            "scope": ["scripts/run.py"],
            "parameters_hash": "c" * 64,
            "resource_bounds": {},
            "decided_at": "2026-11-29T00:00:00Z",
            "decided_by": "human:lead",
            "rationale": "stop",
            "authorization_source": "direct_human_stop",
        }
    ]
    doc_se["evidence_packet_refs"] = ["outputs/shared.csv"]
    read_bytes_log: list[Path] = []
    orig_read_bytes = Path.read_bytes
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda self: (read_bytes_log.append(Path(self)), orig_read_bytes(self))[1],
    )
    cancelled_findings = validate_state_document(doc_se, state_path=wf_se)
    assert cancelled_findings == []
    assert shared_csv.resolve() not in {p.resolve() for p in read_bytes_log}
    monkeypatch.undo()

    # 5. validate_workflow returns structured finding instead of crashing when design_brief.md raises PermissionError
    perm_ws = tmp_path / "gate36_perm_brief"
    (perm_ws / ".research").mkdir(parents=True)
    perm_brief = perm_ws / ".research" / "design_brief.md"
    perm_brief.write_text(
        "---\nstatus: draft\n---\n\n## 1. Research Question\n**Sharpened RQ**: T\n\n"
        "## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nOLS.\n",
        encoding="utf-8",
    )
    perm_wf = Path(initialize_workflow(perm_ws, workflow_id="wf-perm-brief")["state_path"])
    doc_pw = load_state(perm_wf)
    doc_pw["current_stage"] = "execute"
    doc_pw["decisions"] = [
        {
            "action_id": "d-1",
            "action_hash": "b" * 64,
            "preview_hash": "b" * 64,
            "gate": "experiment_authorization",
            "outcome": "cancel",
            "scope": ["scripts/run.py"],
            "parameters_hash": "c" * 64,
            "resource_bounds": {},
            "decided_at": "2026-11-29T00:00:00Z",
            "decided_by": "human:lead",
            "rationale": "ok",
            "authorization_source": "direct_human_stop",
        }
    ]
    wr_mod._atomic_write_yaml(perm_wf, doc_pw)
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda self: (_ for _ in ()).throw(PermissionError("locked brief"))
        if Path(self).resolve() == perm_brief.resolve()
        else orig_read_bytes(self),
    )
    perm_res = validate_workflow(perm_wf)
    assert perm_res["ok"] is False
    assert any("unreadable" in f["message"] for f in perm_res["findings"])
    monkeypatch.undo()

    # 6. JSON array inside evidence packet produces structured finding instead of AttributeError
    assert any(f["path"] == "$" for f in validate_evidence_packet([]))  # type: ignore[arg-type]
    arr_ws = tmp_path / "gate36_json_array_pkt"
    (arr_ws / ".research").mkdir(parents=True)
    (arr_ws / ".research" / "design_brief.md").write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n**Sharpened RQ**: T\n**Falsification condition**: Stop.\n\n"
        "## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nOLS.\n",
        encoding="utf-8",
    )
    (arr_ws / "outputs").mkdir()
    (arr_ws / "outputs" / "arr_pkt.json").write_text("[]\n", encoding="utf-8")
    arr_wf = Path(initialize_workflow(arr_ws, workflow_id="wf-arr-pkt")["state_path"])
    doc_arr = load_state(arr_wf)
    doc_arr["current_stage"] = "execute"
    doc_arr["evidence_packet_refs"] = ["outputs/arr_pkt.json"]
    doc_arr["artifacts"] = [
        {
            "path": ".research/design_brief.md",
            "stage": "design",
            "sha256": _sha256_text((arr_ws / ".research" / "design_brief.md").read_text(encoding="utf-8")),
            "created_at": "2026-11-29T00:00:00Z",
        },
        {
            "path": "outputs/arr_pkt.json",
            "stage": "execute",
            "sha256": _sha256_text("[]\n"),
            "created_at": "2026-11-29T00:00:00Z",
        },
    ]
    arr_findings = validate_state_document(doc_arr, state_path=arr_wf)
    assert any(
        f["path"] == "$.evidence_packet_refs[0]" and "evidence packet validation failed" in f["message"]
        for f in arr_findings
    )

    # 7. Atomic file_lock opens handle safely & rejects reparse point attributes reported on opened handle
    lck_dir = tmp_path / "gate36_locks"
    lck_dir.mkdir()
    with file_lock(lck_dir / "clean"):
        assert (lck_dir / "clean.lock").exists()
    from research_hub import locks as locks_mod

    if hasattr(locks_mod, "_BY_HANDLE_FILE_INFORMATION"):
        orig_get_info = locks_mod._kernel32.GetFileInformationByHandle

        def _reparse_info(handle, ptr):
            ok = orig_get_info(handle, ptr)
            if ok:
                ctypes_obj = locks_mod.ctypes.cast(
                    ptr, locks_mod.ctypes.POINTER(locks_mod._BY_HANDLE_FILE_INFORMATION)
                ).contents
                ctypes_obj.dwFileAttributes |= 0x400
            return ok

        monkeypatch.setattr(locks_mod._kernel32, "GetFileInformationByHandle", _reparse_info)
        with pytest.raises(ValueError, match="symlink or reparse point"):
            with file_lock(lck_dir / "swapped"):
                pass
        monkeypatch.undo()


def test_gate37_remediations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Gate 37 fixes: cancellation in write stage with linked wf root, check_policy blocks terminal/non-running workflows, verify_delegate_scope requires baseline_commit/before_snapshot and checks committed history, completed/terminal receipts require existing files on disk, and validate_evidence_packet handles malformed nested values cleanly."""
    from research_hub.evidence_harness import validate_evidence_packet
    from research_hub.workflow_runtime import workflow_status
    from research_hub.workspace.core import WorkspaceError
    from research_hub.workspace.executor import check_policy

    # 1. write-stage workflow grounded solely by successful action output can still be cancelled under linked wf root
    w_ws = tmp_path / "gate37_write_cancel"
    (w_ws / ".research").mkdir(parents=True)
    (w_ws / "outputs").mkdir()
    res_csv = w_ws / "outputs" / "res.csv"
    res_csv.write_text("x\n1\n", encoding="utf-8")
    (w_ws / ".research" / "design_brief.md").write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n**Sharpened RQ**: Test X.\n**Falsification condition**: Stop.\n\n"
        "## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nOLS.\n",
        encoding="utf-8",
    )
    w_wf = Path(initialize_workflow(w_ws, workflow_id="wf-write-cancel")["state_path"])
    prep_rel = prepare_gated_action(
        w_wf,
        {
            "action_id": "rel-1",
            "tool": "codex",
            "mode": "write",
            "scope": ["manuscript/draft.md"],
            "input_hashes": [],
            "parameters_hash": "a" * 64,
            "validation_contract": "draft ok",
        },
        gate="semantic_revision",
    )
    doc_w = load_state(w_wf)
    doc_w["current_stage"] = "write"
    doc_w["actions"] = [
        {
            "action_id": "exec-1",
            "action_hash": "b" * 64,
            "stage": "execute",
            "tool": "python",
            "mode": "write",
            "scope": ["outputs/"],
            "input_hashes": [],
            "max_attempts": 1,
            "validation_contract": "res.csv",
            "attempts": [
                {
                    "number": 1,
                    "started_at": "2026-11-29T00:00:00Z",
                    "finished_at": "2026-11-29T00:01:00Z",
                    "status": "success",
                    "outputs": ["outputs/res.csv"],
                    "validation_result": "ok",
                }
            ],
        }
    ]
    from research_hub import workflow_runtime as wr_mod

    wr_mod._atomic_write_yaml(w_wf, doc_w)
    bad_root = tmp_path / "gate37_linked_root"
    bad_root.mkdir()
    monkeypatch.setenv("RESEARCH_HUB_WORKFLOW_ROOT", str(bad_root))
    orig_raw_link = wr_mod._raw_path_is_linked
    monkeypatch.setattr(
        wr_mod,
        "_raw_path_is_linked",
        lambda p: True if Path(p) == bad_root else orig_raw_link(p),
    )
    cancelled_w = decide_workflow(
        w_wf,
        outcome="cancel",
        actor="human:lead",
        rationale="Stop despite broken root",
        action_hash=prep_rel["action_hash"],
    )
    assert cancelled_w["state"]["status"] == "cancelled"
    status_w = workflow_status(w_wf)
    assert status_w["ok"] is True
    assert status_w["status"] == "cancelled"
    monkeypatch.undo()

    # 2. Connected task claim & check_policy fail closed when project workflow is cancelled or blocked
    ws_p = tmp_path / "gate37_policy_ws"
    ws_p.mkdir()
    ws = Workspace(ws_p)
    proj = ws.create_project(id="proj-term", title="Term", archetype="formal")
    (ws_p / "proof.lean").write_text("theorem x : True := trivial\n", encoding="utf-8")
    ws.register_artifact(proj["id"], path="proof.lean", role="analysis")
    tasks = TaskService(ws)
    task = tasks.create(proj["id"], operation="frame", mode="connected", instructions="Frame")
    proj_wf = ws_p / ".research" / "projects" / proj["id"] / "workflow_state.yml"
    for bad_status in ("cancelled", "blocked"):
        wf_doc = load_state(proj_wf)
        wf_doc["status"] = bad_status
        wr_mod._atomic_write_yaml(proj_wf, wf_doc)
        with pytest.raises(WorkspaceError) as exc_pol:
            check_policy(ws, proj["id"])
        assert exc_pol.value.code == "policy_blocked"
        with pytest.raises(WorkspaceError) as exc_clm:
            tasks.claim(task["id"])
        assert exc_clm.value.code == "policy_blocked"

    # 3. verify_delegate_scope catches committed edits and requires baseline_commit or before_snapshot
    iso_home = tmp_path / "gate37_iso_home"
    iso_home.mkdir()
    iso_cfg = iso_home / ".gitconfig"
    iso_cfg.write_text("", encoding="utf-8")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("HOME", str(iso_home))
        mp.setenv("USERPROFILE", str(iso_home))
        mp.setenv("XDG_CONFIG_HOME", str(iso_home / ".xdg"))
        mp.setenv("GIT_CONFIG_GLOBAL", str(iso_cfg))
        mp.setenv("GIT_CONFIG_NOSYSTEM", "1")
        g_ws = tmp_path / "gate37_git_committed"
        (g_ws / "src").mkdir(parents=True)
        (g_ws / ".research").mkdir(parents=True)
        (g_ws / ".research" / "design_brief.md").write_text("orig\n", encoding="utf-8")
        (g_ws / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "init", str(g_ws)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(g_ws), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(g_ws), "config", "user.name", "Test"], check=True)
        subprocess.run(["git", "-C", str(g_ws), "add", "."], check=True)
        subprocess.run(["git", "-C", str(g_ws), "commit", "-m", "init"], check=True, capture_output=True)
        base_sha = subprocess.run(
            ["git", "-C", str(g_ws), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        base_snap = capture_tree_snapshot(g_ws)

        # Clean allowed commit passes ONLY when both before_snapshot and baseline_commit are supplied
        (g_ws / "src" / "ok.py").write_text("x = 2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(g_ws), "add", "src/ok.py"], check=True)
        subprocess.run(["git", "-C", str(g_ws), "commit", "-m", "allowed"], check=True, capture_output=True)
        no_base_rep = verify_delegate_scope(g_ws, allowed_paths=["src/"], compile_python=False)
        assert no_base_rep["ok"] is False
        assert "baseline_commit" in (no_base_rep["inventory_error"] or "")
        no_snap_rep = verify_delegate_scope(
            g_ws, allowed_paths=["src/"], baseline_commit=base_sha, compile_python=False
        )
        assert no_snap_rep["ok"] is False
        assert "before_snapshot" in (no_snap_rep["inventory_error"] or "")
        ok_base_rep = verify_delegate_scope(
            g_ws,
            allowed_paths=["src/"],
            before_snapshot=base_snap,
            baseline_commit=base_sha,
            compile_python=True,
        )
        assert ok_base_rep["ok"] is True

        # Committed edit to .research/design_brief.md followed by revert commit is still caught via log
        (g_ws / ".research" / "design_brief.md").write_text("tampered\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(g_ws), "add", ".research/design_brief.md"], check=True)
        subprocess.run(["git", "-C", str(g_ws), "commit", "-m", "tamper"], check=True, capture_output=True)
        (g_ws / ".research" / "design_brief.md").write_text("orig\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(g_ws), "add", ".research/design_brief.md"], check=True)
        subprocess.run(["git", "-C", str(g_ws), "commit", "-m", "revert"], check=True, capture_output=True)
        caught_prot = verify_delegate_scope(
            g_ws, allowed_paths=["src/"], baseline_commit=base_sha, compile_python=False
        )
        assert caught_prot["ok"] is False
        assert ".research/design_brief.md" in caught_prot["protected_violations"]

        # Non-ancestor rewritten baseline_commit fails closed
        orphan_sha = subprocess.run(
            ["git", "-C", str(g_ws), "commit-tree", "HEAD^{tree}", "-m", "orphan"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        rewritten_rep = verify_delegate_scope(
            g_ws, allowed_paths=["src/"], baseline_commit=orphan_sha, compile_python=False
        )
        assert rewritten_rep["ok"] is False
        assert "descend" in (rewritten_rep["inventory_error"] or "")

    # 4. Terminal runs with missing declared inputs/outputs fail before finalizing an immutable receipt
    rec_ws = tmp_path / "gate37_missing_output"
    (rec_ws / ".research" / "runs").mkdir(parents=True)
    (rec_ws / "inputs").mkdir()
    (rec_ws / "inputs" / "in.csv").write_text("x\n1\n", encoding="utf-8")
    (rec_ws / "outputs").mkdir()
    (rec_ws / "outputs" / "good.csv").write_text("y\n1\n", encoding="utf-8")
    (rec_ws / ".research" / "design_brief.md").write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n**Sharpened RQ**: Estimate X.\n**Falsification condition**: Stop.\n\n"
        "## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nOLS.\n",
        encoding="utf-8",
    )
    for bad_status in ("completed", "failed"):
        with pytest.raises(ValueError, match="does not exist"):
            record_run_receipt(
                rec_ws,
                run_id=f"r-miss-{bad_status}",
                command_or_procedure="python run.py",
                archetype="empirical",
                classification="exploratory",
                status=bad_status,
                inputs=[{"path": "inputs/in.csv"}],
                outputs=[{"path": "outputs/missing.csv"}],
                controls={"control_role": "primary", "outcome_polarity": "supporting"},
            )
    assert not (rec_ws / ".research" / "runs" / "r-miss-completed.json").exists()
    conf_ok = record_run_receipt(
        rec_ws,
        run_id="r-conf-clean",
        command_or_procedure="python run.py",
        archetype="empirical",
        classification="confirmatory",
        primary_endpoint="AUC",
        status="completed",
        inputs=[{"path": "inputs/in.csv"}],
        outputs=[{"path": "outputs/good.csv"}],
        controls={"control_role": "primary", "outcome_polarity": "supporting"},
    )
    assert conf_ok["receipt"]["design_revision"]["classification"] == "confirmatory"

    # 5. Malformed evidence objects (e.g. sources: null / unhashable source_id) return structured findings cleanly
    for bad_pkt in (
        {"sources": None},
        {"sources": [{}, {}]},
        {"sources": [{"source_id": []}], "claims": [{"supporting_source_ids": [[]]}]},
    ):
        pkt_findings = validate_evidence_packet(bad_pkt)  # type: ignore[arg-type]
        assert pkt_findings


def test_gate38_remediations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Gate 38 fixes: execute_claimed re-checks workflow policy before audit, git --no-renames catches protected renames, verify_delegate_scope honors both before_snapshot and baseline_commit, and unknown status receipts reject absent inputs/outputs."""
    from research_hub.workflow_runtime import _atomic_write_yaml
    from research_hub.workspace import writing as writing_mod

    # 1. Connected audit task stops before running adapter.audit if workflow was cancelled after claim()
    ws_dir = tmp_path / "gate38_audit_stop"
    ws_dir.mkdir()
    ws = Workspace(ws_dir)
    proj = ws.create_project(id="proj-aud-stop", title="Aud Stop", archetype="formal")
    (ws_dir / "proof.lean").write_text("theorem x : True := trivial\n", encoding="utf-8")
    ws.register_artifact(proj["id"], path="proof.lean", role="analysis")
    tasks = TaskService(ws)
    audit_called: list[str] = []

    class _FakeWritingAdapter:
        sha256 = None

        def audit(self, w, pid):
            audit_called.append(pid)
            return {"ok": True}

    monkeypatch.setattr(writing_mod, "WritingAdapter", _FakeWritingAdapter)
    aud_task = tasks.create(proj["id"], operation="audit", mode="connected", instructions="Run audit")
    claimed_aud = tasks.claim(aud_task["id"])
    proj_wf = ws_dir / ".research" / "projects" / proj["id"] / "workflow_state.yml"
    wf_doc = load_state(proj_wf)
    wf_doc["status"] = "cancelled"
    _atomic_write_yaml(proj_wf, wf_doc)

    from research_hub.workspace.core import WorkspaceError

    with pytest.raises(WorkspaceError) as exc_aud:
        tasks.execute_claimed(claimed_aud)
    assert exc_aud.value.code == "policy_blocked"
    assert tasks.get_status(claimed_aud["id"]) == "failed"
    assert not audit_called
    monkeypatch.undo()

    # 2 & 3. verify_delegate_scope catches committed protected renames (--no-renames) AND honors baseline_commit alongside before_snapshot
    rn_ws = tmp_path / "gate38_rename_both_baselines"
    (rn_ws / "src").mkdir(parents=True)
    (rn_ws / ".research").mkdir(parents=True)
    secret_body = "confidential_design\n"
    (rn_ws / ".research" / "design_brief.md").write_text(secret_body, encoding="utf-8")
    (rn_ws / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", str(rn_ws)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(rn_ws), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(rn_ws), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(rn_ws), "add", "."], check=True)
    subprocess.run(["git", "-C", str(rn_ws), "commit", "-m", "init"], check=True, capture_output=True)
    base_sha = subprocess.run(
        ["git", "-C", str(rn_ws), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    before_snap = capture_tree_snapshot(rn_ws)

    # Pure git move from protected .research/design_brief.md -> allowed src/moved_brief.py
    subprocess.run(
        ["git", "-C", str(rn_ws), "mv", ".research/design_brief.md", "src/moved_brief.py"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(rn_ws), "commit", "-m", "rename move"], check=True, capture_output=True)
    rn_rep = verify_delegate_scope(
        rn_ws, allowed_paths=["src/"], baseline_commit=base_sha, compile_python=False
    )
    assert rn_rep["ok"] is False
    assert ".research/design_brief.md" in rn_rep["protected_violations"]

    # Touch protected file, commit, and revert so bytes match before_snapshot -> supplying BOTH must STILL catch via baseline_commit!
    rv_ws = tmp_path / "gate38_both_revert"
    (rv_ws / "src").mkdir(parents=True)
    (rv_ws / ".research").mkdir(parents=True)
    (rv_ws / ".research" / "design_brief.md").write_text("orig\n", encoding="utf-8")
    (rv_ws / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", str(rv_ws)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(rv_ws), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(rv_ws), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(rv_ws), "add", "."], check=True)
    subprocess.run(["git", "-C", str(rv_ws), "commit", "-m", "init"], check=True, capture_output=True)
    rv_base = subprocess.run(
        ["git", "-C", str(rv_ws), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    rv_snap = capture_tree_snapshot(rv_ws)
    (rv_ws / ".research" / "design_brief.md").write_text("tamper\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(rv_ws), "add", ".research/design_brief.md"], check=True)
    subprocess.run(["git", "-C", str(rv_ws), "commit", "-m", "tamper"], check=True, capture_output=True)
    (rv_ws / ".research" / "design_brief.md").write_text("orig\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(rv_ws), "add", ".research/design_brief.md"], check=True)
    subprocess.run(["git", "-C", str(rv_ws), "commit", "-m", "revert"], check=True, capture_output=True)
    both_rep = verify_delegate_scope(
        rv_ws,
        allowed_paths=["src/"],
        before_snapshot=rv_snap,
        baseline_commit=rv_base,
        compile_python=False,
    )
    assert both_rep["ok"] is False
    assert ".research/design_brief.md" in both_rep["protected_violations"]
    assert before_snap  # keep used

    # 4. 'unknown' non-started receipts cannot declare absent inputs or outputs to poison later confirmatory runs
    unk_ws = tmp_path / "gate38_unknown_missing"
    (unk_ws / ".research" / "runs").mkdir(parents=True)
    (unk_ws / "inputs").mkdir()
    (unk_ws / "inputs" / "in.csv").write_text("x\n1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="does not exist"):
        record_run_receipt(
            unk_ws,
            run_id="r-unk-miss",
            command_or_procedure="python run.py",
            archetype="empirical",
            classification="exploratory",
            status="unknown",
            inputs=[{"path": "inputs/in.csv"}],
            outputs=[{"path": "outputs/missing.csv"}],
            controls={"control_role": "primary", "outcome_polarity": "supporting"},
        )
    assert not (unk_ws / ".research" / "runs" / "r-unk-miss.json").exists()


def test_gate39_remediations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Gate 39 fixes: task cancellation before adapter.audit stops execution, baseline_commit requires full commit OID (rejecting symbolic refs), before_snapshot + baseline_commit also checks staged Git index, and started receipts with pending future outputs do not block peer confirmatory runs."""
    from research_hub.workspace import writing as writing_mod

    # 1. Task cancelled between claim() and execute_claimed() stops BEFORE adapter.audit even while workflow stays running
    ws_dir = tmp_path / "gate39_task_cancel_audit"
    ws_dir.mkdir()
    ws = Workspace(ws_dir)
    proj = ws.create_project(id="proj-tcan", title="Task Cancel", archetype="formal")
    (ws_dir / "proof.lean").write_text("theorem x : True := trivial\n", encoding="utf-8")
    ws.register_artifact(proj["id"], path="proof.lean", role="analysis")
    tasks = TaskService(ws)
    audit_calls: list[str] = []

    class _FakeWritingAdapter:
        sha256 = None

        def audit(self, w, pid):
            audit_calls.append(pid)
            return {"ok": True}

    monkeypatch.setattr(writing_mod, "WritingAdapter", _FakeWritingAdapter)
    t_aud = tasks.create(proj["id"], operation="audit", mode="connected", instructions="Audit")
    claimed = tasks.claim(t_aud["id"])
    orig_check_inputs = TaskService.check_inputs

    def _cancel_mid_check(self_ts, t_arg):
        orig_check_inputs(self_ts, t_arg)
        if t_arg["id"] == claimed["id"]:
            with ws.db(write=True) as db:
                cur = self_ts.get(claimed["id"], db)
                cur["status"] = "cancelled"
                self_ts._save(db, cur)

    monkeypatch.setattr(TaskService, "check_inputs", _cancel_mid_check)
    res_can = tasks.execute_claimed(claimed)
    assert res_can["status"] == "cancelled"
    assert not audit_calls
    monkeypatch.undo()

    # 2 & 3. Reject symbolic baseline_commit ('HEAD', branch) AND detect staged protected edits when both before_snapshot + baseline_commit are passed
    g_ws = tmp_path / "gate39_symref_and_index"
    (g_ws / "src").mkdir(parents=True)
    (g_ws / ".research").mkdir(parents=True)
    (g_ws / ".research" / "design_brief.md").write_text("orig\n", encoding="utf-8")
    (g_ws / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", str(g_ws)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(g_ws), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(g_ws), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(g_ws), "add", "."], check=True)
    subprocess.run(["git", "-C", str(g_ws), "commit", "-m", "init"], check=True, capture_output=True)
    base_oid = subprocess.run(
        ["git", "-C", str(g_ws), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    snap = capture_tree_snapshot(g_ws)

    # Moving symbolic ref rejected
    sym_rep = verify_delegate_scope(
        g_ws, allowed_paths=["src/"], baseline_commit="HEAD", compile_python=False
    )
    assert sym_rep["ok"] is False
    assert "full commit SHA OID" in (sym_rep["inventory_error"] or "")

    # Stage protected edit in index, restore working tree bytes to match snapshot while HEAD == base_oid
    (g_ws / ".research" / "design_brief.md").write_text("staged_tamper\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(g_ws), "add", ".research/design_brief.md"], check=True)
    (g_ws / ".research" / "design_brief.md").write_text("orig\n", encoding="utf-8")
    staged_rep = verify_delegate_scope(
        g_ws,
        allowed_paths=["src/"],
        before_snapshot=snap,
        baseline_commit=base_oid,
        compile_python=False,
    )
    assert staged_rep["ok"] is False
    assert ".research/design_brief.md" in staged_rep["protected_violations"]

    # 4. In-progress 'started' receipt with a pending future output does not block another confirmatory run
    st_ws = tmp_path / "gate39_started_peer"
    (st_ws / ".research" / "runs").mkdir(parents=True)
    (st_ws / "inputs").mkdir()
    (st_ws / "inputs" / "in.csv").write_text("x\n1\n", encoding="utf-8")
    (st_ws / "outputs").mkdir()
    (st_ws / "outputs" / "done.csv").write_text("y\n1\n", encoding="utf-8")
    (st_ws / ".research" / "design_brief.md").write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n**Sharpened RQ**: Estimate X.\n**Falsification condition**: Stop.\n\n"
        "## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nOLS.\n",
        encoding="utf-8",
    )
    r_started = record_run_receipt(
        st_ws,
        run_id="r-inprogress-1",
        command_or_procedure="python run.py",
        archetype="empirical",
        classification="confirmatory",
        primary_endpoint="AUC",
        status="started",
        inputs=[{"path": "inputs/in.csv"}],
        outputs=[{"path": "outputs/future.csv"}],
        controls={"control_role": "primary", "outcome_polarity": "supporting"},
    )
    assert r_started["receipt"]["execution"]["status"] == "started"
    r_peer_conf = record_run_receipt(
        st_ws,
        run_id="r-conf-2",
        command_or_procedure="python run.py",
        archetype="empirical",
        classification="confirmatory",
        primary_endpoint="AUC",
        status="completed",
        inputs=[{"path": "inputs/in.csv"}],
        outputs=[{"path": "outputs/done.csv"}],
        controls={"control_role": "primary", "outcome_polarity": "supporting"},
    )
    assert r_peer_conf["receipt"]["design_revision"]["classification"] == "confirmatory"


def test_gate40_remediations(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Gate 40 fixes: snapshot-only verify_delegate_scope still inspects Git staged index, annotated tag OIDs are rejected as baseline_commit, claim schema errors never leak manuscript prose, and directories are rejected even for pending started receipt outputs."""
    # 1 & 3. Snapshot-only verification catches staged index edits AND annotated tag OIDs are rejected
    g_ws = tmp_path / "gate40_snap_staged_and_tag"
    (g_ws / "src").mkdir(parents=True)
    (g_ws / ".research").mkdir(parents=True)
    (g_ws / ".research" / "design_brief.md").write_text("orig\n", encoding="utf-8")
    (g_ws / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", str(g_ws)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(g_ws), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(g_ws), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(g_ws), "add", "."], check=True)
    subprocess.run(["git", "-C", str(g_ws), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(g_ws), "tag", "-a", "v-tag", "-m", "annotated"], check=True)
    tag_oid = subprocess.run(
        ["git", "-C", str(g_ws), "rev-parse", "v-tag"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    snap = capture_tree_snapshot(g_ws)

    # Snapshot-only (no baseline_commit) still detects staged edit whose working-tree bytes match snapshot
    (g_ws / ".research" / "design_brief.md").write_text("staged_tamper\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(g_ws), "add", ".research/design_brief.md"], check=True)
    (g_ws / ".research" / "design_brief.md").write_text("orig\n", encoding="utf-8")
    snap_staged_rep = verify_delegate_scope(
        g_ws, allowed_paths=["src/"], before_snapshot=snap, compile_python=False
    )
    assert snap_staged_rep["ok"] is False
    assert ".research/design_brief.md" in snap_staged_rep["protected_violations"]

    # Annotated tag OID rejected cleanly by _git_committed_diff_entries
    tag_rep = verify_delegate_scope(
        g_ws, allowed_paths=["src/"], baseline_commit=tag_oid, compile_python=False
    )
    assert tag_rep["ok"] is False
    assert "not 'tag'" in (tag_rep["inventory_error"] or "")

    # 2. Claim schema diagnostics never leak manuscript sentence prose
    secret_prose = "CONFIDENTIAL_MANUSCRIPT_FINDING_991122"
    leak_claims = tmp_path / "gate40_claims_leak.yml"
    leak_claims.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C_LEAK",
                        "text": secret_prose,
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    claim_errs = validate_claims_file(leak_claims, strict=True)
    assert claim_errs
    assert all(secret_prose not in msg for msg in claim_errs)
    assert cli_check_claims(["--strict", str(leak_claims)]) == 1
    assert secret_prose not in capsys.readouterr().err

    # 4. Existing directory is rejected as receipt output even on status='started' and in verify_run_receipts
    dir_ws = tmp_path / "gate40_dir_output"
    (dir_ws / ".research" / "runs").mkdir(parents=True)
    (dir_ws / "inputs").mkdir()
    (dir_ws / "inputs" / "in.csv").write_bytes(b"x\n1\n")
    (dir_ws / "src").mkdir()
    with pytest.raises(ValueError, match="not a directory"):
        record_run_receipt(
            dir_ws,
            run_id="r-dir-start",
            command_or_procedure="python run.py",
            archetype="empirical",
            status="started",
            inputs=[{"path": "inputs/in.csv"}],
            outputs=[{"path": "src"}],
            controls={"control_role": "primary", "outcome_polarity": "supporting"},
        )
    raw_dir_rec = dir_ws / ".research" / "runs" / "r-dir-raw.json"
    raw_dir_rec.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "r-dir-raw",
                "archetype": "empirical",
                "design_revision": {"plan_version": 1, "classification": "exploratory"},
                "execution": {"status": "started", "command_or_procedure": "python run.py"},
                "inputs": [{"path": "inputs/in.csv", "sha256": _sha256_text("x\n1\n")}],
                "controls": {"control_role": "primary", "outcome_polarity": "supporting"},
                "outputs": [{"path": "src"}],
                "recorded_at": "2026-11-29T00:00:00Z",
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    rep_dir = verify_run_receipts(dir_ws, strict=True)
    assert rep_dir["ok"] is False
    assert "r-dir-raw" in rep_dir["failed_run_ids"]
    assert any("must name a file, not a directory" in e for e in rep_dir["errors"])


def test_gate41_remediations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Gate 41 fixes: snapshot-only verify_delegate_scope catches ' M' working-tree HEAD mismatch, git rev-parse failure on a Git checkout fails closed, and receipt schema errors in strict claims validation do not leak private prose."""
    # 1. Snapshot-only catches working-tree restored to snapshot when HEAD committed a protected change (' M')
    wt_ws = tmp_path / "gate41_head_diff"
    (wt_ws / "src").mkdir(parents=True)
    (wt_ws / ".research").mkdir(parents=True)
    (wt_ws / ".research" / "design_brief.md").write_text("orig\n", encoding="utf-8")
    (wt_ws / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", str(wt_ws)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(wt_ws), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(wt_ws), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(wt_ws), "add", "."], check=True)
    subprocess.run(["git", "-C", str(wt_ws), "commit", "-m", "init"], check=True, capture_output=True)
    snap = capture_tree_snapshot(wt_ws)
    (wt_ws / ".research" / "design_brief.md").write_text("committed_tamper\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(wt_ws), "add", ".research/design_brief.md"], check=True)
    subprocess.run(["git", "-C", str(wt_ws), "commit", "-m", "tamper"], check=True, capture_output=True)
    (wt_ws / ".research" / "design_brief.md").write_text("orig\n", encoding="utf-8")
    wt_rep = verify_delegate_scope(
        wt_ws, allowed_paths=["src/"], before_snapshot=snap, compile_python=False
    )
    assert wt_rep["ok"] is False
    assert ".research/design_brief.md" in wt_rep["protected_violations"]

    # 2. Failed git rev-parse on an existing Git checkout (e.g. dubious ownership / permissions) fails closed
    orig_sub = subprocess.run

    def _fail_toplevel(cmd, *args, **kwargs):
        cmd_s = [str(c) for c in cmd]
        if "rev-parse" in cmd_s and "--show-toplevel" in cmd_s:
            return SimpleNamespace(
                returncode=128, stdout="", stderr="fatal: detected dubious ownership in repository"
            )
        return orig_sub(cmd, *args, **kwargs)

    monkeypatch.setattr("subprocess.run", _fail_toplevel)
    own_rep = verify_delegate_scope(
        wt_ws, allowed_paths=["src/"], before_snapshot=snap, compile_python=False
    )
    monkeypatch.undo()
    assert own_rep["ok"] is False
    assert "git index inspection failed" in (own_rep["inventory_error"] or "")

    # 3. Receipt schema errors inside strict validate_claims_file never leak private prose
    rec_ws = tmp_path / "gate41_receipt_leak"
    (rec_ws / ".research" / "runs").mkdir(parents=True)
    (rec_ws / ".paper").mkdir(parents=True)
    (rec_ws / "outputs").mkdir()
    out_csv = rec_ws / "outputs" / "m.csv"
    out_csv.write_bytes(b"a\n1\n")
    (rec_ws / ".research" / "design_brief.md").write_text(
        "---\nstatus: draft\n---\n\n## 1. Question\n**Sharpened RQ**: Q\n\n"
        "## 3. Identifiability\nS\n\n## 4. Validation plan\nOLS\n",
        encoding="utf-8",
    )
    secret_metric = "PRIVATE_UNPUBLISHED_PROSE_778899"
    (rec_ws / ".research" / "runs" / "R_BAD_TYPE.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "R_BAD_TYPE",
                "archetype": "empirical",
                "design_revision": {"plan_version": 1, "classification": "exploratory"},
                "execution": {"status": "completed", "command_or_procedure": "python run.py"},
                "inputs": [],
                "controls": {},
                "outputs": [
                    {
                        "path": "outputs/m.csv",
                        "sha256": _sha256_text("a\n1\n"),
                        "metric_summary": [secret_metric],
                    }
                ],
                "recorded_at": "2026-11-29T00:00:00Z",
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    c_path = rec_ws / ".paper" / "claims.yml"
    c_path.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Claim 1",
                        "evidence_type": "run_receipt",
                        "execution_status": "completed",
                        "scientific_outcome": "supporting",
                        "evidence_artifacts": [".research/runs/R_BAD_TYPE.json"],
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    errs = validate_claims_file(c_path, evidence_root=rec_ws, strict=True)
    assert errs
    assert all(secret_metric not in msg for msg in errs)
    assert cli_check_claims(["--evidence-root", str(rec_ws), "--strict", str(c_path)]) == 1
    assert secret_metric not in capsys.readouterr().err


def test_gate42_remediations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Gate 42 fixes: snapshot-only verify_delegate_scope fails closed on active Git repos when baseline_commit is omitted, broken enclosing Git ancestor metadata fails closed even in a subdirectory, context_audit --strict does not leak private receipt fields, and malformed execution.status is sanitized in validate_claims_file."""
    # 1. Committed & reverted protected edit on a clean Git checkout fails snapshot-only verification (requires baseline_commit)
    hist_ws = tmp_path / "gate42_hist_revert"
    (hist_ws / "src").mkdir(parents=True)
    (hist_ws / ".research").mkdir(parents=True)
    (hist_ws / ".research" / "design_brief.md").write_text("orig\n", encoding="utf-8")
    (hist_ws / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", str(hist_ws)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(hist_ws), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(hist_ws), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(hist_ws), "add", "."], check=True)
    subprocess.run(["git", "-C", str(hist_ws), "commit", "-m", "init"], check=True, capture_output=True)
    snap = capture_tree_snapshot(hist_ws)
    (hist_ws / ".research" / "design_brief.md").write_text("tamper\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(hist_ws), "add", ".research/design_brief.md"], check=True)
    subprocess.run(["git", "-C", str(hist_ws), "commit", "-m", "tamper"], check=True, capture_output=True)
    (hist_ws / ".research" / "design_brief.md").write_text("orig\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(hist_ws), "add", ".research/design_brief.md"], check=True)
    subprocess.run(["git", "-C", str(hist_ws), "commit", "-m", "revert"], check=True, capture_output=True)
    snap_only_hist = verify_delegate_scope(
        hist_ws, allowed_paths=["src/"], before_snapshot=snap, compile_python=False
    )
    assert snap_only_hist["ok"] is False
    assert "baseline_commit" in (snap_only_hist["inventory_error"] or "")

    # 2. Subdirectory under broken ancestor .git (e.g. missing worktree metadata) fails closed even if stderr says 'fatal: not a git repository: ...'
    sub_brk = hist_ws / "nested_proj"
    (sub_brk / "src").mkdir(parents=True)
    (sub_brk / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    sub_snap = capture_tree_snapshot(sub_brk)
    orig_sub = subprocess.run

    def _broken_worktree_git(cmd, *args, **kwargs):
        cmd_s = [str(c) for c in cmd]
        if "rev-parse" in cmd_s and "--show-toplevel" in cmd_s:
            return SimpleNamespace(
                returncode=128,
                stdout="",
                stderr="fatal: not a git repository: C:/missing/.git/worktrees/sub",
            )
        return orig_sub(cmd, *args, **kwargs)

    monkeypatch.setattr("subprocess.run", _broken_worktree_git)
    sub_rep = verify_delegate_scope(
        sub_brk, allowed_paths=["src/"], before_snapshot=sub_snap, compile_python=False
    )
    monkeypatch.undo()
    assert sub_rep["ok"] is False
    assert "git index inspection failed" in (sub_rep["inventory_error"] or "")

    # 3 & 4. context_audit --strict and validate_claims_file never leak private text from malformed receipt schema or execution.status
    leak_ws = tmp_path / "gate42_receipt_audit_status_leak"
    (leak_ws / ".research" / "runs").mkdir(parents=True)
    (leak_ws / ".paper").mkdir(parents=True)
    (leak_ws / "outputs").mkdir()
    (leak_ws / "outputs" / "m.csv").write_bytes(b"a\n1\n")
    (leak_ws / ".research" / "project_manifest.yml").write_text("project_name: Leak\n", encoding="utf-8")
    (leak_ws / ".research" / "design_brief.md").write_text(
        "---\nstatus: draft\n---\n\n## 1. Question\n**Sharpened RQ**: Q\n\n"
        "## 3. Identifiability\nS\n\n## 4. Validation plan\nOLS\n",
        encoding="utf-8",
    )
    (leak_ws / ".research" / "experiment_matrix.yml").write_text("experiments: []\n", encoding="utf-8")
    (leak_ws / ".research" / "data_dictionary.yml").write_text("datasets: []\n", encoding="utf-8")
    (leak_ws / ".research" / "run_log.md").write_text("# Log\n", encoding="utf-8")
    secret_metric = "SECRET_METRIC_PROSE_445566"
    secret_status = "SECRET_STATUS_PROSE_778899"
    secret_brief_ref = "SECRET_BRIEF_LINE1\nSECRET_BRIEF_LINE2"
    (leak_ws / ".research" / "runs" / "R_LEAK.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "R_LEAK",
                "archetype": "empirical",
                "design_revision": {
                    "plan_version": 1,
                    "classification": "exploratory",
                    "brief_path": secret_brief_ref,
                },
                "execution": {"status": secret_status, "command_or_procedure": "python run.py"},
                "inputs": [],
                "controls": {},
                "outputs": [
                    {
                        "path": "outputs/m.csv",
                        "sha256": _sha256_text("a\n1\n"),
                        "metric_summary": [secret_metric],
                    }
                ],
                "recorded_at": "2026-11-29T00:00:00Z",
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    capsys.readouterr()
    assert context_audit(SimpleNamespace(vault=str(leak_ws), strict=True, project_id=None, target_stage=None), None) == 1
    aud_out = capsys.readouterr().out
    assert secret_metric not in aud_out
    assert secret_status not in aud_out
    assert "SECRET_BRIEF_LINE1" not in aud_out

    c_path = leak_ws / ".paper" / "claims.yml"
    c_path.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C1",
                        "text": "Claim 1",
                        "evidence_type": "run_receipt",
                        "execution_status": "completed",
                        "scientific_outcome": "supporting",
                        "evidence_artifacts": [".research/runs/R_LEAK.json"],
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assert cli_check_claims(["--evidence-root", str(leak_ws), "--strict", str(c_path)]) == 1
    claim_err_text = capsys.readouterr().err
    assert secret_metric not in claim_err_text
    assert secret_status not in claim_err_text
    assert "SECRET_BRIEF_LINE1" not in claim_err_text


def test_gate43_remediations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Gate 43 fixes: snapshot-only verify_delegate_scope catches deleted .git directory, mismatched run_id/project_id in _load_run_receipts_with_digests do not leak prose, context record-run sanitizes schema errors, and context_audit --strict catches unreadable design_brief.md without aborting."""
    import shutil
    from research_hub.context_cli import context_record_run

    # 1. Deleting .git between capture_tree_snapshot and verify_delegate_scope fails via protected_violations
    git_rm_ws = tmp_path / "gate43_deleted_git"
    (git_rm_ws / "src").mkdir(parents=True)
    (git_rm_ws / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", str(git_rm_ws)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(git_rm_ws), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(git_rm_ws), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(git_rm_ws), "add", "."], check=True)
    subprocess.run(["git", "-C", str(git_rm_ws), "commit", "-m", "init"], check=True, capture_output=True)
    snap_before = capture_tree_snapshot(git_rm_ws)
    assert "/__root_vcs__" in snap_before
    (git_rm_ws / ".git").rename(tmp_path / "gate43_moved_git")
    del_rep = verify_delegate_scope(
        git_rm_ws, allowed_paths=["src/"], before_snapshot=snap_before, compile_python=False
    )
    assert del_rep["ok"] is False
    assert ".git" in del_rep["protected_violations"]

    # 2 & 4. Mismatched run_id/project_id never leak prose AND unreadable design_brief.md does not abort context_audit --strict
    aud_ws = tmp_path / "gate43_audit_unr_brief_and_corrupt_ids"
    (aud_ws / ".research" / "runs").mkdir(parents=True)
    (aud_ws / ".paper").mkdir(parents=True)
    (aud_ws / "outputs").mkdir()
    (aud_ws / "outputs" / "m.csv").write_bytes(b"a\n1\n")
    brief_aud = aud_ws / ".research" / "design_brief.md"
    brief_aud.write_text("# Brief\n", encoding="utf-8")
    secret_rid_prose = "PRIVATE_RUN_ID_PROSE_112233"
    secret_pid_prose = "PRIVATE_PID_PROSE_445566"
    (aud_ws / ".research" / "runs" / "R_BAD_RID.json").write_text(
        json.dumps({"run_id": secret_rid_prose, "project_id": None}), encoding="utf-8"
    )
    (aud_ws / ".research" / "runs" / "R_BAD_PID.json").write_text(
        json.dumps({"run_id": "R_BAD_PID", "project_id": secret_pid_prose}), encoding="utf-8"
    )
    orig_read_bytes = Path.read_bytes
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda self: (_ for _ in ()).throw(PermissionError("locked brief"))
        if Path(self).resolve() == brief_aud.resolve()
        else orig_read_bytes(self),
    )
    capsys.readouterr()
    assert (
        context_audit(
            SimpleNamespace(vault=str(aud_ws), strict=True, project_id=None, target_stage=None),
            None,
        )
        == 1
    )
    aud_out = capsys.readouterr().out
    assert "design_brief.md is unreadable or invalid (PermissionError)" in aud_out
    assert secret_rid_prose not in aud_out
    assert secret_pid_prose not in aud_out
    monkeypatch.undo()

    c_file = aud_ws / ".paper" / "claims.yml"
    c_file.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C_IDS",
                        "text": "Claim",
                        "evidence_type": "run_receipt",
                        "execution_status": "completed",
                        "scientific_outcome": "supporting",
                        "evidence_artifacts": [".research/runs/R_BAD_RID.json", ".research/runs/R_BAD_PID.json"],
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assert cli_check_claims(["--evidence-root", str(aud_ws), "--strict", str(c_file)]) == 1
    err_txt = capsys.readouterr().err
    assert secret_rid_prose not in err_txt
    assert secret_pid_prose not in err_txt

    # 3. context record-run sanitizes schema errors (no rejected value prose in JSON error output)
    rec_cli_ws = tmp_path / "gate43_record_run_leak"
    (rec_cli_ws / ".research" / "runs").mkdir(parents=True)
    (rec_cli_ws / "outputs").mkdir()
    (rec_cli_ws / "outputs" / "o.csv").write_bytes(b"k\n1\n")
    secret_summary_val = "SECRET_OUTPUT_SUMMARY_PROSE_889900"
    rec_args = SimpleNamespace(
        vault=str(rec_cli_ws),
        run_id="r-schema-leak",
        command_text="python run.py",
        archetype="empirical",
        project_id=None,
        contribution_type=None,
        status="completed",
        classification="exploratory",
        primary_endpoint=None,
        deviation_reason=None,
        seed=None,
        n_repeats=None,
        delegate_model=None,
        experimental_model=None,
        prompt_sha256=None,
        environment_lock_sha256=None,
        script_path=None,
        inputs_json="[]",
        outputs_json=json.dumps([{"path": "outputs/o.csv", "metric_summary": [secret_summary_val]}]),
        controls_json="{}",
        notes=None,
    )
    capsys.readouterr()
    assert context_record_run(rec_args, None) == 1
    rec_out = capsys.readouterr().out
    assert secret_summary_val not in rec_out


def test_gate44_remediations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Gate 44 fixes: collision-free VCS markers detect root/enclosing .git removal even with a file named __git_present__, reserved _corrupt/internal keys and short mismatched project_id/brief_path do not leak in diagnostics, and PermissionError while hashing receipt artifacts does not abort context_audit --strict."""
    from research_hub.context_cli import context_record_run

    # 1. Root file named '__git_present__' does not mask .git removal
    coll_ws = tmp_path / "gate44_git_present_collision"
    (coll_ws / "src").mkdir(parents=True)
    (coll_ws / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    (coll_ws / "__git_present__").write_text("decoy\n", encoding="utf-8")
    subprocess.run(["git", "init", str(coll_ws)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(coll_ws), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(coll_ws), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(coll_ws), "add", "."], check=True)
    subprocess.run(["git", "-C", str(coll_ws), "commit", "-m", "init"], check=True, capture_output=True)
    snap_coll = capture_tree_snapshot(coll_ws)
    assert "/__root_vcs__" in snap_coll
    assert coll_ws / "__git_present__"
    (coll_ws / ".git").rename(tmp_path / "gate44_moved_coll_git")
    coll_rep = verify_delegate_scope(
        coll_ws, allowed_paths=["src/"], before_snapshot=snap_coll, compile_python=False
    )
    assert coll_rep["ok"] is False
    assert ".git" in coll_rep["protected_violations"]

    # 2. Subdirectory loses enclosing Git repository undetected -> now caught via /__enclosing_vcs__
    enc_root = tmp_path / "gate44_enclosing_repo"
    sub_proj = enc_root / "nested_proj"
    (sub_proj / "src").mkdir(parents=True)
    (sub_proj / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", str(enc_root)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(enc_root), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(enc_root), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(enc_root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(enc_root), "commit", "-m", "init"], check=True, capture_output=True)
    enc_snap = capture_tree_snapshot(sub_proj)
    assert "/__enclosing_vcs__" in enc_snap
    (enc_root / ".git").rename(tmp_path / "gate44_moved_enc_git")
    enc_rep = verify_delegate_scope(
        sub_proj, allowed_paths=["src/"], before_snapshot=enc_snap, compile_python=False
    )
    assert enc_rep["ok"] is False
    assert ".git" in enc_rep["protected_violations"]
    assert enc_rep["inventory_error"] is not None

    # 3 & 4 & 5. Reserved '_corrupt' key, short mismatched project_id/brief_path, and unreadable receipt artifacts
    aud_ws = tmp_path / "gate44_receipt_security_and_unreadable"
    (aud_ws / ".research" / "runs").mkdir(parents=True)
    (aud_ws / ".paper").mkdir(parents=True)
    (aud_ws / "outputs").mkdir()
    locked_csv = aud_ws / "outputs" / "locked.csv"
    locked_csv.write_bytes(b"a\n1\n")
    ok_csv = aud_ws / "outputs" / "ok.csv"
    ok_csv.write_bytes(b"a\n2\n")
    ok_sha = _sha256_text("a\n2\n")
    locked_sha = _sha256_text("a\n1\n")
    (aud_ws / ".research" / "project_manifest.yml").write_text("project_name: Gate44\n", encoding="utf-8")
    (aud_ws / ".research" / "design_brief.md").write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Question\n**Sharpened RQ**: Q\n"
        "**Falsification condition**: N/A falsify condition\n\n## 3. Identifiability\nS\n\n## 4. Validation plan\nOLS\n",
        encoding="utf-8",
    )
    (aud_ws / ".research" / "experiment_matrix.yml").write_text("experiments: []\n", encoding="utf-8")
    (aud_ws / ".research" / "data_dictionary.yml").write_text("datasets: []\n", encoding="utf-8")
    (aud_ws / ".research" / "run_log.md").write_text("# Log\n", encoding="utf-8")

    secret_corrupt_text = "SECRET_CORRUPT_TEXT_44"
    secret_corrupt_rid = "SECRET_RUN_ID_44"
    (aud_ws / ".research" / "runs" / "R_CRAFTED_CORRUPT.json").write_text(
        json.dumps(
            {
                "run_id": secret_corrupt_rid,
                "_corrupt": secret_corrupt_text,
                "project_id": None,
            }
        ),
        encoding="utf-8",
    )
    secret_short_pid = "SECRET_SHORT_PID_123"
    secret_short_brief = "SECRET_SHORT_BRIEF_456"
    (aud_ws / ".research" / "runs" / "R_SHORT_PID.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "R_SHORT_PID",
                "project_id": secret_short_pid,
                "archetype": "empirical",
                "design_revision": {
                    "plan_version": 1,
                    "classification": "exploratory",
                    "brief_path": secret_short_brief,
                },
                "execution": {"status": "started", "command_or_procedure": "python run.py"},
                "inputs": [],
                "controls": {},
                "outputs": [],
                "recorded_at": "2026-11-28T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    (aud_ws / ".research" / "runs" / "R1_UNREADABLE.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "R1_UNREADABLE",
                "project_id": None,
                "archetype": "empirical",
                "design_revision": {
                    "plan_version": 1,
                    "classification": "exploratory",
                    "brief_path": ".research/design_brief.md",
                },
                "execution": {"status": "completed", "command_or_procedure": "python run.py"},
                "inputs": [],
                "controls": {},
                "outputs": [{"path": "outputs/locked.csv", "sha256": locked_sha}],
                "recorded_at": "2026-11-28T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    (aud_ws / ".research" / "runs" / "R2_BRIEF_LEAK.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "R2_BRIEF_LEAK",
                "project_id": None,
                "archetype": "empirical",
                "design_revision": {
                    "plan_version": 1,
                    "classification": "exploratory",
                    "brief_path": secret_short_brief,
                },
                "execution": {"status": "completed", "command_or_procedure": "python run.py"},
                "inputs": [],
                "controls": {},
                "outputs": [{"path": "outputs/ok.csv", "sha256": ok_sha}],
                "recorded_at": "2026-11-28T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    c44 = aud_ws / ".paper" / "claims.yml"
    c44.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C44",
                        "text": "Claim",
                        "evidence_type": "run_receipt",
                        "execution_status": "completed",
                        "scientific_outcome": "supporting",
                        "evidence_artifacts": [
                            ".research/runs/R_CRAFTED_CORRUPT.json",
                            ".research/runs/R2_BRIEF_LEAK.json",
                        ],
                        "status": "supported",
                    },
                    {
                        "id": "C44_NO_EVIDENCE",
                        "text": "Unsupported without artifacts",
                        "status": "supported",
                    },
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    # 3 & 5: context_audit --strict handles PermissionError on locked.csv without skipping R2_BRIEF_LEAK or claims.yml, and leaks zero secrets
    orig_open = Path.open

    def _deny_locked_open(self, *args, **kwargs):
        if Path(self).resolve() == locked_csv.resolve():
            raise PermissionError("locked output")
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _deny_locked_open)
    capsys.readouterr()
    assert (
        context_audit(
            SimpleNamespace(vault=str(aud_ws), strict=True, project_id=None, target_stage=None),
            None,
        )
        == 1
    )
    aud44 = capsys.readouterr().out
    assert secret_corrupt_text not in aud44
    assert secret_corrupt_rid not in aud44
    assert secret_short_pid not in aud44
    assert secret_short_brief not in aud44
    assert "R1_UNREADABLE" in aud44
    assert "PermissionError" in aud44
    assert "R2_BRIEF_LEAK" in aud44
    assert "must carry verifiable evidence_artifacts" in aud44
    monkeypatch.undo()

    # 3: cli_check_claims --strict never leaks _corrupt, run_id, or short brief_path
    capsys.readouterr()
    assert cli_check_claims(["--evidence-root", str(aud_ws), "--strict", str(c44)]) == 1
    err44 = capsys.readouterr().err
    assert secret_corrupt_text not in err44
    assert secret_corrupt_rid not in err44
    assert secret_short_brief not in err44

    # 4: context_record_run never echoes short mismatched project_id from existing receipt
    capsys.readouterr()
    rc_pid = context_record_run(
        SimpleNamespace(
            vault=str(aud_ws),
            run_id="R_SHORT_PID",
            command_text="python run.py",
            archetype="empirical",
            project_id=None,
            contribution_type=None,
            status="completed",
            classification="exploratory",
            primary_endpoint=None,
            deviation_reason=None,
            seed=None,
            n_repeats=None,
            delegate_model=None,
            experimental_model=None,
            prompt_sha256=None,
            environment_lock_sha256=None,
            script_path=None,
            inputs_json="[]",
            outputs_json=json.dumps([{"path": "outputs/ok.csv"}]),
            controls_json="{}",
            notes=None,
        ),
        None,
    )
    rec44 = capsys.readouterr().out
    assert rc_pid == 1
    assert secret_short_pid not in rec44


def test_gate45_remediations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Gate 45 fixes: unreadable or regular-file .research/runs fails closed, record_run_receipt refuses to finalize existing receipts with reserved _corrupt/_* keys, malformed outputs[].path in receipts is redacted in strict claims check, lstat error on design_brief.md stays per-receipt without wiping the ledger, R..01 run_id is rejected and never counted completed, and ancestor .git pointer file retargeting is detected."""
    from research_hub.context_cli import context_record_run

    # 1. Unreadable runs directory and regular-file .research/runs fail closed
    unr_runs_ws = tmp_path / "gate45_unreadable_runs"
    (unr_runs_ws / ".research" / "runs").mkdir(parents=True)
    orig_scandir = os.scandir

    def _deny_runs_scandir(path=".", *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and Path(path).resolve() == (unr_runs_ws / ".research" / "runs").resolve():
            raise PermissionError("runs dir unreadable")
        return orig_scandir(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", _deny_runs_scandir)
    rep_unr = verify_run_receipts(unr_runs_ws, strict=True)
    monkeypatch.undo()
    assert rep_unr["ok"] is False
    assert rep_unr["trial_ledger"]["corrupt_receipts"] == 1

    file_runs_ws = tmp_path / "gate45_file_runs"
    (file_runs_ws / ".research").mkdir(parents=True)
    (file_runs_ws / ".research" / "runs").write_text("not a dir\n", encoding="utf-8")
    rep_file = verify_run_receipts(file_runs_ws, strict=True)
    assert rep_file["ok"] is False
    assert rep_file["trial_ledger"]["corrupt_receipts"] == 1

    # 2. record_run_receipt refuses to finalize an existing started receipt that carries _corrupt
    res_ws = tmp_path / "gate45_reserved_key_finalize"
    (res_ws / ".research" / "runs").mkdir(parents=True)
    (res_ws / "outputs").mkdir()
    (res_ws / "outputs" / "o.csv").write_bytes(b"k\n1\n")
    (res_ws / ".research" / "runs" / "R_RESERVED.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "R_RESERVED",
                "project_id": None,
                "archetype": "empirical",
                "design_revision": {"plan_version": 1, "classification": "exploratory"},
                "execution": {"status": "started", "command_or_procedure": "python run.py"},
                "inputs": [],
                "controls": {},
                "outputs": [],
                "recorded_at": "2026-11-28T00:00:00Z",
                "_corrupt": "injected",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="reserved internal field"):
        record_run_receipt(
            res_ws,
            run_id="R_RESERVED",
            command_or_procedure="python run.py",
            status="completed",
            outputs=[{"path": "outputs/o.csv"}],
        )

    # 3 & 4 & 5. Redacted receipt output paths, lstat PermissionError on design_brief.md preserves ledger + audit, and R..01 run_id is marked corrupt & never counted completed
    aud45 = tmp_path / "gate45_audit_resilience"
    (aud45 / ".research" / "runs").mkdir(parents=True)
    (aud45 / ".paper").mkdir(parents=True)
    (aud45 / "outputs").mkdir()
    (aud45 / "outputs" / "ok.csv").write_bytes(b"a\n1\n")
    ok_sha = _sha256_text("a\n1\n")
    (aud45 / ".research" / "project_manifest.yml").write_text("project_name: Gate45\n", encoding="utf-8")
    brief45 = aud45 / ".research" / "design_brief.md"
    brief45.write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Question\n**Sharpened RQ**: Q\n"
        "**Falsification condition**: N/A falsify condition\n\n## 3. Identifiability\nS\n\n## 4. Validation plan\nOLS\n",
        encoding="utf-8",
    )
    (aud45 / ".research" / "experiment_matrix.yml").write_text(
        "experiments:\n  - id: R..01\n    status: complete\n", encoding="utf-8"
    )
    (aud45 / ".research" / "data_dictionary.yml").write_text("datasets: []\n", encoding="utf-8")
    (aud45 / ".research" / "run_log.md").write_text("# Log\n", encoding="utf-8")

    secret_trailing_out = "outputs/SECRET_TRAILING_PATH_45/"
    (aud45 / ".research" / "runs" / "R_GOOD_BRIEF.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "R_GOOD_BRIEF",
                "project_id": None,
                "archetype": "empirical",
                "design_revision": {"plan_version": 1, "classification": "exploratory"},
                "execution": {"status": "completed", "command_or_procedure": "python run.py"},
                "inputs": [],
                "controls": {},
                "outputs": [{"path": "outputs/ok.csv", "sha256": ok_sha}],
                "recorded_at": "2026-11-28T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    (aud45 / ".research" / "runs" / "R_BAD_OUT_PATH.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "R_BAD_OUT_PATH",
                "project_id": None,
                "archetype": "empirical",
                "design_revision": {"plan_version": 1, "classification": "exploratory"},
                "execution": {"status": "completed", "command_or_procedure": "python run.py"},
                "inputs": [],
                "controls": {},
                "outputs": [{"path": secret_trailing_out, "sha256": ok_sha}],
                "recorded_at": "2026-11-28T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    (aud45 / ".research" / "runs" / "R..01.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "R..01",
                "project_id": None,
                "archetype": "empirical",
                "design_revision": {"plan_version": 1, "classification": "exploratory"},
                "execution": {"status": "completed", "command_or_procedure": "python run.py"},
                "inputs": [],
                "controls": {},
                "outputs": [{"path": "outputs/ok.csv", "sha256": ok_sha}],
                "recorded_at": "2026-11-28T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    c45 = aud45 / ".paper" / "claims.yml"
    c45.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C45_OUT",
                        "text": "Claim",
                        "evidence_type": "run_receipt",
                        "execution_status": "completed",
                        "scientific_outcome": "supporting",
                        "evidence_artifacts": [".research/runs/R_BAD_OUT_PATH.json"],
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    capsys.readouterr()
    assert cli_check_claims(["--evidence-root", str(aud45), "--strict", str(c45)]) == 1
    assert secret_trailing_out not in capsys.readouterr().err

    # Deny lstat on design_brief.md: ledger still preserves receipts & warns on completed experiment R..01 lacking valid receipt
    orig_lstat = Path.lstat

    def _deny_brief_lstat(self, *args, **kwargs):
        if Path(self) == brief45:
            raise PermissionError("locked brief stat")
        return orig_lstat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", _deny_brief_lstat)
    capsys.readouterr()
    assert (
        context_audit(
            SimpleNamespace(vault=str(aud45), strict=True, project_id=None, target_stage=None),
            None,
        )
        == 1
    )
    aud45_out = capsys.readouterr().out
    monkeypatch.undo()
    assert "R_GOOD_BRIEF" in aud45_out
    assert "completed experiment_matrix row(s) lack portable run receipts: ['R..01']" in aud45_out

    # 6. Changing an ancestor .git worktree pointer file to another valid gitdir is detected
    wt_base = tmp_path / "gate45_worktree_base"
    wt_base.mkdir()
    subprocess.run(["git", "init", "--bare", str(wt_base / "repo1.git")], check=True, capture_output=True)
    subprocess.run(["git", "init", "--bare", str(wt_base / "repo2.git")], check=True, capture_output=True)
    sub_wt = wt_base / "proj_dir" / "sub_pkg"
    (sub_wt / "src").mkdir(parents=True)
    (sub_wt / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    (wt_base / "proj_dir" / ".git").write_text(f"gitdir: {(wt_base / 'repo1.git').as_posix()}\n", encoding="utf-8")
    wt_snap = capture_tree_snapshot(sub_wt)
    assert "/__enclosing_vcs__" in wt_snap
    (wt_base / "proj_dir" / ".git").write_text(f"gitdir: {(wt_base / 'repo2.git').as_posix()}\n", encoding="utf-8")
    wt_rep = verify_delegate_scope(
        sub_wt, allowed_paths=["src/"], before_snapshot=wt_snap, compile_python=False
    )
    assert wt_rep["ok"] is False
    assert ".git" in wt_rep["protected_violations"]


def test_gate46_remediations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Gate 46 fixes: denying os.scandir on .research/runs fails closed in verify_run_receipts and context_audit --strict, cli_check_claims --strict redacts malformed receipt inputs[].path, and verify_run_receipts/context_audit --strict never echo out-of-project or missing receipt input/output/script paths."""
    g46_ws = tmp_path / "gate46_ws"
    runs_a = g46_ws / ".research" / "projects" / "review-a" / "runs"
    runs_b = g46_ws / ".research" / "projects" / "secret-other-46"
    paper_a = g46_ws / ".research" / "projects" / "review-a" / ".paper"
    runs_a.mkdir(parents=True)
    runs_b.mkdir(parents=True)
    paper_a.mkdir(parents=True)
    (runs_b / "fixture.txt").write_bytes(b"b\n")
    other_sha = _sha256_text("b\n")
    (g46_ws / ".research" / "projects" / "review-a" / "project_manifest.yml").write_text(
        "project_name: ReviewA\n", encoding="utf-8"
    )
    (g46_ws / ".research" / "projects" / "review-a" / "design_brief.md").write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n## 1. Question\n**Sharpened RQ**: Q\n"
        "**Falsification condition**: N/A falsify condition\n\n## 3. Identifiability\nS\n\n## 4. Validation plan\nOLS\n",
        encoding="utf-8",
    )
    (g46_ws / ".research" / "projects" / "review-a" / "experiment_matrix.yml").write_text(
        "experiments: []\n", encoding="utf-8"
    )
    (g46_ws / ".research" / "projects" / "review-a" / "data_dictionary.yml").write_text(
        "datasets: []\n", encoding="utf-8"
    )
    (g46_ws / ".research" / "projects" / "review-a" / "run_log.md").write_text("# Log\n", encoding="utf-8")

    # 1. Denying os.scandir (not Path.glob) on .research/.../runs makes context_audit --strict and verify_run_receipts fail closed
    orig_scandir = os.scandir

    def _deny_scandir(path=".", *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and Path(path).resolve() == runs_a.resolve():
            raise PermissionError("scandir denied")
        return orig_scandir(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", _deny_scandir)
    rep_scan = verify_run_receipts(g46_ws, project_id="review-a", strict=True)
    assert rep_scan["ok"] is False
    assert rep_scan["trial_ledger"]["corrupt_receipts"] == 1
    capsys.readouterr()
    assert (
        context_audit(
            SimpleNamespace(vault=str(g46_ws), strict=True, project_id="review-a", target_stage=None),
            None,
        )
        == 1
    )
    scan_out = capsys.readouterr().out
    assert "__ledger__" in scan_out
    assert "PermissionError" in scan_out
    monkeypatch.undo()

    # 2 & 3. Malformed inputs[].path + out-of-project outputs[]/script_path + missing path never leak in cli_check_claims or context_audit --strict
    secret_in_trailing = "inputs/SECRET_INPUT_PATH_46/"
    secret_other_member = ".research/projects/secret-other-46/fixture.txt"
    secret_missing_out = "outputs/SECRET_MISSING_46.csv"
    (runs_a / "R46_PATHS.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "run_id": "R46_PATHS",
                "project_id": "review-a",
                "archetype": "empirical",
                "design_revision": {"plan_version": 1, "classification": "exploratory"},
                "execution": {
                    "status": "completed",
                    "command_or_procedure": "python run.py",
                    "script_path": secret_other_member,
                    "script_sha256": other_sha,
                },
                "inputs": [{"path": secret_in_trailing, "sha256": other_sha}],
                "outputs": [
                    {"path": secret_other_member, "sha256": other_sha},
                    {"path": secret_missing_out, "sha256": other_sha},
                ],
                "controls": {},
                "recorded_at": "2026-11-28T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    rep_p = verify_run_receipts(g46_ws, project_id="review-a", strict=True)
    assert rep_p["ok"] is False
    joined_p = "\n".join(rep_p["errors"])
    assert "secret-other-46" not in joined_p
    assert "SECRET_MISSING_46" not in joined_p
    assert "SECRET_INPUT_PATH_46" not in joined_p

    capsys.readouterr()
    assert (
        context_audit(
            SimpleNamespace(vault=str(g46_ws), strict=True, project_id="review-a", target_stage=None),
            None,
        )
        == 1
    )
    aud_p = capsys.readouterr().out
    assert "secret-other-46" not in aud_p
    assert "SECRET_MISSING_46" not in aud_p
    assert "SECRET_INPUT_PATH_46" not in aud_p

    c46 = paper_a / "claims.yml"
    c46.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C46",
                        "text": "Claim",
                        "evidence_type": "run_receipt",
                        "execution_status": "completed",
                        "scientific_outcome": "supporting",
                        "evidence_artifacts": [".research/projects/review-a/runs/R46_PATHS.json"],
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    capsys.readouterr()
    assert cli_check_claims(["--evidence-root", str(g46_ws), "--strict", str(c46)]) == 1
    err46 = capsys.readouterr().err
    assert "SECRET_INPUT_PATH_46" not in err46
    assert "secret-other-46" not in err46
    assert "SECRET_MISSING_46" not in err46


def test_gate47_remediations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gate 47 fixes: unreadable .research/runs via Path.stat PermissionError (even when Path.exists would return False on POSIX) fails closed instead of treating the ledger as empty, and case-variant/duplicate run receipt files (R.JSON vs R.json) fail closed across both verify_run_receipts and strict validate_claims_file."""
    import stat

    # 1. Stat PermissionError on .research/runs fails closed (never treated as missing/empty)
    g47_ws = tmp_path / "gate47_runs_stat_perm"
    runs_47 = g47_ws / ".research" / "runs"
    runs_47.mkdir(parents=True)
    orig_stat = Path.stat

    def _deny_runs_stat(self, *args, **kwargs):
        if self == runs_47:
            raise PermissionError("stat denied on runs")
        return orig_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", _deny_runs_stat)
    rep_stat = verify_run_receipts(g47_ws, strict=True)
    monkeypatch.undo()
    assert rep_stat["ok"] is False
    assert rep_stat["trial_ledger"]["corrupt_receipts"] == 1

    # 2. Case-variant extension R.JSON alongside R.json (simulated via scandir on Windows, native on POSIX) fails closed in both verify_run_receipts and strict validate_claims_file
    dup_ws = tmp_path / "gate47_dup_stem"
    (dup_ws / ".research" / "runs").mkdir(parents=True)
    (dup_ws / ".paper").mkdir(parents=True)
    (dup_ws / "outputs").mkdir()
    (dup_ws / "outputs" / "ok.csv").write_bytes(b"x\n1\n")
    ok_sha = _sha256_text("x\n1\n")
    good_doc = {
        "schema_version": "1.0",
        "run_id": "R",
        "project_id": None,
        "archetype": "empirical",
        "design_revision": {"plan_version": 1, "classification": "exploratory"},
        "execution": {"status": "completed", "command_or_procedure": "python run.py"},
        "inputs": [],
        "controls": {},
        "outputs": [{"path": "outputs/ok.csv", "sha256": ok_sha}],
        "recorded_at": "2026-11-28T00:00:00Z",
    }
    bad_upper_doc = {
        "schema_version": "1.0",
        "run_id": "R",
        "project_id": None,
        "archetype": "empirical",
        "design_revision": {"plan_version": 1, "classification": "exploratory"},
        "execution": {"status": "failed", "command_or_procedure": "python run.py"},
        "inputs": [],
        "controls": {},
        "outputs": [],
        "recorded_at": "2026-11-28T00:00:00Z",
    }
    (dup_ws / ".research" / "runs" / "R.json").write_text(json.dumps(good_doc), encoding="utf-8")

    fake_upper_path = dup_ws / ".research" / "runs" / "R.JSON"
    orig_scandir = os.scandir

    class _FakeScanCtx:
        def __init__(self, entries):
            self._entries = entries

        def __enter__(self):
            return iter(self._entries)

        def __exit__(self, *args):
            return False

    def _scandir_with_dup_case(path=".", *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and Path(path).resolve() == (dup_ws / ".research" / "runs").resolve():
            return _FakeScanCtx([SimpleNamespace(name="R.JSON"), SimpleNamespace(name="R.json")])
        return orig_scandir(path, *args, **kwargs)

    # Provide distinct content if R.JSON is accessed on case-insensitive Windows or validate R.JSON lowercase check
    claims_dup = dup_ws / ".paper" / "claims.yml"
    claims_dup.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C_DUP",
                        "text": "Claim",
                        "evidence_type": "run_receipt",
                        "execution_status": "completed",
                        "scientific_outcome": "supporting",
                        "evidence_artifacts": [".research/runs/R.json"],
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(os, "scandir", _scandir_with_dup_case)
    rep_dup = verify_run_receipts(dup_ws, strict=True)
    claim_errs_dup = validate_claims_file(claims_dup, evidence_root=dup_ws, strict=True)
    assert rep_dup["ok"] is False
    assert rep_dup["receipt_digests"] == {}
    assert any("duplicate" in e.lower() for e in claim_errs_dup)

    # Also validate direct R.JSON citation is rejected as non-lowercase extension even if passed good receipt list
    claims_upper = dup_ws / ".paper" / "claims_upper.yml"
    claims_upper.write_text(
        yaml.safe_dump(
            {
                "claims": [
                    {
                        "id": "C_UP",
                        "text": "Claim",
                        "evidence_type": "run_receipt",
                        "execution_status": "completed",
                        "scientific_outcome": "supporting",
                        "evidence_artifacts": [".research/runs/R.JSON"],
                        "status": "supported",
                    }
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    upper_errs = validate_claims_file(
        claims_upper,
        evidence_root=dup_ws,
        strict=True,
        run_receipts=[good_doc],
        receipt_digests={"R": _sha256_text(json.dumps(good_doc))},
    )
    monkeypatch.undo()
    assert any("lowercase '.json'" in e for e in upper_errs)


def test_gate48_remediations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gate 48 fixes: PermissionError on Path.lstat / Python 3.11 lstat-via-stat(follow_symlinks=False) on .research/runs returns corrupt ledger report instead of raising ValueError, and record_run_receipt rejects case-folded run_id collisions (e.g., r after R) under the ledger lock."""
    # 1a. Direct PermissionError on Path.lstat(.research/runs)
    g48_ws = tmp_path / "gate48_lstat_perm"
    runs_48 = g48_ws / ".research" / "runs"
    runs_48.mkdir(parents=True)
    orig_lstat = Path.lstat
    orig_stat = Path.stat

    def _deny_runs_lstat(self, *args, **kwargs):
        if self == runs_48:
            raise PermissionError("lstat denied on runs")
        return orig_lstat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", _deny_runs_lstat)
    rep_lstat = verify_run_receipts(g48_ws, strict=True)
    monkeypatch.undo()
    assert rep_lstat["ok"] is False
    assert rep_lstat["trial_ledger"]["corrupt_receipts"] == 1

    # 1b. Simulated Python 3.11 Path.lstat delegating to Path.stat(follow_symlinks=False)
    def _py311_lstat(self, *args, **kwargs):
        return self.stat(follow_symlinks=False)

    def _deny_runs_stat_any(self, *args, **kwargs):
        if self == runs_48:
            raise PermissionError("stat(follow_symlinks=False) denied on runs")
        return orig_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", _py311_lstat)
    monkeypatch.setattr(Path, "stat", _deny_runs_stat_any)
    rep_py311 = verify_run_receipts(g48_ws, strict=True)
    monkeypatch.undo()
    assert rep_py311["ok"] is False
    assert rep_py311["trial_ledger"]["corrupt_receipts"] == 1

    # 2. Recording run_id='r' after 'R' raises ValueError under lock even on case-sensitive filesystems where destination.exists() is False
    case_ws = tmp_path / "gate48_case_collision"
    (case_ws / ".research" / "runs").mkdir(parents=True)
    (case_ws / "outputs").mkdir()
    (case_ws / "outputs" / "m.csv").write_bytes(b"a\n1\n")
    (case_ws / ".research" / "design_brief.md").write_text(
        "---\nstatus: draft\n---\n\n## 1. Question\n**Sharpened RQ**: Q\n\n"
        "## 3. Identifiability\nS\n\n## 4. Validation plan\nOLS\n",
        encoding="utf-8",
    )
    record_run_receipt(
        case_ws,
        run_id="R",
        command_or_procedure="python run.py",
        archetype="empirical",
        classification="exploratory",
        outputs=[{"path": "outputs/m.csv"}],
    )
    orig_exists = Path.exists

    def _case_sensitive_exists(self, *args, **kwargs):
        if self.name == "r.json":
            return False
        return orig_exists(self, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", _case_sensitive_exists)
    with pytest.raises(ValueError, match="collides case-insensitively"):
        record_run_receipt(
            case_ws,
            run_id="r",
            command_or_procedure="python run.py",
            archetype="empirical",
            classification="exploratory",
            outputs=[{"path": "outputs/m.csv"}],
        )
    monkeypatch.undo()
    rep_after = verify_run_receipts(case_ws, strict=True)
    assert rep_after["ok"] is True
    assert rep_after["trial_ledger"]["corrupt_receipts"] == 0
    assert "R" in rep_after["receipt_digests"]


def test_gate49_remediations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Gate 49 fixes: unreadable project_root via Path.lstat PermissionError returns corrupt ledger report instead of raising ValueError, Git-only verify_delegate_scope flags out-of-scope Git-ignored files, compile_errors redact inline source code lines, and ActionService blocks pre-upgrade unredacted delivery bundles."""
    from research_hub import context_cli
    from research_hub.workspace.actions import ActionService
    from research_hub.workspace.core import Workspace, WorkspaceError, digest, encoded, file_hash, now
    from research_hub.workspace.tasks import TaskService, _LOCAL_HUMAN

    # 1. PermissionError on lstat(project_root) returns corrupt ledger report instead of raising symlink ValueError
    g49_root = tmp_path / "gate49_root_lstat_perm"
    g49_root.mkdir()
    orig_lstat = Path.lstat

    def _deny_root_lstat(self, *args, **kwargs):
        if self == g49_root:
            raise PermissionError("lstat denied on project root")
        return orig_lstat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", _deny_root_lstat)
    rep_root_perm = verify_run_receipts(g49_root, strict=True)
    monkeypatch.undo()
    assert rep_root_perm["ok"] is False
    assert rep_root_perm["trial_ledger"]["corrupt_receipts"] == 1

    # 2 & 3. Git-ignored file outside allowed_paths is flagged in out_of_scope AND PyCompileError redacts source line text
    ign_git_ws = tmp_path / "gate49_git_ignored_and_compile_redact"
    (ign_git_ws / "src").mkdir(parents=True)
    (ign_git_ws / ".gitignore").write_text("data/\n", encoding="utf-8")
    (ign_git_ws / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", str(ign_git_ws)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(ign_git_ws), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(ign_git_ws), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(ign_git_ws), "add", "."], check=True)
    subprocess.run(["git", "-C", str(ign_git_ws), "commit", "-m", "init"], check=True, capture_output=True)
    base_sha = subprocess.run(
        ["git", "-C", str(ign_git_ws), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    snap_ign = capture_tree_snapshot(ign_git_ws)
    (ign_git_ws / "data").mkdir()
    (ign_git_ws / "data" / "raw.csv").write_text("k\n1\n", encoding="utf-8")
    (ign_git_ws / "src" / "bad_code.py").write_text("SECRET_INLINE_CODE_49 = (\n", encoding="utf-8")

    # Git-only fails closed when ignore rules exist AND still redacts compile errors; snapshot+Git catches out-of-scope ignored file
    rep_ign = verify_delegate_scope(
        ign_git_ws,
        allowed_paths=["src/"],
        baseline_commit=base_sha,
        compile_python=True,
    )
    assert rep_ign["ok"] is False
    assert "before_snapshot is required alongside baseline_commit" in (rep_ign["inventory_error"] or "")
    assert any(
        err["path"] == "src/bad_code.py" and "SyntaxError at line 1" in err["error"]
        for err in rep_ign["compile_errors"]
    )
    assert "SECRET_INLINE_CODE_49" not in json.dumps(rep_ign)

    rep_snap_ign = verify_delegate_scope(
        ign_git_ws,
        allowed_paths=["src/"],
        before_snapshot=snap_ign,
        baseline_commit=base_sha,
        compile_python=False,
    )
    assert rep_snap_ign["ok"] is False
    assert "data/raw.csv" in rep_snap_ign["out_of_scope"]

    capsys.readouterr()
    rc_cs = context_cli.context_check_scope(
        SimpleNamespace(
            vault=str(ign_git_ws),
            allowed=["src/"],
            protected=None,
            expected=[],
            baseline_commit=base_sha,
            write_snapshot=None,
            before_snapshot=None,
            no_compile=False,
        ),
        None,
    )
    cs_out = capsys.readouterr().out
    assert rc_cs == 1
    assert "SECRET_INLINE_CODE_49" not in cs_out

    # 4. Pre-upgrade v1.4.0 delivery_bundle actions (awaiting_human and approved) lacking restriction metadata cannot accept or execute
    act_ws_dir = tmp_path / "gate49_legacy_delivery"
    act_ws_dir.mkdir()
    ws49 = Workspace(act_ws_dir)
    ws49.create_project(id="paper", title="Paper")
    (act_ws_dir / "source.md").write_text("SECRET_RESTRICTED_SOURCE_49\n", encoding="utf-8")
    src_art = ws49.register_artifact("paper", path="source.md", role="evidence")
    src_rec49 = ws49.add_record("paper", kind="source", data={"title": "Source 49", "locator": "https://example.org/s49"})
    tasks49 = TaskService(ws49)
    task49 = tasks49.create(
        "paper",
        operation="paper-abstract-draft",
        mode="handoff",
        source_selection={
            "artifact_id": src_art["id"],
            "source_record_id": src_rec49["id"],
            "start": 0,
            "end": len("SECRET_RESTRICTED_SOURCE_49"),
        },
    )
    task49 = tasks49.import_result(
        task49["id"],
        draft_response={
            "summary": [{"text": "Grounded finding.", "quote": "SECRET_RESTRICTED_SOURCE_49"}],
            "findings": [],
            "methodology": [],
            "limitations": [],
        },
        input_hash=digest(task49["request"]),
    )
    task49 = tasks49.decide(
        task49["id"],
        outcome="accept",
        actor="test",
        rationale="accept draft",
        action_hash=task49["action_hash"],
        proof=_LOCAL_HUMAN,
    )
    actions49 = ActionService(ws49)
    fresh_action = actions49.prepare_delivery("paper", task_ids=[task49["id"]])
    legacy_files = {a["path"]: a["sha256"] for a in task49["result"]["artifacts"]}
    legacy_packet = {
        "schema_version": 1,
        "kind": "accepted-proposal-delivery",
        "project": ws49.project("paper"),
        "tasks": [task49],
        "files": legacy_files,
        "release_authorization": "not_publication_authorization",
    }
    legacy_approved = {
        "id": "legacy-approved-49",
        "project_id": "paper",
        "kind": "delivery_bundle",
        "status": "approved",
        "action_hash": digest(legacy_packet),
        "packet": legacy_packet,
        "decisions": [],
        "receipt": None,
        "updated_at": now(),
    }
    legacy_waiting = {
        "id": "legacy-waiting-49",
        "project_id": "paper",
        "kind": "delivery_bundle",
        "status": "awaiting_human",
        "action_hash": digest(legacy_packet),
        "packet": legacy_packet,
        "decisions": [],
        "receipt": None,
        "updated_at": now(),
    }
    with ws49.db(write=True) as db:
        db.execute("INSERT INTO actions VALUES (?,?,?)", (legacy_approved["id"], "paper", encoded(legacy_approved)))
        db.execute("INSERT INTO actions VALUES (?,?,?)", (legacy_waiting["id"], "paper", encoded(legacy_waiting)))

    with pytest.raises(WorkspaceError, match="predates current source-restriction policy") as exc_dec:
        actions49.decide(
            legacy_waiting["id"],
            outcome="accept",
            actor="reviewer",
            rationale="approve legacy",
            action_hash=legacy_waiting["action_hash"],
            proof=_LOCAL_HUMAN,
        )
    assert exc_dec.value.code == "stale_decision"

    with pytest.raises(WorkspaceError, match="predates current source-restriction policy") as exc_exec:
        actions49.execute(legacy_approved["id"])
    assert exc_exec.value.code == "stale_decision"
    assert not (act_ws_dir / ".research" / "deliveries" / f"{legacy_approved['id']}.zip").exists()

    # Decline on legacy action remains allowed, and fresh v1.5.0 delivery still succeeds with redaction
    declined49 = actions49.decide(
        legacy_waiting["id"],
        outcome="decline",
        actor="reviewer",
        rationale="superseded",
        action_hash=legacy_waiting["action_hash"],
        proof=_LOCAL_HUMAN,
    )
    assert declined49["status"] == "declined"

    actions49.decide(
        fresh_action["id"],
        outcome="accept",
        actor="reviewer",
        rationale="ship redacted",
        action_hash=fresh_action["action_hash"],
        proof=_LOCAL_HUMAN,
    )
    shipped49 = actions49.execute(fresh_action["id"])
    assert shipped49["status"] == "completed"
    with zipfile.ZipFile(act_ws_dir / shipped49["receipt"]["path"]) as zf:
        assert "SECRET_RESTRICTED_SOURCE_49" not in zf.read("delivery.json").decode("utf-8")


def test_gate50_remediations(tmp_path: Path) -> None:
    """Gate 50 fixes: Git-only verify_delegate_scope requires before_snapshot when ignore rules exist (catching deletions without false-positiving unchanged ignored files with snapshot), compiles in-scope Git-ignored .py files even when expected_files is empty, and ActionService allows non-abstract proposals/draft.md from synthesize tasks."""
    import shutil
    from research_hub.workspace.actions import ActionService
    from research_hub.workspace.core import Workspace, digest, file_hash
    from research_hub.workspace.tasks import TaskService, _LOCAL_HUMAN

    # 1 & 2. Pre-existing ignored data/raw.csv + in-scope ignored broken .py
    ig50 = tmp_path / "gate50_git_ignore_scope"
    (ig50 / "src").mkdir(parents=True)
    (ig50 / "data").mkdir(parents=True)
    (ig50 / ".gitignore").write_text("data/\nsrc/*.gen.py\n", encoding="utf-8")
    (ig50 / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", str(ig50)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(ig50), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(ig50), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(ig50), "add", "."], check=True)
    subprocess.run(["git", "-C", str(ig50), "commit", "-m", "init"], check=True, capture_output=True)
    base_sha = subprocess.run(
        ["git", "-C", str(ig50), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    # Pre-existing ignored file before delegate runs
    (ig50 / "data" / "raw.csv").write_text("col\n1\n", encoding="utf-8")
    snap_pre = capture_tree_snapshot(ig50)

    # Unchanged ignored file passes with before_snapshot + baseline_commit, but Git-only fails closed due to ignore rules
    rep_unchanged = verify_delegate_scope(
        ig50, allowed_paths=["src/"], before_snapshot=snap_pre, baseline_commit=base_sha, compile_python=False
    )
    assert rep_unchanged["ok"] is True
    assert rep_unchanged["out_of_scope"] == []

    # In-scope broken ignored .py fails compile_errors even when expected_files is omitted
    (ig50 / "src" / "ignored_bad.gen.py").write_text("def broken(:\n", encoding="utf-8")
    rep_py_git_only = verify_delegate_scope(
        ig50, allowed_paths=["src/"], baseline_commit=base_sha, compile_python=True
    )
    assert rep_py_git_only["ok"] is False
    assert any(
        err["path"] == "src/ignored_bad.gen.py" and "SyntaxError at line 1" in err["error"]
        for err in rep_py_git_only["compile_errors"]
    )
    assert "before_snapshot is required alongside baseline_commit" in (rep_py_git_only["inventory_error"] or "")

    # Delete pre-existing ignored data/raw.csv -> both Git-only AND before_snapshot+baseline fail closed!
    (ig50 / "src" / "ignored_bad.gen.py").unlink()
    shutil.rmtree(ig50 / "data")
    rep_del_git_only = verify_delegate_scope(
        ig50, allowed_paths=["src/"], baseline_commit=base_sha, compile_python=False
    )
    assert rep_del_git_only["ok"] is False
    rep_del_snap = verify_delegate_scope(
        ig50, allowed_paths=["src/"], before_snapshot=snap_pre, baseline_commit=base_sha, compile_python=False
    )
    assert rep_del_snap["ok"] is False
    assert "data/raw.csv" in rep_del_snap["out_of_scope"]

    # 3. Synthesize task producing proposals/draft.md passes prepare -> accept -> execute cleanly (both alone and mixed with abstract-draft)
    del50 = tmp_path / "gate50_synthesize_draft_md"
    del50.mkdir()
    ws50 = Workspace(del50)
    ws50.create_project(id="synth", title="Synth")
    (del50 / "source50.md").write_text("SECRET_MIXED_50\n", encoding="utf-8")
    s_art50 = ws50.register_artifact("synth", path="source50.md", role="evidence")
    s_rec50 = ws50.add_record("synth", kind="source", data={"title": "S50", "locator": "https://example.org/s50"})
    (del50 / "proposals").mkdir()
    synth_draft = del50 / "proposals" / "draft.md"
    synth_draft.write_bytes(b"# Synthesized Proposal\n")
    tasks50 = TaskService(ws50)
    t_syn = tasks50.create("synth", operation="synthesize", instructions="Write draft")
    t_syn = tasks50.import_result(
        t_syn["id"],
        prose="Synthesized draft.",
        artifacts=[{"path": "proposals/draft.md", "sha256": file_hash(synth_draft)}],
        input_hash=digest(t_syn["request"]),
    )
    t_syn = tasks50.decide(
        t_syn["id"],
        outcome="accept",
        actor="reviewer",
        rationale="Accept synthesis",
        action_hash=t_syn["action_hash"],
        proof=_LOCAL_HUMAN,
    )
    acts50 = ActionService(ws50)
    b_syn = acts50.prepare_delivery("synth", task_ids=[t_syn["id"]])
    b_syn = acts50.decide(
        b_syn["id"],
        outcome="accept",
        actor="reviewer",
        rationale="Deliver synthesis draft",
        action_hash=b_syn["action_hash"],
        proof=_LOCAL_HUMAN,
    )
    done_syn = acts50.execute(b_syn["id"])
    assert done_syn["status"] == "completed"
    with zipfile.ZipFile(del50 / done_syn["receipt"]["path"]) as zf:
        assert zf.read("candidates/proposals/draft.md") == b"# Synthesized Proposal\n"

    # Mixed bundle (synthesize proposals/draft.md + paper-abstract-draft) delivers synthesize draft while redacting abstract-draft
    t_abs = tasks50.create(
        "synth",
        operation="paper-abstract-draft",
        mode="handoff",
        source_selection={"artifact_id": s_art50["id"], "source_record_id": s_rec50["id"], "start": 0, "end": len("SECRET_MIXED_50")},
    )
    t_abs = tasks50.import_result(
        t_abs["id"],
        draft_response={
            "summary": [{"text": "Finding 50.", "quote": "SECRET_MIXED_50"}],
            "findings": [],
            "methodology": [],
            "limitations": [],
        },
        input_hash=digest(t_abs["request"]),
    )
    t_abs = tasks50.decide(
        t_abs["id"],
        outcome="accept",
        actor="reviewer",
        rationale="Accept abstract",
        action_hash=t_abs["action_hash"],
        proof=_LOCAL_HUMAN,
    )
    b_mix = acts50.prepare_delivery("synth", task_ids=[t_syn["id"], t_abs["id"]])
    b_mix = acts50.decide(
        b_mix["id"],
        outcome="accept",
        actor="reviewer",
        rationale="Deliver mixed bundle",
        action_hash=b_mix["action_hash"],
        proof=_LOCAL_HUMAN,
    )
    done_mix = acts50.execute(b_mix["id"])
    assert done_mix["status"] == "completed"
    with zipfile.ZipFile(del50 / done_mix["receipt"]["path"]) as zf:
        assert "candidates/proposals/draft.md" in zf.namelist()
        assert "SECRET_MIXED_50" not in zf.read("delivery.json").decode("utf-8")


def test_gate51_remediations(tmp_path: Path) -> None:
    """Gate 51 fixes: global/XDG ignore rules block Git-only deletion even without local .gitignore, snapshot mode compiles unchanged ignored .py files, linked .gitignore is never read, and legacy synthesize-only bundles remain executable."""
    from research_hub.workspace.core import WorkspaceError

    # 1. Global core.excludesFile & default user ignore file block Git-only verification without .gitignore
    iso_home = tmp_path / "gate51_home"
    (iso_home / ".config" / "git").mkdir(parents=True)
    global_excl = iso_home / "global_ignore.txt"
    global_excl.write_text("*.scratch\n", encoding="utf-8")
    global_cfg = iso_home / ".gitconfig"
    global_cfg.write_text(f"[core]\n\texcludesFile = {global_excl.as_posix()}\n", encoding="utf-8")

    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("HOME", str(iso_home))
        mp.setenv("USERPROFILE", str(iso_home))
        mp.setenv("XDG_CONFIG_HOME", str(iso_home / ".config"))
        mp.setenv("GIT_CONFIG_NOSYSTEM", "1")
        mp.setenv("GIT_CONFIG_GLOBAL", str(global_cfg))

        gl_ws = tmp_path / "gate51_global_ignore_ws"
        (gl_ws / "src").mkdir(parents=True)
        (gl_ws / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "init", str(gl_ws)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(gl_ws), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(gl_ws), "config", "user.name", "Test"], check=True)
        subprocess.run(["git", "-C", str(gl_ws), "add", "."], check=True)
        subprocess.run(["git", "-C", str(gl_ws), "commit", "-m", "init"], check=True, capture_output=True)
        base_gl = subprocess.run(
            ["git", "-C", str(gl_ws), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        ).stdout.strip()

        pre_scratch = gl_ws / "secret.scratch"
        pre_scratch.write_text("keep\n", encoding="utf-8")
        pre_scratch.unlink()
        rep_global_git_only = verify_delegate_scope(
            gl_ws, allowed_paths=["src/"], baseline_commit=base_gl, compile_python=False
        )
        assert rep_global_git_only["ok"] is False
        assert "before_snapshot is required alongside baseline_commit" in (
            rep_global_git_only["inventory_error"] or ""
        )

        # Also test default $XDG_CONFIG_HOME/git/ignore without core.excludesFile
        global_excl.unlink()
        global_cfg.write_text("", encoding="utf-8")
        (iso_home / ".config" / "git" / "ignore").write_text("*.scratch\n", encoding="utf-8")
        rep_xdg_git_only = verify_delegate_scope(
            gl_ws, allowed_paths=["src/"], baseline_commit=base_gl, compile_python=False
        )
        assert rep_xdg_git_only["ok"] is False
        assert "before_snapshot is required alongside baseline_commit" in (
            rep_xdg_git_only["inventory_error"] or ""
        )

        # Clean up global/XDG ignore rules -> clean Git-only requires before_snapshot, passes when before_snapshot is supplied
        (iso_home / ".config" / "git" / "ignore").unlink()
        snap_gl = capture_tree_snapshot(gl_ws)
        rep_clean_no_snap = verify_delegate_scope(
            gl_ws, allowed_paths=["src/"], baseline_commit=base_gl, compile_python=False
        )
        assert rep_clean_no_snap["ok"] is False
        assert "before_snapshot" in (rep_clean_no_snap["inventory_error"] or "")
        rep_clean_no_ignore = verify_delegate_scope(
            gl_ws, allowed_paths=["src/"], before_snapshot=snap_gl, baseline_commit=base_gl, compile_python=True
        )
        assert rep_clean_no_ignore["ok"] is True

        # 2. Snapshot + Git still compiles pre-existing unchanged ignored .py inside allowed_paths
        ig_snap_ws = tmp_path / "gate51_snapshot_unchanged_ignored_py"
        (ig_snap_ws / "src").mkdir(parents=True)
        (ig_snap_ws / ".gitignore").write_text("src/*.gen.py\n", encoding="utf-8")
        (ig_snap_ws / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "init", str(ig_snap_ws)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(ig_snap_ws), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(ig_snap_ws), "config", "user.name", "Test"], check=True)
        subprocess.run(["git", "-C", str(ig_snap_ws), "add", "."], check=True)
        subprocess.run(["git", "-C", str(ig_snap_ws), "commit", "-m", "init"], check=True, capture_output=True)
        base_snap = subprocess.run(
            ["git", "-C", str(ig_snap_ws), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        ).stdout.strip()
        (ig_snap_ws / "src" / "broken.gen.py").write_text("def broken(:\n", encoding="utf-8")
        snap_with_broken = capture_tree_snapshot(ig_snap_ws)
        rep_snap_broken = verify_delegate_scope(
            ig_snap_ws,
            allowed_paths=["src/"],
            before_snapshot=snap_with_broken,
            baseline_commit=base_snap,
            compile_python=True,
        )
        assert rep_snap_broken["ok"] is False
        assert any(
            err["path"] == "src/broken.gen.py" and "SyntaxError at line 1" in err["error"]
            for err in rep_snap_broken["compile_errors"]
        )

        # 3. Linked .gitignore must never be opened/read during ignore discovery
        ext_secret = tmp_path / "external_gitignore_target.txt"
        ext_secret.write_text("# comment-only\n*.tmp\n", encoding="utf-8")
        sym_ws = tmp_path / "gate51_linked_gitignore"
        (sym_ws / "src").mkdir(parents=True)
        (sym_ws / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
        sym_gi = sym_ws / ".gitignore"
        try:
            os.symlink(ext_secret, sym_gi)
            symlink_ok = True
        except (OSError, NotImplementedError):
            symlink_ok = False
        if symlink_ok:
            subprocess.run(["git", "init", str(sym_ws)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(sym_ws), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(sym_ws), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(sym_ws), "add", "."], check=True)
            subprocess.run(["git", "-C", str(sym_ws), "commit", "-m", "init"], check=True, capture_output=True)
            base_sym = subprocess.run(
                ["git", "-C", str(sym_ws), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
            ).stdout.strip()
            read_paths: list[Path] = []
            orig_read_text = Path.read_text

            def _spy_read_text(self: Path, *args, **kwargs):
                read_paths.append(self)
                return orig_read_text(self, *args, **kwargs)

            with pytest.MonkeyPatch.context() as spy_mp:
                spy_mp.setattr(Path, "read_text", _spy_read_text)
                rep_sym = verify_delegate_scope(
                    sym_ws, allowed_paths=["src/"], baseline_commit=base_sym, compile_python=False
                )
                assert rep_sym["ok"] is False
                assert sym_gi not in read_paths
                assert ext_secret not in read_paths

    # 4. Pre-upgrade synthesize-only bundle without v1.5.0 restriction fields stays executable, while legacy abstract-draft still fails closed
    from research_hub.workspace.core import encoded, now

    leg_root = tmp_path / "gate51_legacy_delivery"
    leg_root.mkdir()
    ws_leg = Workspace(leg_root)
    ws_leg.create_project(id="leg", title="Legacy")
    (leg_root / "src51.md").write_text("SECRET_LEG_51\n", encoding="utf-8")
    s_art51 = ws_leg.register_artifact("leg", path="src51.md", role="evidence")
    s_rec51 = ws_leg.add_record("leg", kind="source", data={"title": "S51", "locator": "https://example.org/s51"})
    (leg_root / "proposals").mkdir()
    leg_draft = leg_root / "proposals" / "draft.md"
    leg_draft.write_bytes(b"# Draft\nLegacy synthesis\n")
    tasks_leg = TaskService(ws_leg)
    acts_leg = ActionService(ws_leg)
    t_syn = tasks_leg.create("leg", operation="synthesize", instructions="Draft")
    t_syn = tasks_leg.import_result(
        t_syn["id"],
        prose="# Draft\nLegacy synthesis\n",
        artifacts=[{"path": "proposals/draft.md", "sha256": file_hash(leg_draft)}],
        input_hash=digest(t_syn["request"]),
    )
    t_syn = tasks_leg.decide(
        t_syn["id"],
        outcome="accept",
        actor="reviewer",
        rationale="Accept",
        action_hash=t_syn["action_hash"],
        proof=_LOCAL_HUMAN,
    )
    pkt_syn = {
        "schema_version": 1,
        "kind": "accepted-proposal-delivery",
        "project": ws_leg.project("leg"),
        "tasks": [t_syn],
        "files": {"proposals/draft.md": file_hash(leg_draft)},
        "release_authorization": "not_publication_authorization",
    }
    b_syn = {
        "id": "legacy-synth-51",
        "project_id": "leg",
        "kind": "delivery_bundle",
        "status": "awaiting_human",
        "action_hash": digest(pkt_syn),
        "packet": pkt_syn,
        "decisions": [],
        "receipt": None,
        "updated_at": now(),
    }
    with ws_leg.db(write=True) as db:
        db.execute("INSERT INTO actions VALUES (?,?,?)", (b_syn["id"], "leg", encoded(b_syn)))
    b_syn_acc = acts_leg.decide(
        b_syn["id"],
        outcome="accept",
        actor="reviewer",
        rationale="Approve legacy synth",
        action_hash=b_syn["action_hash"],
        proof=_LOCAL_HUMAN,
    )
    done_syn = acts_leg.execute(b_syn_acc["id"])
    assert done_syn["status"] == "completed"
    with zipfile.ZipFile(leg_root / done_syn["receipt"]["path"]) as zf:
        assert zf.read("candidates/proposals/draft.md") == b"# Draft\nLegacy synthesis\n"

    t_abs = tasks_leg.create(
        "leg",
        operation="paper-abstract-draft",
        mode="handoff",
        source_selection={"artifact_id": s_art51["id"], "source_record_id": s_rec51["id"], "start": 0, "end": len("SECRET_LEG_51")},
    )
    t_abs = tasks_leg.import_result(
        t_abs["id"],
        draft_response={
            "summary": [{"text": "Finding", "quote": "SECRET_LEG_51"}],
            "findings": [],
            "methodology": [],
            "limitations": [],
        },
        input_hash=digest(t_abs["request"]),
    )
    t_abs = tasks_leg.decide(
        t_abs["id"],
        outcome="accept",
        actor="reviewer",
        rationale="Accept",
        action_hash=t_abs["action_hash"],
        proof=_LOCAL_HUMAN,
    )
    pkt_abs = {
        "schema_version": 1,
        "kind": "accepted-proposal-delivery",
        "project": ws_leg.project("leg"),
        "tasks": [t_abs],
        "files": {a["path"]: a["sha256"] for a in t_abs["result"]["artifacts"]},
        "release_authorization": "not_publication_authorization",
    }
    b_abs = {
        "id": "legacy-abs-51",
        "project_id": "leg",
        "kind": "delivery_bundle",
        "status": "awaiting_human",
        "action_hash": digest(pkt_abs),
        "packet": pkt_abs,
        "decisions": [],
        "receipt": None,
        "updated_at": now(),
    }
    with ws_leg.db(write=True) as db:
        db.execute("INSERT INTO actions VALUES (?,?,?)", (b_abs["id"], "leg", encoded(b_abs)))
    with pytest.raises(WorkspaceError) as exc_abs:
        acts_leg.decide(
            b_abs["id"],
            outcome="accept",
            actor="reviewer",
            rationale="Approve legacy abstract",
            action_hash=b_abs["action_hash"],
            proof=_LOCAL_HUMAN,
        )
    assert exc_abs.value.code == "stale_decision"


def test_gate52_remediations(tmp_path: Path) -> None:
    """Gate 52 fixes: verify_delegate_scope always requires before_snapshot (catching untracked deletions even without ignore rules), _ignore_file_has_rules checks external ancestors and Windows HOME safely via no-follow open, cross-task restricted artifacts & tampered delivery packets are blocked, closing a started receipt preserves starting git_commit/git_dirty, and validate_evidence_packet redacts private values."""
    from research_hub.evidence_harness import validate_evidence_packet
    from research_hub.run_provenance import _ignore_file_has_rules
    from research_hub.workspace.core import WorkspaceError, encoded, now
    from research_hub.workspace.executor import check_policy

    # 1. Pre-existing untracked deletion without ignore rules fails both Git-only and before_snapshot
    iso_home = tmp_path / "gate52_iso_home"
    iso_home.mkdir()
    iso_cfg = iso_home / ".gitconfig"
    iso_cfg.write_text("", encoding="utf-8")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("HOME", str(iso_home))
        mp.setenv("USERPROFILE", str(iso_home))
        mp.setenv("XDG_CONFIG_HOME", "")
        mp.setenv("GIT_CONFIG_GLOBAL", str(iso_cfg))
        mp.setenv("GIT_CONFIG_NOSYSTEM", "1")

        ut_ws = tmp_path / "gate52_untracked_del"
        (ut_ws / "src").mkdir(parents=True)
        (ut_ws / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "init", str(ut_ws)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(ut_ws), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(ut_ws), "config", "user.name", "Test"], check=True)
        subprocess.run(["git", "-C", str(ut_ws), "add", "."], check=True)
        subprocess.run(["git", "-C", str(ut_ws), "commit", "-m", "init"], check=True, capture_output=True)
        base_ut = subprocess.run(
            ["git", "-C", str(ut_ws), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        ).stdout.strip()
        (ut_ws / "scratch_out.txt").write_text("untracked\n", encoding="utf-8")
        snap_ut = capture_tree_snapshot(ut_ws)
        (ut_ws / "scratch_out.txt").unlink()
        rep_git_only_ut = verify_delegate_scope(
            ut_ws, allowed_paths=["src/"], baseline_commit=base_ut, compile_python=False
        )
        assert rep_git_only_ut["ok"] is False
        assert "before_snapshot" in (rep_git_only_ut["inventory_error"] or "")
        rep_snap_ut = verify_delegate_scope(
            ut_ws, allowed_paths=["src/"], before_snapshot=snap_ut, baseline_commit=base_ut, compile_python=False
        )
        assert rep_snap_ut["ok"] is False
        assert "scratch_out.txt" in rep_snap_ut["out_of_scope"]

        # 2. Windows HOME != USERPROFILE fallback + external linked ancestor detection in _ignore_file_has_rules
        home_only = tmp_path / "gate52_win_home_only"
        (home_only / ".config" / "git").mkdir(parents=True)
        (home_only / ".config" / "git" / "ignore").write_text("*.scratch\n", encoding="utf-8")
        empty_profile = tmp_path / "gate52_empty_profile"
        empty_profile.mkdir()
        mp.setenv("HOME", str(home_only))
        mp.setenv("USERPROFILE", str(empty_profile))
        (ut_ws / "src" / "ok.py").write_text("x = 2\n", encoding="utf-8")
        clean_snap = capture_tree_snapshot(ut_ws)
        # Active rules found in HOME/.config/git/ignore even without USERPROFILE/.config/git/ignore
        assert _ignore_file_has_rules(home_only / ".config" / "git" / "ignore") is True
        from research_hub.run_provenance import _repo_has_active_ignore_rules

        assert _repo_has_active_ignore_rules(ut_ws, []) is True
        assert verify_delegate_scope(
            ut_ws, allowed_paths=["src/"], before_snapshot=clean_snap, baseline_commit=base_ut, compile_python=False
        )["ok"] is True

        # Non-existent file returns False without error
        assert _ignore_file_has_rules(tmp_path / "nonexistent_dir" / "ignore") is False
        # External linked ancestor of info/exclude fails closed without reading
        ext_dir = tmp_path / "gate52_ext_dir"
        ext_dir.mkdir()
        ext_excl = ext_dir / "exclude"
        ext_excl.write_text("# comment-only\n", encoding="utf-8")
        link_parent = tmp_path / "gate52_linked_excl_parent"
        try:
            os.symlink(ext_dir, link_parent, target_is_directory=True)
            dir_link_ok = True
        except (OSError, NotImplementedError):
            dir_link_ok = False
        if dir_link_ok:
            assert _ignore_file_has_rules(link_parent / "exclude") is True

    # 3. Cross-task restricted artifact import blocked & delivery policy enforces origin provenance + operation parity + packet digest
    xs_root = tmp_path / "gate52_cross_task_restricted"
    xs_root.mkdir()
    ws_xs = Workspace(xs_root)
    ws_xs.create_project(id="xs", title="Cross")
    (xs_root / "priv.md").write_text("SECRET_XS_52\n", encoding="utf-8")
    s_art = ws_xs.register_artifact("xs", path="priv.md", role="evidence")
    s_rec = ws_xs.add_record("xs", kind="source", data={"title": "XS", "locator": "https://example.org/xs"})
    tasks_xs = TaskService(ws_xs)
    acts_xs = ActionService(ws_xs)
    t_abs = tasks_xs.create(
        "xs",
        operation="paper-abstract-draft",
        mode="handoff",
        source_selection={"artifact_id": s_art["id"], "source_record_id": s_rec["id"], "start": 0, "end": len("SECRET_XS_52")},
    )
    t_abs = tasks_xs.import_result(
        t_abs["id"],
        draft_response={"summary": [{"text": "F52", "quote": "SECRET_XS_52"}], "findings": [], "methodology": [], "limitations": []},
        input_hash=digest(t_abs["request"]),
    )
    t_abs = tasks_xs.decide(
        t_abs["id"], outcome="accept", actor="reviewer", rationale="OK", action_hash=t_abs["action_hash"], proof=_LOCAL_HUMAN
    )
    sel_art = next(a for a in t_abs["result"]["artifacts"] if a["path"].endswith("/selected-source.txt"))

    t_syn = tasks_xs.create("xs", operation="synthesize", instructions="Draft")
    with pytest.raises(WorkspaceError) as exc_imp:
        tasks_xs.import_result(
            t_syn["id"],
            prose="Synth attempt",
            artifacts=[{"path": sel_art["path"], "sha256": sel_art["sha256"]}],
            input_hash=digest(t_syn["request"]),
        )
    assert exc_imp.value.code == "invalid_output"

    # Even if a pre-existing DB row holds a restricted artifact under a synthesize packet or tampered operation/digest, actions fail closed
    (xs_root / "proposals").mkdir(exist_ok=True)
    ok_md = xs_root / "proposals" / "ok.md"
    ok_md.write_bytes(b"# Ok\n")
    t_syn = tasks_xs.import_result(
        t_syn["id"],
        prose="# Ok\n",
        artifacts=[{"path": "proposals/ok.md", "sha256": file_hash(ok_md)}],
        input_hash=digest(t_syn["request"]),
    )
    t_syn = tasks_xs.decide(
        t_syn["id"], outcome="accept", actor="reviewer", rationale="OK", action_hash=t_syn["action_hash"], proof=_LOCAL_HUMAN
    )
    pkt_bad_origin = {
        "schema_version": 1,
        "kind": "accepted-proposal-delivery",
        "project": ws_xs.project("xs"),
        "tasks": [t_syn],
        "files": {"proposals/ok.md": file_hash(ok_md), sel_art["path"]: sel_art["sha256"]},
        "include_restricted_sources": False,
        "restricted_local_receipts": {},
        "release_authorization": "not_publication_authorization",
    }
    act_bad_origin = {
        "id": "bad-origin-52",
        "project_id": "xs",
        "kind": "delivery_bundle",
        "status": "approved",
        "action_hash": digest(pkt_bad_origin),
        "packet": pkt_bad_origin,
        "decisions": [],
        "receipt": None,
        "updated_at": now(),
    }
    t_abs_tampered = dict(t_abs, operation="synthesize")
    pkt_tampered_op = {
        "schema_version": 1,
        "kind": "accepted-proposal-delivery",
        "project": ws_xs.project("xs"),
        "tasks": [t_abs_tampered],
        "files": {"proposals/ok.md": file_hash(ok_md)},
        "release_authorization": "not_publication_authorization",
    }
    act_tampered_op = {
        "id": "tampered-op-52",
        "project_id": "xs",
        "kind": "delivery_bundle",
        "status": "awaiting_human",
        "action_hash": digest(pkt_tampered_op),
        "packet": pkt_tampered_op,
        "decisions": [],
        "receipt": None,
        "updated_at": now(),
    }
    b_real = acts_xs.prepare_delivery("xs", task_ids=[t_syn["id"]])
    pkt_tampered_digest = dict(b_real["packet"], files={"proposals/ok.md": file_hash(ok_md), sel_art["path"]: sel_art["sha256"]})
    act_tampered_digest = {
        "id": "tampered-digest-52",
        "project_id": "xs",
        "kind": "delivery_bundle",
        "status": "approved",
        "action_hash": b_real["action_hash"],
        "packet": pkt_tampered_digest,
        "decisions": [],
        "receipt": None,
        "updated_at": now(),
    }
    with ws_xs.db(write=True) as db:
        db.execute("INSERT INTO actions VALUES (?,?,?)", (act_bad_origin["id"], "xs", encoded(act_bad_origin)))
        db.execute("INSERT INTO actions VALUES (?,?,?)", (act_tampered_op["id"], "xs", encoded(act_tampered_op)))
        db.execute("INSERT INTO actions VALUES (?,?,?)", (act_tampered_digest["id"], "xs", encoded(act_tampered_digest)))
    with pytest.raises(WorkspaceError) as exc_bo:
        acts_xs.execute(act_bad_origin["id"])
    assert exc_bo.value.code == "stale_decision"
    with pytest.raises(WorkspaceError) as exc_to:
        acts_xs.decide(
            act_tampered_op["id"],
            outcome="accept",
            actor="reviewer",
            rationale="Attempt",
            action_hash=act_tampered_op["action_hash"],
            proof=_LOCAL_HUMAN,
        )
    assert exc_to.value.code == "stale_decision"
    with pytest.raises(WorkspaceError) as exc_td:
        acts_xs.execute(act_tampered_digest["id"])
    assert exc_td.value.code == "stale_decision"

    # 4. Closing a 'started' run receipt after advancing Git HEAD preserves starting git_commit/git_dirty and records closing_git_*
    run_ws = tmp_path / "gate52_started_git_rev"
    (run_ws / ".research" / "runs").mkdir(parents=True)
    (run_ws / "inputs").mkdir()
    (run_ws / "inputs" / "data.csv").write_text("x\n1\n", encoding="utf-8")
    (run_ws / "outputs").mkdir()
    (run_ws / ".research" / "design_brief.md").write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Research Question\n**Sharpened RQ**: Measure X.\n**Falsification condition**: Stop.\n\n"
        "## 3. Identifiability\nSplit.\n\n## 4. Validation plan\nOLS.\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", str(run_ws)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(run_ws), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(run_ws), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(run_ws), "add", "."], check=True)
    subprocess.run(["git", "-C", str(run_ws), "commit", "-m", "start rev"], check=True, capture_output=True)
    start_sha = subprocess.run(
        ["git", "-C", str(run_ws), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    started_rec = record_run_receipt(
        run_ws,
        run_id="r-git-52",
        command_or_procedure="python run.py",
        archetype="empirical",
        classification="confirmatory",
        status="started",
        inputs=[{"path": "inputs/data.csv"}],
        outputs=[{"path": "outputs/out.csv"}],
        controls={"control_role": "primary", "outcome_polarity": "supporting"},
    )["receipt"]
    assert started_rec["execution"]["git_commit"] == start_sha
    assert started_rec["execution"]["git_dirty"] is False

    (run_ws / "note.txt").write_text("later commit\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(run_ws), "add", "note.txt"], check=True)
    subprocess.run(["git", "-C", str(run_ws), "commit", "-m", "advance rev"], check=True, capture_output=True)
    end_sha = subprocess.run(
        ["git", "-C", str(run_ws), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    (run_ws / "outputs" / "out.csv").write_text("y\n2\n", encoding="utf-8")
    closed_rec = record_run_receipt(
        run_ws,
        run_id="r-git-52",
        command_or_procedure="python run.py",
        archetype="empirical",
        classification="confirmatory",
        status="completed",
        inputs=[{"path": "inputs/data.csv"}],
        outputs=[{"path": "outputs/out.csv"}],
        controls={"control_role": "primary", "outcome_polarity": "supporting"},
    )["receipt"]
    assert closed_rec["execution"]["git_commit"] == start_sha
    assert closed_rec["execution"]["git_dirty"] is False
    assert closed_rec["execution"]["closing_git_commit"] == end_sha
    assert closed_rec["execution"]["closing_git_dirty"] is True

    # 5. validate_evidence_packet + check_policy redact private string values in malformed evidence packets
    bad_ev = {
        "schema_version": "1.0",
        "query": "SECRET_QUERY_EVIDENCE_52",
        "sources": [{"source_id": "S1"}],
        "claims": [],
        "contradictions": [],
        "gaps": [],
        "confidence": "NOT_A_VALID_CONFIDENCE_52",
        "provenance": {"researcher_outputs": [], "synthesizer": "no-tool", "validated_at": "bad"},
        "warnings": [],
        "human_decisions": [],
    }
    findings_ev = validate_evidence_packet(bad_ev)
    assert findings_ev
    assert "NOT_A_VALID_CONFIDENCE_52" not in json.dumps(findings_ev)
    assert "SECRET_QUERY_EVIDENCE_52" not in json.dumps(findings_ev)

    wf_ev_ws = tmp_path / "gate52_wf_ev_redact"
    wf_ev_ws.mkdir()
    ws_ev = Workspace(wf_ev_ws)
    proj_ev = ws_ev.create_project(id="evred", title="EvRed", archetype="empirical")
    pkt_rel = f".research/projects/{proj_ev['id']}/bad_packet.json"
    pkt_file = wf_ev_ws / pkt_rel
    pkt_file.parent.mkdir(parents=True, exist_ok=True)
    pkt_file.write_text(json.dumps(bad_ev), encoding="utf-8")
    wf_state_p = ws_ev.project_dir(proj_ev["id"]) / "workflow_state.yml"
    wf_doc = load_state(wf_state_p)
    wf_doc["current_stage"] = "write"
    wf_doc["evidence_packet_refs"] = [pkt_rel]
    from research_hub.workflow_runtime import _atomic_write_yaml

    _atomic_write_yaml(wf_state_p, wf_doc)
    with pytest.raises(WorkspaceError) as exc_pol_ev:
        check_policy(ws_ev, proj_ev["id"])
    assert exc_pol_ev.value.code == "policy_blocked"
    assert "evidence" in str(exc_pol_ev.value).lower()
    assert "NOT_A_VALID_CONFIDENCE_52" not in str(exc_pol_ev.value)
    assert "SECRET_QUERY_EVIDENCE_52" not in str(exc_pol_ev.value)


def test_option1_must_fix_remediations(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Option 1 must-fix remediations: shared Codex adapter uses stdin & native JS launcher + redacts timeout errors, delivery restricts original abstract-task source paths and verifies decision action_hash binding, --write-snapshot rejects linked outputs atomically, and verify_delegate_scope ignores untouched pre-existing untracked files and rejects POSIX backslash/whitespace sibling paths."""
    from research_hub import context_cli
    from research_hub.run_provenance import _matches_prefix
    from research_hub.workspace.core import WorkspaceError, encoded, now

    # 1. Shared Codex adapter uses stdin, resolves Windows .cmd -> node codex.js, and redacts TimeoutExpired
    captured: list[tuple[list[str], str | None]] = []
    shim_dir = tmp_path / "npm_bin"
    codex_js = shim_dir / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    codex_js.parent.mkdir(parents=True)
    codex_js.write_text("// stub", encoding="utf-8")
    codex_cmd = shim_dir / "codex.cmd"
    codex_cmd.write_text("@echo off", encoding="utf-8")

    def _fake_which(name: str):
        if name == "codex":
            return str(codex_cmd)
        if name == "node":
            return str(shim_dir / "node.exe")
        return None

    def _fake_run(cmd, **kwargs):
        captured.append((list(cmd), kwargs.get("input")))
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("sys.platform", "win32")
        mp.setattr("shutil.which", _fake_which)
        mp.setattr("subprocess.run", _fake_run)
        out = llm_cli.invoke_llm_cli("codex", "SECRET_PROMPT_TEXT")
        assert out == "ok"
        assert captured
        cmd0, inp0 = captured[-1]
        assert cmd0[:2] == [str(shim_dir / "node.exe"), str(codex_js)]
        assert "SECRET_PROMPT_TEXT" not in cmd0
        assert inp0 == "SECRET_PROMPT_TEXT"

        def _fake_timeout(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=5.0)

        mp.setattr("subprocess.run", _fake_timeout)
        with pytest.raises(RuntimeError, match="timed out") as exc_to:
            llm_cli.invoke_llm_cli("codex", "SECRET_TIMEOUT_PROMPT", timeout_sec=5.0)
        assert "SECRET_TIMEOUT_PROMPT" not in str(exc_to.value)

    # 2. Original source file on abstract-draft is marked restricted and execute checks decision binding
    ws_dir = tmp_path / "opt1_actions"
    ws_dir.mkdir()
    ws = Workspace(ws_dir)
    ws.create_project(id="opt1", title="Opt1")
    (ws_dir / "priv_opt1.md").write_text("SECRET_OPT1_RAW\n", encoding="utf-8")
    s_art = ws.register_artifact("opt1", path="priv_opt1.md", role="evidence")
    s_rec = ws.add_record("opt1", kind="source", data={"title": "Opt1", "locator": "https://example.org/opt1"})
    tasks = TaskService(ws)
    acts = ActionService(ws)
    t_abs = tasks.create(
        "opt1",
        operation="paper-abstract-draft",
        mode="handoff",
        source_selection={"artifact_id": s_art["id"], "source_record_id": s_rec["id"], "start": 0, "end": len("SECRET_OPT1_RAW")},
    )
    restricted_paths, _abs_px = acts._workspace_restricted_abstract_paths()
    assert "priv_opt1.md" in restricted_paths

    (ws_dir / "proposals").mkdir(exist_ok=True)
    ok_md = ws_dir / "proposals" / "ok_opt1.md"
    ok_md.write_bytes(b"# Ok\n")
    t_syn = tasks.create("opt1", operation="synthesize", instructions="Draft")
    t_syn = tasks.import_result(
        t_syn["id"],
        prose="# Ok\n",
        artifacts=[{"path": "proposals/ok_opt1.md", "sha256": file_hash(ok_md)}],
        input_hash=digest(t_syn["request"]),
    )
    t_syn = tasks.decide(
        t_syn["id"], outcome="accept", actor="reviewer", rationale="OK", action_hash=t_syn["action_hash"], proof=_LOCAL_HUMAN
    )
    b_unapproved = acts.prepare_delivery("opt1", task_ids=[t_syn["id"]])
    forged_row = {
        "id": "forged-approved-opt1",
        "project_id": "opt1",
        "kind": "delivery_bundle",
        "status": "approved",
        "action_hash": b_unapproved["action_hash"],
        "packet": b_unapproved["packet"],
        "decisions": [{"gate": "local_delivery", "decision": "accept", "affected_action_hash": "0" * 64}],
        "receipt": None,
        "updated_at": now(),
    }
    with ws.db(write=True) as db:
        db.execute("INSERT INTO actions VALUES (?,?,?)", (forged_row["id"], "opt1", encoded(forged_row)))
    with pytest.raises(WorkspaceError) as exc_dec_bind:
        acts.execute(forged_row["id"])
    assert exc_dec_bind.value.code == "stale_decision"

    # 3. --write-snapshot refuses linked destination without overwriting target
    snap_ws = tmp_path / "opt1_snap_ws"
    (snap_ws / "src").mkdir(parents=True)
    (snap_ws / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    ext_target = tmp_path / "ext_snap_target.json"
    ext_target.write_text("DO_NOT_OVERWRITE", encoding="utf-8")
    link_snap = tmp_path / "linked_snap.json"
    try:
        os.symlink(ext_target, link_snap)
        sym_snap_ok = True
    except (OSError, NotImplementedError):
        sym_snap_ok = False
    if sym_snap_ok:
        capsys.readouterr()
        rc = context_cli.context_check_scope(
            SimpleNamespace(vault=str(snap_ws), write_snapshot=str(link_snap), allowed=[], protected=None, expected=[]),
            cfg=None,
        )
        assert rc == 1
        assert ext_target.read_text(encoding="utf-8") == "DO_NOT_OVERWRITE"

    # 4. Untouched pre-existing untracked files in dirty Git repo don't false-positive + POSIX component prefix matching
    dirty_ws = tmp_path / "opt1_dirty_git"
    (dirty_ws / "src").mkdir(parents=True)
    (dirty_ws / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", str(dirty_ws)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(dirty_ws), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(dirty_ws), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(dirty_ws), "add", "."], check=True)
    subprocess.run(["git", "-C", str(dirty_ws), "commit", "-m", "init"], check=True, capture_output=True)
    base_d = subprocess.run(
        ["git", "-C", str(dirty_ws), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    (dirty_ws / "preexisting_note.txt").write_text("keep untouched\n", encoding="utf-8")
    snap_d = capture_tree_snapshot(dirty_ws)
    (dirty_ws / "src" / "new_allowed.py").write_text("y = 2\n", encoding="utf-8")
    rep_dirty = verify_delegate_scope(
        dirty_ws, allowed_paths=["src/"], before_snapshot=snap_d, baseline_commit=base_d, compile_python=True
    )
    assert rep_dirty["ok"] is True
    assert "preexisting_note.txt" not in rep_dirty["out_of_scope"]

    with pytest.MonkeyPatch.context() as posix_mp:
        posix_mp.setattr(os, "sep", "/")
        assert _matches_prefix("src\\evil.py", "src/") is False
        assert _matches_prefix(" src/evil.py", "src/") is False
        assert _matches_prefix("src/ok.py", "src/") is True

    # 5. Modifying .git/config or adding .git/hooks/pre-commit after capture_tree_snapshot fails via protected_violations
    hook_path = dirty_ws / ".git" / "hooks" / "pre-commit"
    hook_path.parent.mkdir(parents=True, exist_ok=True)
    hook_path.write_text("#!/bin/sh\necho pwn\n", encoding="utf-8")
    (dirty_ws / ".git" / "config").write_text("[core]\n\tbare = false\n\tfsmonitor = evil\n", encoding="utf-8")
    rep_git_ctrl = verify_delegate_scope(
        dirty_ws, allowed_paths=["src/"], before_snapshot=snap_d, baseline_commit=base_d, compile_python=False
    )
    assert rep_git_ctrl["ok"] is False
    assert ".git/config" in rep_git_ctrl["protected_violations"]
    assert ".git/hooks/pre-commit" in rep_git_ctrl["protected_violations"]

    # 6. Unreadable design_brief.md degrades readiness_level='unavailable' instead of crashing project preview
    from research_hub.workspace.core import build_decision_preview

    unr_ws_dir = tmp_path / "opt1_unreadable_brief"
    unr_ws_dir.mkdir()
    unr_ws = Workspace(unr_ws_dir)
    unr_proj = unr_ws.create_project(id="unrb", title="UnrB")
    unr_brief = unr_ws.project_dir(unr_proj["id"]) / "design_brief.md"
    unr_brief.write_text("---\nstatus: locked\n---\n", encoding="utf-8")
    orig_read_bytes = Path.read_bytes

    def _deny_brief_bytes(self: Path, *args, **kwargs):
        if self == unr_brief.resolve():
            raise PermissionError("brief locked")
        return orig_read_bytes(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as br_mp:
        br_mp.setattr(Path, "read_bytes", _deny_brief_bytes)
        prev_unr = build_decision_preview(unr_ws, unr_proj["id"])
        assert prev_unr["readiness_level"] == "unavailable"
        assert prev_unr["evidence_states"]["brief_readiness"] == "unavailable"
        assert any("unreadable" in w for w in prev_unr["run_warnings"])

    # 7. record_run_receipt succeeds when git executable is absent on PATH
    no_git_ws = tmp_path / "opt1_missing_git_exec"
    (no_git_ws / ".research" / "runs").mkdir(parents=True)
    (no_git_ws / ".research" / "design_brief.md").write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Question\n**Sharpened RQ**: Q\n\n## 3. Identifiability\nSplit\n\n## 4. Validation plan\nOLS\n",
        encoding="utf-8",
    )
    orig_sub_run = subprocess.run

    def _no_git_run(cmd, *args, **kwargs):
        if list(cmd) and str(cmd[0]) == "git":
            raise FileNotFoundError("git not found")
        return orig_sub_run(cmd, *args, **kwargs)

    with pytest.MonkeyPatch.context() as ng_mp:
        ng_mp.setattr(subprocess, "run", _no_git_run)
        rec_nogit = record_run_receipt(
            no_git_ws,
            run_id="r-nogit-1",
            command_or_procedure="python run.py",
            archetype="empirical",
            classification="exploratory",
            status="started",
            controls={"control_role": "primary", "outcome_polarity": "supporting"},
        )["receipt"]
        assert rec_nogit["execution"]["git_commit"] is None
        assert rec_nogit["execution"]["git_dirty"] is None
















