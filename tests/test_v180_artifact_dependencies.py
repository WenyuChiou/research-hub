"""Tests for v1.8.0 artifact_dependencies DAG, transitive stale propagation, readiness, CLI, and REST."""

from __future__ import annotations

import json
import threading
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace

import pytest

from research_hub.mcp_server import workspace_project
from research_hub.workspace.cli import dispatch_workspace
from research_hub.workspace.core import Workspace, WorkspaceError
from research_hub.workspace.readiness import assess_submission_readiness, record_submission_waiver
from research_hub.workspace.server import WorkspaceServer
from research_hub.workspace.service import WorkspaceService
from research_hub.workspace.tasks import _LOCAL_HUMAN


def test_dependency_dag_and_transitive_stale_propagation(tmp_path: Path):
    root = tmp_path / "ws"
    ws = Workspace(root)
    ws.create_project(id="p1", title="Lineage Test")

    (root / "data.csv").write_text("x,y\n1,2\n", encoding="utf-8")
    (root / "fig1.png").write_bytes(b"PNGv1")
    (root / "paper.md").write_text("# Draft\n", encoding="utf-8")

    a_data = ws.register_artifact("p1", path="data.csv", role="analysis")["id"]
    a_fig = ws.register_artifact("p1", path="fig1.png", role="figure")["id"]
    a_ms = ws.register_artifact("p1", path="paper.md", role="main_manuscript")["id"]
    s1 = ws.add_record("p1", kind="source", data={"title": "Ref 1", "locator": "https://example.org/1", "reading_scope": "full-text"})["id"]
    c1 = ws.add_record("p1", kind="claim", data={"text": "Data supports fig", "source_ids": [s1], "claim_level": "abstract"})["id"]

    # Self-edge rejected
    with pytest.raises(WorkspaceError, match="Self-dependency"):
        ws.add_dependency(
            "p1",
            upstream_kind="artifact",
            upstream_id=a_data,
            downstream_kind="artifact",
            downstream_id=a_data,
        )

    dep1 = ws.add_dependency(
        "p1",
        upstream_kind="artifact",
        upstream_id=a_data,
        downstream_kind="artifact",
        downstream_id=a_fig,
        relation="renders",
    )
    ws.add_dependency(
        "p1",
        upstream_kind="artifact",
        upstream_id=a_fig,
        downstream_kind="artifact",
        downstream_id=a_ms,
        relation="feeds",
    )
    ws.add_dependency(
        "p1",
        upstream_kind="artifact",
        upstream_id=a_data,
        downstream_kind="claim",
        downstream_id=c1,
        relation="supports",
    )

    # Cycle rejected (a_ms -> a_data creates a_data -> a_fig -> a_ms -> a_data)
    with pytest.raises(WorkspaceError, match="cycle"):
        ws.add_dependency(
            "p1",
            upstream_kind="artifact",
            upstream_id=a_ms,
            downstream_kind="artifact",
            downstream_id=a_data,
            relation="validates",
        )

    clean_impact = ws.compute_stale_impact("p1")
    assert clean_impact["has_stale"] is False
    assert clean_impact["dependency_count"] == 3

    # Modify upstream data.csv bytes -> transitive staleness hits fig1, paper.md, and claim
    (root / "data.csv").write_text("x,y\n1,999\n", encoding="utf-8")
    stale_impact = ws.compute_stale_impact("p1")
    assert stale_impact["has_stale"] is True
    assert a_data in stale_impact["stale_artifact_ids"]
    assert a_fig in stale_impact["stale_artifact_ids"]
    assert a_ms in stale_impact["stale_artifact_ids"]
    assert c1 in stale_impact["stale_claim_ids"]
    assert "main_manuscript" in stale_impact["stale_manuscript_ids"]

    snap = ws.snapshot("p1")
    assert snap["stale_impact"]["has_stale"] is True
    assert any(w.startswith("Downstream items need review:") for w in snap["warnings"])

    # Remove edge cleanly
    ws.remove_dependency("p1", dep1["id"])
    assert len(ws.list_dependencies("p1")) == 2


def test_readiness_gates_waiver_invalidation_and_rest_cli_mcp(tmp_path: Path, capsys):
    root = tmp_path / "ws"
    ws = Workspace(root)
    ws.create_project(id="p1", title="REST & Readiness Test")
    (root / "data.csv").write_text("a\n1\n", encoding="utf-8")
    (root / "fig.png").write_bytes(b"PNG")
    a_data = ws.register_artifact("p1", path="data.csv", role="analysis")["id"]
    a_fig = ws.register_artifact("p1", path="fig.png", role="figure")["id"]
    src_meta = ws.add_record("p1", kind="source", data={"title": "Meta", "locator": "https://example.org/m", "reading_scope": "metadata-only"})["id"]
    ws.add_record("p1", kind="claim", data={"text": "Bad claim", "source_ids": [src_meta], "claim_level": "full-text"})

    ws.add_dependency(
        "p1",
        upstream_kind="artifact",
        upstream_id=a_data,
        downstream_kind="figure",
        downstream_id=a_fig,
        relation="renders",
    )

    rep = assess_submission_readiness(ws, "p1")
    cats = {c["category"] for c in rep["checks"]}
    assert {"stage_gates", "lineage"}.issubset(cats)
    cg_check = next(c for c in rep["checks"] if c["id"] == "stage_gates.claim_grounding")
    assert cg_check["status"] == "block"

    # Mutating data.csv marks lineage stale and changes snapshot_fingerprint (waiver invalidates)
    waived = record_submission_waiver(
        ws,
        "p1",
        check_id="stage_gates.claim_grounding",
        actor="Wenyu",
        rationale="Testing waiver",
        snapshot_fingerprint=rep["snapshot_fingerprint"],
        proof=_LOCAL_HUMAN,
    )
    assert any(w["status"] == "active" for w in waived["readiness"]["waivers"])

    (root / "data.csv").write_text("a\n2\n", encoding="utf-8")
    rep_after = assess_submission_readiness(ws, "p1")
    lin_check = next(c for c in rep_after["checks"] if c["id"] == "lineage.stale_dependencies")
    assert lin_check["status"] == "warn"
    assert any(c["id"] == "waiver.stale.stage_gates.claim_grounding" for c in rep_after["checks"])

    # MCP roundtrip
    mcp_gates = workspace_project(str(root), "gates", {"project_id": "p1"})
    assert mcp_gates["ok"] is True
    assert mcp_gates["claim_grounding"]["status"] == "block"

    # CLI dispatch
    rc = dispatch_workspace(SimpleNamespace(command="project", workspace_operation="gates", root=str(root), project="p1", json=True))
    assert rc == 0
    capsys.readouterr()

    # REST GET/POST verification
    server = WorkspaceServer(root, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        conn = HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
        conn.request("GET", "/api/v1/projects/p1/gates")
        r1 = conn.getresponse()
        assert r1.status == 200
        assert json.loads(r1.read().decode("utf-8"))["claim_grounding"]["status"] == "block"

        conn.request("GET", "/api/v1/projects/p1/dependencies")
        r2 = conn.getresponse()
        assert r2.status == 200
        deps_body = json.loads(r2.read().decode("utf-8"))
        assert len(deps_body["dependencies"]) == 1
        assert deps_body["stale_impact"]["has_stale"] is True

        conn.request("GET", "/api/v1/projects/p1/decision-preview")
        r3 = conn.getresponse()
        assert r3.status == 200
        assert "stale_impact" in json.loads(r3.read().decode("utf-8"))["preview"]

        dep_id = deps_body["dependencies"][0]["id"]
        conn.request(
            "POST",
            "/api/v1/projects/p1/dependencies",
            body=json.dumps({"action": "remove", "dependency_id": dep_id}),
            headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf},
        )
        r4 = conn.getresponse()
        assert r4.status == 200
        assert json.loads(r4.read().decode("utf-8"))["dependencies"] == []

        # Malformed POST payloads return HTTP 400 cleanly instead of crashing
        conn.request(
            "POST",
            "/api/v1/projects/p1/dependencies",
            body=json.dumps({"action": "remove"}),
            headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf},
        )
        r5 = conn.getresponse()
        assert r5.status == 400
        r5.read()

        conn.request(
            "POST",
            "/api/v1/projects/p1/dependencies",
            body=json.dumps({"upstream_kind": "figure", "upstream_id": "   ", "downstream_kind": "manuscript", "downstream_id": "m1"}),
            headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf},
        )
        r6 = conn.getresponse()
        assert r6.status == 400
        r6.read()
    finally:
        server.shutdown()
        server.server_close()


def test_corrupt_manuscript_superseded_and_source_evidence_staleness(tmp_path: Path):
    root = tmp_path / "ws"
    ws = Workspace(root)
    ws.create_project(id="p1", title="Edge Lineage")

    # Empty whitespace IDs rejected
    with pytest.raises(WorkspaceError):
        ws.add_dependency(
            "p1",
            upstream_kind="figure",
            upstream_id="   ",
            downstream_kind="manuscript",
            downstream_id="main_manuscript",
        )

    # Corrupt manuscript_state.json never crashes compute_stale_impact or readiness
    ms_path = ws.project_dir("p1") / "manuscript_state.json"
    ms_path.write_text("{corrupt json", encoding="utf-8")
    impact = ws.compute_stale_impact("p1")
    assert impact["has_stale"] is True
    assert any(n["id"] == "manuscript_state" for n in impact["stale_nodes"])
    rep = assess_submission_readiness(ws, "p1")
    assert rep["ok"] is True

    # Source -> evidence artifact mutation propagates staleness to claim
    ev_file = root / "evidence.txt"
    ev_file.write_text("v1", encoding="utf-8")
    src = ws.add_record("p1", kind="source", data={"title": "Src", "locator": "evidence.txt", "reading_scope": "full-text"})["id"]
    ws.register_artifact("p1", path="evidence.txt", role="evidence", source_record_id=src)
    clm = ws.add_record("p1", kind="claim", data={"text": "Bounded claim", "source_ids": [src], "claim_level": "abstract"})["id"]

    # Superseded artifact propagates staleness to dependents
    (root / "v1.csv").write_text("a\n1\n", encoding="utf-8")
    (root / "fig.png").write_bytes(b"PNG")
    a1 = ws.register_artifact("p1", path="v1.csv", role="analysis")["id"]
    fig = ws.register_artifact("p1", path="fig.png", role="figure")["id"]
    ws.add_dependency(
        "p1",
        upstream_kind="artifact",
        upstream_id=a1,
        downstream_kind="figure",
        downstream_id=fig,
        relation="renders",
    )
    (root / "v1.csv").write_text("a\n2\n", encoding="utf-8")
    ws.register_artifact("p1", path="v1.csv", role="analysis")  # supersedes a1

    ev_file.write_text("v2", encoding="utf-8")
    stale_after = ws.compute_stale_impact("p1")
    assert a1 in stale_after["stale_artifact_ids"]
    assert fig in stale_after["stale_figure_ids"]
    assert clm in stale_after["stale_claim_ids"]

    # Bidirectional alias propagation: (figure, fig2) <-> (artifact, fig2) -> manuscript
    (root / "src_data.csv").write_text("v1", encoding="utf-8")
    (root / "fig2.png").write_bytes(b"PNG2")
    (root / "paper.tex").write_text("\\section{Intro}", encoding="utf-8")
    d_art = ws.register_artifact("p1", path="src_data.csv", role="analysis")["id"]
    f2_art = ws.register_artifact("p1", path="fig2.png", role="figure")["id"]
    ms_art = ws.register_artifact("p1", path="paper.tex", role="main_manuscript")["id"]
    ws.add_dependency("p1", upstream_kind="artifact", upstream_id=d_art, downstream_kind="figure", downstream_id=f2_art)
    ws.add_dependency("p1", upstream_kind="artifact", upstream_id=f2_art, downstream_kind="manuscript", downstream_id=ms_art)
    # Unchanged main_manuscript -> downstream edge stays fresh even when manuscript_state.json exists
    (root / "note.md").write_text("unchanged", encoding="utf-8")
    note_art = ws.register_artifact("p1", path="note.md", role="evidence")["id"]
    ws.add_dependency("p1", upstream_kind="manuscript", upstream_id="main_manuscript", downstream_kind="artifact", downstream_id=note_art)
    assert note_art not in ws.compute_stale_impact("p1")["stale_artifact_ids"]

    # Mutating src_data must propagate through figure:f2 <-> artifact:f2 -> manuscript:ms_art
    (root / "src_data.csv").write_text("v2", encoding="utf-8")
    alias_impact = ws.compute_stale_impact("p1")
    assert ms_art in alias_impact["stale_manuscript_ids"]
