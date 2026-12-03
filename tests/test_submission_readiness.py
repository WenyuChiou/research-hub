"""Tests for Tier B opt-in Submission Readiness and explicit human waivers."""

from __future__ import annotations

import json
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from research_hub.cli import main as cli_main
from research_hub.workspace.actions import ActionService
from research_hub.workspace.core import Workspace, WorkspaceError, digest, file_hash
from research_hub.workspace.readiness import (
    assess_submission_readiness,
    record_submission_waiver,
    remove_submission_waiver,
)
from research_hub.workspace.tasks import TaskService, _LOCAL_HUMAN
from research_hub.workspace.server import WorkspaceServer
from research_hub.workspace.writing import PREFIX, SCRIPTS, WritingAdapter


def _build_minimal_adapter(root):
    files_content: dict[str, str] = {}
    template = {
        "schema_version": "1.1",
        "project": {"id": "", "title": "", "archetype": "empirical"},
        "artifacts": [],
        "authority_sources": [],
        "contract": {"gap": "", "task": "", "outcomes": [], "questions": [], "contribution": "", "nonclaims": []},
        "alignment": [],
        "sections": [],
        "review_rounds": [],
        "release": {"status": "WORKING", "candidate_artifact_ids": []},
    }
    files_content[PREFIX + "assets/manuscript_state_template.json"] = json.dumps(template)
    operations = {}
    for op_name, script_name in SCRIPTS.items():
        rel = PREFIX + "scripts/" + script_name
        files_content[rel] = "import json\nprint(json.dumps({'status': 'PASS'}))\n"
        operations[op_name] = {"script": rel}
    files_hashes = {}
    for rel, text in files_content.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
        files_hashes[rel] = file_hash(target)
    manifest = {
        "schema_version": 1,
        "id": "academic-writing-skills",
        "adapter_version": "1.0.0",
        "entrypoints": {"state_template": PREFIX + "assets/manuscript_state_template.json"},
        "operations": operations,
        "files": files_hashes,
    }
    (root / "adapter.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return WritingAdapter(root)


def _write_run_receipt(ws: Workspace, project_id: str, run_id: str) -> str:
    from research_hub.run_provenance import record_run_receipt

    in_file = ws.root / "train.csv"
    if not in_file.exists():
        in_file.write_text("hh,y\n1,0\n2,1\n", encoding="utf-8")
    out_file = ws.root / f"{run_id}_out.csv"
    out_file.write_text("x,y\n1,2\n", encoding="utf-8")
    res = record_run_receipt(
        ws.root,
        project_id=project_id,
        run_id=run_id,
        command_or_procedure="python scripts/run_eval.py",
        archetype="empirical",
        primary_endpoint="r2",
        seed=42,
        n_repeats=5,
        inputs=[{"path": "train.csv", "split_role": "test", "entity_key": "hh", "temporal_cutoff": "2024-12-31"}],
        controls={"control_role": "primary", "outcome_polarity": "supporting"},
        outputs=[{"path": f"{run_id}_out.csv", "metric_summary": "R2=0.84"}],
    )
    return file_hash(ws.project_dir(project_id) / "runs" / f"{run_id}.json")


def _setup_ready_project(tmp_path, monkeypatch):
    adapter = _build_minimal_adapter(tmp_path / "bundle")
    monkeypatch.setenv("RESEARCH_HUB_WRITING_ADAPTER", str(adapter.root))
    ws = Workspace(tmp_path / "ws")
    ws.create_project(id="p1", title="Ready Project", archetype="empirical")

    brief_path = ws.project_dir("p1") / "design_brief.md"
    brief_path.parent.mkdir(parents=True, exist_ok=True)
    brief_path.write_text(
        "---\nstatus: locked\nplaceholder_segments: []\n---\n\n"
        "## 1. Question\n**Sharpened RQ**: Does model beat baseline?\n"
        "**Falsification condition**: R2 gain < 0.05.\n\n"
        "## 3. Identifiability\nHeld-out basin split.\n\n"
        "## 4. Validation plan\nBaseline comparison.\n",
        encoding="utf-8",
    )
    run_sha = _write_run_receipt(ws, "p1", "run-001")

    ms = ws.root / "manuscript.md"
    ms.write_text("# 1 Introduction\n\nConfirmed claim.\n", encoding="utf-8")
    ws.register_artifact("p1", path="manuscript.md", role="main_manuscript")

    bib = ws.root / "refs.bib"
    bib.write_text("@article{k2025, title={Test}, author={Doe}, year={2025}}\n", encoding="utf-8")
    ws.register_artifact("p1", path="refs.bib", role="evidence")

    paper_dir = ws.project_dir("p1") / ".paper"
    paper_dir.mkdir(parents=True, exist_ok=True)
    (paper_dir / "claims.yml").write_text(
        "claims:\n"
        "  - id: C1\n"
        "    text: Confirmed claim.\n"
        "    status: supported\n"
        "    evidence_type: run_receipt\n"
        "    execution_status: completed\n"
        "    scientific_outcome: supporting\n"
        "    evidence_artifacts:\n"
        "      - .research/projects/p1/runs/run-001.json\n"
        "    artifact_digests:\n"
        f"      .research/projects/p1/runs/run-001.json: {run_sha}\n"
        "    run_ids:\n"
        "      - run-001\n",
        encoding="utf-8",
    )
    (paper_dir / "figures.yml").write_text("figures: []\ntables: []\n", encoding="utf-8")

    adapter.bind(ws, "p1")

    tasks = TaskService(ws)
    t = tasks.create("p1", operation="review")
    cand = ws.root / "candidate.md"
    cand.write_text("# 1 Introduction\n\nConfirmed claim.\n", encoding="utf-8")
    t = tasks.import_result(
        t["id"],
        prose="Review candidate",
        artifacts=[{"path": "candidate.md", "sha256": file_hash(cand)}],
        input_hash=digest(t["request"]),
    )
    tasks.decide(
        t["id"],
        outcome="accept",
        actor="Wenyu",
        rationale="Accepted candidate",
        action_hash=t["action_hash"],
        proof=_LOCAL_HUMAN,
    )
    return ws, t["id"]


def test_readiness_passes_when_all_five_pillars_clean_and_remains_readonly(tmp_path, monkeypatch):
    ws, task_id = _setup_ready_project(tmp_path, monkeypatch)
    waivers_path = ws.project_dir("p1") / "submission_waivers.json"
    assert not waivers_path.exists()

    report = assess_submission_readiness(ws, "p1")
    assert report["ok"] is True
    assert report["verdict"] == "ready"
    assert report["blocking_count"] == 0
    assert report["warning_count"] == 0
    assert report["waived_count"] == 0
    assert report["publication_authorized"] is False
    assert report["semantic_acceptance"] == "not_performed"
    assert {c["category"] for c in report["checks"]} == {
        "manuscript_binding",
        "delivery_candidates",
        "paper_memory",
        "bibliography",
        "run_receipts",
    }
    assert not waivers_path.exists()

    # Tier B never alters Tier A prepare_delivery()
    action = ActionService(ws).prepare_delivery("p1", task_ids=[task_id])
    assert action["status"] == "awaiting_human"


def test_readiness_detects_all_pillar_blocks_and_warnings(tmp_path, monkeypatch):
    ws, _ = _setup_ready_project(tmp_path, monkeypatch)

    # 1. Stale manuscript_state.json & gap/rejected residual in .paper/
    paper_dir = ws.project_dir("p1") / ".paper"
    (paper_dir / "claims.yml").write_text(
        "claims:\n"
        "  - id: C1\n"
        "    text: Old claim.\n"
        "    status: rejected\n"
        "  - id: C2\n"
        "    text: Unresolved claim.\n"
        "    status: gap\n"
        "    gap_reason: Pending validation\n"
        "    run_ids:\n"
        "      - missing-run-999\n",
        encoding="utf-8",
    )
    (paper_dir / "figures.yml").write_text(
        "figures:\n"
        "  - id: F1\n"
        "    caption: Fig 1\n"
        "    supports_claims: [C1]\n"
        "tables: []\n",
        encoding="utf-8",
    )

    # 2. Unverified + abstract-only source fragility
    ws.add_record(
        "p1",
        kind="source",
        data={
            "title": "Abstract-only source",
            "locator": "https://doi.org/10.1000/test",
            "doi": "10.1000/test",
            "reading_scope": "abstract-only",
        },
    )

    # 3. Mutate registered artifact so manuscript inputs & delivery become stale
    (ws.root / "manuscript.md").write_text("# 1 Introduction\n\nMutated without re-register.\n", encoding="utf-8")

    report = assess_submission_readiness(ws, "p1")
    assert report["verdict"] == "not_ready"
    assert report["blocking_count"] >= 4
    by_id = {c["id"]: c for c in report["checks"]}
    assert by_id["manuscript.inputs_current"]["status"] == "block"
    assert by_id["delivery.candidates"]["status"] == "block"
    assert by_id["paper_memory.validation"]["status"] == "block"
    assert by_id["paper_memory.unresolved_gaps"]["status"] == "block"
    assert by_id["bibliography.evidence_fragility"]["status"] == "warn"


def test_submission_waivers_require_human_and_invalidate_on_snapshot_drift(tmp_path, monkeypatch, capsys):
    ws, _ = _setup_ready_project(tmp_path, monkeypatch)
    # Introduce one waivable blocker: status: gap claim
    paper_dir = ws.project_dir("p1") / ".paper"
    (paper_dir / "claims.yml").write_text(
        "claims:\n"
        "  - id: C2\n"
        "    text: Gap claim.\n"
        "    status: gap\n"
        "    gap_reason: Discussed in limitations\n",
        encoding="utf-8",
    )
    WritingAdapter(tmp_path / "bundle").rebind(ws, "p1")
    # Re-create fresh accepted task after rebind
    tasks = TaskService(ws)
    t = tasks.create("p1", operation="review")
    cand = ws.root / "candidate2.md"
    cand.write_text("# 1 Introduction\n\nUpdated.\n", encoding="utf-8")
    t = tasks.import_result(
        t["id"],
        prose="Updated review",
        artifacts=[{"path": "candidate2.md", "sha256": file_hash(cand)}],
        input_hash=digest(t["request"]),
    )
    tasks.decide(
        t["id"],
        outcome="accept",
        actor="Wenyu",
        rationale="Accepted",
        action_hash=t["action_hash"],
        proof=_LOCAL_HUMAN,
    )

    initial = assess_submission_readiness(ws, "p1")
    assert initial["verdict"] == "not_ready"
    assert initial["blocking_count"] == 1
    fp = initial["snapshot_fingerprint"]

    # Non-human waiver rejected
    with pytest.raises(WorkspaceError) as exc:
        record_submission_waiver(
            ws, "p1", check_id="paper_memory.unresolved_gaps", actor="agent", rationale="skip"
        )
    assert exc.value.code == "human_required"

    # Server HTTP route requires X-Human-Token
    server = WorkspaceServer(ws.root, port=0, human=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        get_res = json.load(urlopen(f"{base}/api/v1/projects/p1/submission-readiness", timeout=5))
        assert get_res["snapshot_fingerprint"] == fp

        unauth_req = Request(
            f"{base}/api/v1/projects/p1/submission-waiver",
            data=json.dumps({
                "check_id": "paper_memory.unresolved_gaps",
                "actor": "Wenyu",
                "rationale": "Explained in limitations",
                "snapshot_fingerprint": fp,
            }).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf},
        )
        with pytest.raises(HTTPError) as http_exc:
            urlopen(unauth_req, timeout=5)
        assert http_exc.value.code == 403
        assert json.loads(http_exc.value.read().decode("utf-8"))["code"] == "human_required"

        # Stale fingerprint rejected
        stale_req = Request(
            f"{base}/api/v1/projects/p1/submission-waiver",
            data=json.dumps({
                "check_id": "paper_memory.unresolved_gaps",
                "actor": "Wenyu",
                "rationale": "Explained in limitations",
                "snapshot_fingerprint": "0" * 64,
            }).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-CSRF-Token": server.csrf,
                "X-Human-Token": server.human,
            },
        )
        with pytest.raises(HTTPError) as stale_http:
            urlopen(stale_req, timeout=5)
        assert stale_http.value.code == 400
        assert json.loads(stale_http.value.read().decode("utf-8"))["code"] == "stale_input"

        # Valid human waiver yields ready_with_waivers
        ok_req = Request(
            f"{base}/api/v1/projects/p1/submission-waiver",
            data=json.dumps({
                "check_id": "paper_memory.unresolved_gaps",
                "actor": "Wenyu",
                "rationale": "Explained in limitations",
                "snapshot_fingerprint": fp,
            }).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-CSRF-Token": server.csrf,
                "X-Human-Token": server.human,
            },
        )
        ok_res = json.load(urlopen(ok_req, timeout=5))
        assert ok_res["ok"] is True
        assert ok_res["readiness"]["verdict"] == "ready_with_waivers"
        assert ok_res["readiness"]["waived_count"] == 1
        assert ok_res["readiness"]["blocking_count"] == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    # Mutating workspace inputs invalidates waiver into stale warning instead of silent override
    ws.add_record("p1", kind="question", data={"text": "New question after waiver?"})
    drifted = assess_submission_readiness(ws, "p1")
    assert drifted["snapshot_fingerprint"] != fp
    assert drifted["verdict"] == "not_ready"
    assert drifted["waived_count"] == 0
    assert any(w["status"] == "stale" for w in drifted["waivers"])
    assert any(c["id"] == "waiver.stale.paper_memory.unresolved_gaps" and c["status"] == "warn" for c in drifted["checks"])

    # Remove waiver cleanly
    removed = remove_submission_waiver(ws, "p1", check_id="paper_memory.unresolved_gaps", proof=_LOCAL_HUMAN)
    assert removed["readiness"]["waivers"] == []

    # CLI read-only assessment & non-TTY waiver rejection
    assert cli_main(["project", "submission-readiness", "--root", str(ws.root), "--project", "p1", "--json"]) == 0
    cli_report = json.loads(capsys.readouterr().out)
    assert cli_report["verdict"] == "not_ready"
    assert cli_main([
        "project", "submission-waiver",
        "--root", str(ws.root), "--project", "p1",
        "--check-id", "paper_memory.unresolved_gaps",
        "--actor", "Wenyu", "--rationale", "non-tty",
    ]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "human_required"


def test_readiness_validates_figures_with_claims_folds_screening_and_detects_stale_byte_drift(
    tmp_path, monkeypatch
):
    ws, _ = _setup_ready_project(tmp_path, monkeypatch)

    # 1. Both claims.yml AND broken figures.yml present -> figures.yml validation must NOT be skipped
    paper_dir = ws.project_dir("p1") / ".paper"
    (paper_dir / "figures.yml").write_text(
        "figures:\n  - id: F1\n    caption: Missing file\n    file: figures/does-not-exist.png\n    supports_claims: [C1]\n",
        encoding="utf-8",
    )
    fig_report = assess_submission_readiness(ws, "p1")
    fig_by_id = {c["id"]: c for c in fig_report["checks"]}
    assert fig_by_id["paper_memory.validation"]["status"] == "block"

    # Restore clean figures.yml
    (paper_dir / "figures.yml").write_text("figures: []\ntables: []\n", encoding="utf-8")

    # 2. Screening fold uses latest decision per source_id: exclude -> include keeps source active
    src = ws.add_record(
        "p1",
        kind="source",
        data={
            "title": "Re-included abstract-only source",
            "locator": "https://doi.org/10.1000/reinclude",
            "doi": "10.1000/reinclude",
            "reading_scope": "abstract-only",
        },
    )
    ws.add_record(
        "p1",
        kind="screening",
        data={"source_id": src["id"], "decision": "exclude", "rationale": "Initial exclude"},
    )
    ws.add_record(
        "p1",
        kind="screening",
        data={"source_id": src["id"], "decision": "include", "rationale": "Re-included on full review"},
    )
    screen_report = assess_submission_readiness(ws, "p1")
    screen_by_id = {c["id"]: c for c in screen_report["checks"]}
    assert screen_by_id["bibliography.evidence_fragility"]["status"] == "warn"
    assert screen_by_id["bibliography.evidence_fragility"]["metrics"]["active_sources"] == 1

    # 3. Editing an already-stale registered artifact changes snapshot_fingerprint & invalidates active waiver
    (ws.root / "manuscript.md").write_text("# 1 Introduction\n\nFirst stale edit.\n", encoding="utf-8")
    stale_first = assess_submission_readiness(ws, "p1")
    fp_first = stale_first["snapshot_fingerprint"]
    record_submission_waiver(
        ws,
        "p1",
        check_id="manuscript.inputs_current",
        actor="Wenyu",
        rationale="Reviewed first stale edit",
        snapshot_fingerprint=fp_first,
        proof=_LOCAL_HUMAN,
    )
    (ws.root / "manuscript.md").write_text("# 1 Introduction\n\nSecond unreviewed stale edit.\n", encoding="utf-8")
    stale_second = assess_submission_readiness(ws, "p1")
    assert stale_second["snapshot_fingerprint"] != fp_first
    assert any(w["status"] == "stale" and w["check_id"] == "manuscript.inputs_current" for w in stale_second["waivers"])
    assert any(c["id"] == "waiver.stale.manuscript.inputs_current" and c["status"] == "warn" for c in stale_second["checks"])


def test_cli_submission_waiver_interactive_pins_snapshot_and_removes_cleanly(tmp_path, monkeypatch, capsys):
    ws, _ = _setup_ready_project(tmp_path, monkeypatch)
    (ws.root / "manuscript.md").write_text("# 1 Introduction\n\nMutated.\n", encoding="utf-8")
    initial = assess_submission_readiness(ws, "p1")

    class _Tty:
        def isatty(self):
            return True

        def write(self, s):
            return len(s)

        def flush(self):
            pass

    monkeypatch.setattr("sys.stdin", _Tty())
    monkeypatch.setattr("sys.stderr", _Tty())
    inputs = iter(["manuscript.inputs_current", "manuscript.inputs_current"])
    monkeypatch.setattr("builtins.input", lambda: next(inputs))

    assert cli_main([
        "project", "submission-waiver",
        "--root", str(ws.root), "--project", "p1",
        "--check-id", "manuscript.inputs_current",
        "--action", "record",
        "--actor", "Wenyu", "--rationale", "Reviewed edit",
    ]) == 0
    rec_out = json.loads(capsys.readouterr().out)
    assert rec_out["ok"] is True
    assert rec_out["waiver"]["snapshot_fingerprint"] == initial["snapshot_fingerprint"]

    assert cli_main([
        "project", "submission-waiver",
        "--root", str(ws.root), "--project", "p1",
        "--check-id", "manuscript.inputs_current",
        "--action", "remove",
    ]) == 0
    rem_out = json.loads(capsys.readouterr().out)
    assert rem_out["ok"] is True
    assert rem_out["action"] == "removed"


def test_waiver_invalidates_on_unregistered_stale_task_candidate_redrift(tmp_path, monkeypatch):
    ws, _ = _setup_ready_project(tmp_path, monkeypatch)
    cand = ws.root / "candidate.md"
    cand.write_text("# 1 Introduction\n\nFirst stale candidate edit.\n", encoding="utf-8")

    stale_first = assess_submission_readiness(ws, "p1")
    fp_first = stale_first["snapshot_fingerprint"]
    by_id_first = {c["id"]: c for c in stale_first["checks"]}
    assert by_id_first["delivery.candidates"]["status"] == "block"

    record_submission_waiver(
        ws,
        "p1",
        check_id="delivery.candidates",
        actor="Wenyu",
        rationale="Reviewed first stale candidate edit",
        snapshot_fingerprint=fp_first,
        proof=_LOCAL_HUMAN,
    )
    waived = assess_submission_readiness(ws, "p1")
    assert {c["id"]: c["status"] for c in waived["checks"]}["delivery.candidates"] == "waived"

    # Mutate the unregistered task candidate file again while freshness stays 'stale'.
    cand.write_text("# 1 Introduction\n\nSecond unreviewed stale candidate edit.\n", encoding="utf-8")
    stale_second = assess_submission_readiness(ws, "p1")
    assert stale_second["snapshot_fingerprint"] != fp_first
    assert {c["id"]: c["status"] for c in stale_second["checks"]}["delivery.candidates"] == "block"
    assert any(w["status"] == "stale" and w["check_id"] == "delivery.candidates" for w in stale_second["waivers"])
    assert any(c["id"] == "waiver.stale.delivery.candidates" and c["status"] == "warn" for c in stale_second["checks"])


def test_waiver_invalidates_on_unregistered_figure_file_redrift(tmp_path, monkeypatch):
    ws, _ = _setup_ready_project(tmp_path, monkeypatch)
    fig_path = ws.root / "figs" / "f1.png"
    fig_path.parent.mkdir(parents=True, exist_ok=True)
    fig_path.write_bytes(b"png-bytes-v1")

    paper_dir = ws.project_dir("p1") / ".paper"
    (paper_dir / "figures.yml").write_text(
        "figures:\n"
        "  - id: F1\n"
        "    caption: Fig 1\n"
        "    file: figs/f1.png\n"
        f"    figure_sha256: {'0' * 64}\n"
        "    supports_claims: [C1]\n"
        "tables: []\n",
        encoding="utf-8",
    )

    first = assess_submission_readiness(ws, "p1")
    fp_first = first["snapshot_fingerprint"]
    assert {c["id"]: c["status"] for c in first["checks"]}["paper_memory.validation"] == "block"

    record_submission_waiver(
        ws,
        "p1",
        check_id="paper_memory.validation",
        actor="Wenyu",
        rationale="Reviewed figure mismatch temporarily",
        snapshot_fingerprint=fp_first,
        proof=_LOCAL_HUMAN,
    )

    # Mutate unregistered figure bytes without modifying figures.yml.
    fig_path.write_bytes(b"png-bytes-v2-unreviewed")
    second = assess_submission_readiness(ws, "p1")
    assert second["snapshot_fingerprint"] != fp_first
    assert {c["id"]: c["status"] for c in second["checks"]}["paper_memory.validation"] == "block"
    assert any(w["status"] == "stale" and w["check_id"] == "paper_memory.validation" for w in second["waivers"])
    assert any(c["id"] == "waiver.stale.paper_memory.validation" and c["status"] == "warn" for c in second["checks"])


def test_readiness_handles_malformed_claims_yaml_without_typeerror(tmp_path, monkeypatch):
    ws, _ = _setup_ready_project(tmp_path, monkeypatch)
    claims_path = ws.project_dir("p1") / ".paper" / "claims.yml"

    claims_path.write_text("claims: 1\n", encoding="utf-8")
    report_top = assess_submission_readiness(ws, "p1")
    assert report_top["verdict"] == "not_ready"
    assert {c["id"]: c["status"] for c in report_top["checks"]}["paper_memory.validation"] == "block"

    claims_path.write_text(
        "claims:\n"
        "  - id: C1\n"
        "    text: Bad ev\n"
        "    status: supported\n"
        "    evidence_artifacts: 1\n",
        encoding="utf-8",
    )
    report_nested = assess_submission_readiness(ws, "p1")
    assert report_nested["verdict"] == "not_ready"
    assert {c["id"]: c["status"] for c in report_nested["checks"]}["paper_memory.validation"] == "block"
