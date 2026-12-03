"""Tests for academic-writing-skills v1.8.0 WritingAdapter extensions."""

from __future__ import annotations

import json
import os
from pathlib import Path
import threading
from urllib.request import Request, urlopen
import zipfile

import pytest

from research_hub.cli import main as cli_main
from research_hub.workspace.core import Workspace, WorkspaceError, file_hash
from research_hub.workspace.server import WorkspaceServer
from research_hub.workspace.service import call_workspace
from research_hub.workspace.writing import PREFIX, SCRIPTS, WritingAdapter


def _build_v180_fixture_bundle(root: Path) -> WritingAdapter:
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
        files_content[rel] = (
            "import json, sys\n"
            f"print(json.dumps({{'status': 'PASS', 'operation': '{op_name}', 'argv': sys.argv[1:]}}))\n"
        )
        operations[op_name] = {"script": rel}
    for extra_name, body in {
        "init_writing_ledger.py": (
            "import json, sys\n"
            "print(json.dumps({'status': 'PASS', 'script': 'init_writing_ledger', 'argv': sys.argv[1:]}))\n"
        ),
        "audit_revision_triad.py": (
            "import json, sys\n"
            "print(json.dumps({'status': 'PASS', 'script': 'audit_revision_triad', 'argv': sys.argv[1:]}))\n"
        ),
        "run_scoped_manuscript_pass.py": (
            "import json, pathlib, sys\n"
            "argv = sys.argv[1:]\n"
            "wd = pathlib.Path(argv[argv.index('--workdir') + 1])\n"
            "wd.mkdir(parents=True, exist_ok=True)\n"
            "phase = 'VERIFIED' if '--verify-reply' in argv else 'ENVELOPE_READY'\n"
            "print(json.dumps({'status': phase, 'backend': 'envelope-only', 'argv': argv}))\n"
        ),
    }.items():
        files_content[PREFIX + "scripts/" + extra_name] = body

    files_hashes: dict[str, str] = {}
    for rel, text in files_content.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
        files_hashes[rel] = file_hash(target)

    manifest = {
        "schema_version": 1,
        "id": "academic-writing-skills",
        "adapter_version": "1.0.0",
        "skill_version": "1.8.0-fixture",
        "entrypoints": {"state_template": PREFIX + "assets/manuscript_state_template.json"},
        "operations": operations,
        "files": files_hashes,
    }
    (root / "adapter.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return WritingAdapter(root)


def _make_minimal_docx(path: Path, text: str = "Sample manuscript paragraph.") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body>"
        "</w:document>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("word/document.xml", doc_xml)


def test_audit_candidate_before_prose_diff_and_docx_mode(tmp_path, monkeypatch):
    adapter = _build_v180_fixture_bundle(tmp_path / "bundle")
    monkeypatch.setenv("RESEARCH_HUB_WRITING_ADAPTER", str(adapter.root))

    ws = Workspace(tmp_path / "ws")
    ws.create_project(id="p1", title="V180 Audit")
    docx_file = ws.root / "paper.docx"
    _make_minimal_docx(docx_file)
    ws.register_artifact("p1", path="paper.docx", role="main_manuscript")

    before_file = ws.root / "before.md"
    before_file.write_text("Old sentence.", encoding="utf-8")
    after_file = ws.root / "after.md"
    after_file.write_text("New sentence.", encoding="utf-8")

    cand_res = adapter.audit(ws, "p1", operation="candidate", candidate="after.md", before="before.md", prose_diff=True)
    assert cand_res["ok"] is True
    assert "before.md" in cand_res["checked_artifacts"]
    assert "after.md" in cand_res["checked_artifacts"]
    argv = cand_res["report"]["argv"]
    assert "--before" in argv
    assert "--prose-diff" in argv

    with pytest.raises(WorkspaceError) as escape_exc:
        adapter.audit(ws, "p1", operation="candidate", candidate="after.md", before="../outside.md")
    assert escape_exc.value.code == "unsafe_path"

    docx_res = adapter.audit(ws, "p1", operation="docx", docx_mode="clean-submission")
    assert docx_res["ok"] is True
    assert "--mode" in docx_res["report"]["argv"]
    assert "clean-submission" in docx_res["report"]["argv"]

    with pytest.raises(WorkspaceError):
        adapter.audit(ws, "p1", operation="docx", docx_mode="invalid-mode")


def test_init_ledger_triad_and_scoped_pass_via_adapter_http_and_cli(tmp_path, monkeypatch, capsys):
    adapter = _build_v180_fixture_bundle(tmp_path / "bundle")
    monkeypatch.setenv("RESEARCH_HUB_WRITING_ADAPTER", str(adapter.root))

    ws = Workspace(tmp_path / "ws")
    ws.create_project(id="p1", title="V180 Project")
    ms_md = ws.root / "manuscript.md"
    ms_md.write_text("# Introduction\n\nBaseline prose.\n", encoding="utf-8")
    ws.register_artifact("p1", path="manuscript.md", role="main_manuscript")
    clean_docx = ws.root / "clean_rev.docx"
    _make_minimal_docx(clean_docx, "Clean revision.")
    tracked_docx = ws.root / "tracked_rev.docx"
    _make_minimal_docx(tracked_docx, "Tracked revision.")
    resp_md = ws.root / "response.md"
    resp_md.write_text("# Response\n\nR1-C1: Revised.\n", encoding="utf-8")
    ws.register_artifact("p1", path="response.md", role="reviewer_response")
    companion_csv = ws.root / "metrics.csv"
    companion_csv.write_text("metric,val\nr2,0.85\n", encoding="utf-8")
    ws.register_artifact("p1", path="metrics.csv", role="evidence")

    # .paper/ authority is wired into scoped_pass
    paper_dir = ws.project_dir("p1") / ".paper"
    paper_dir.mkdir(parents=True, exist_ok=True)
    (paper_dir / "claims.yml").write_text("claims: []\n", encoding="utf-8")

    # Ledger: init, sync, record-rule
    init_res = adapter.init_ledger(ws, "p1", action="init", extended_outline=True, force=True)
    assert init_res["ok"] is True
    assert init_res["semantic_acceptance"] == "not_performed"
    assert "--init-ledger" in init_res["report"]["argv"]
    assert "--extended-outline" in init_res["report"]["argv"]
    assert "--force" in init_res["report"]["argv"]
    assert "--workdir" in init_res["report"]["argv"]
    assert "--state" in init_res["report"]["argv"]

    sync_res = adapter.init_ledger(ws, "p1", action="sync")
    assert sync_res["ok"] is True
    assert "--sync" in sync_res["report"]["argv"]

    rule_res = adapter.init_ledger(
        ws,
        "p1",
        action="record-rule",
        record_rule="Keep denominators explicit.",
        rule_id="R001",
        rule_kind="anti_regression",
        rule_severity="blocking",
        scope_roles=["results", "discussion"],
        supersedes="R000",
    )
    assert rule_res["ok"] is True
    rule_argv = rule_res["report"]["argv"]
    assert "--record-rule" in rule_argv
    assert "--rule-id" in rule_argv
    assert "--scope-roles" in rule_argv
    assert "results,discussion" in rule_argv

    with pytest.raises(WorkspaceError):
        adapter.init_ledger(ws, "p1", action="bogus")
    with pytest.raises(WorkspaceError):
        adapter.init_ledger(ws, "p1", action="record-rule", record_rule="  ")

    # Triad: explicit + default reviewer_response + invalid stage
    triad_res = adapter.audit_revision_triad(
        ws,
        "p1",
        clean_revision="clean_rev.docx",
        track_change_final="tracked_rev.docx",
        stage="final",
    )
    assert triad_res["ok"] is True
    triad_argv = triad_res["report"]["argv"]
    assert "--clean-revision" in triad_argv
    assert "--track-change-final" in triad_argv
    assert "--response" in triad_argv
    assert "--stage" in triad_argv
    assert "final" in triad_argv

    with pytest.raises(WorkspaceError):
        adapter.audit_revision_triad(ws, "p1", stage="invalid-stage")

    # Scoped pass: offline envelope-only prepare & verify-reply
    prep_res = adapter.scoped_pass(
        ws,
        "p1",
        target="Introduction",
        frozen_blocks=["P001"],
        mode="revise",
        verification_mode="curated_salience",
        companion=["metrics.csv"],
        outbound_guard=True,
    )
    assert prep_res["ok"] is True
    assert prep_res["phase"] == "prepare"
    assert prep_res["pass_dir"].startswith(".research/projects/p1/writing_passes/")
    prep_argv = prep_res["report"]["argv"]
    assert "--backend" in prep_argv
    assert prep_argv[prep_argv.index("--backend") + 1] == "envelope-only"
    assert "--cmd-template" not in prep_argv
    assert "--paper-dir" in prep_argv
    assert "--outbound-guard" in prep_argv

    reply_file = ws.root / "reply.json"
    reply_file.write_text(
        json.dumps({
            "revised_target_prose": "Updated baseline prose.",
            "declared_omitted_to_display": [],
            "cross_section_sync_alerts": [],
            "unverified_context_locks": [],
        }),
        encoding="utf-8",
    )
    verify_res = adapter.scoped_pass(
        ws,
        "p1",
        target="Introduction",
        verify_reply="reply.json",
        pass_dir=prep_res["pass_dir"],
    )
    assert verify_res["ok"] is True
    assert verify_res["phase"] == "verify"
    assert verify_res["pass_dir"] == prep_res["pass_dir"]
    assert "--verify-reply" in verify_res["report"]["argv"]

    with pytest.raises(WorkspaceError) as bad_dir:
        adapter.scoped_pass(ws, "p1", target="Introduction", pass_dir="outside_dir")
    assert bad_dir.value.code == "unsafe_path"

    # Server & CLI wiring
    server = WorkspaceServer(ws.root, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        for endpoint, body in (
            ("ledger", {"action": "sync"}),
            ("triad", {"clean_revision": "clean_rev.docx", "stage": "working-draft"}),
            ("scoped-pass", {"target": "Introduction", "mode": "revise"}),
        ):
            req = Request(
                f"{base}/api/v1/projects/p1/{endpoint}",
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf},
            )
            res = json.load(urlopen(req, timeout=5))
            assert res["ok"] is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert cli_main(["manuscript", "ledger", "--root", str(ws.root), "--project", "p1", "--action", "init", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert cli_main(["manuscript", "triad", "--root", str(ws.root), "--project", "p1", "--clean-revision", "clean_rev.docx", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert cli_main(["manuscript", "scoped-pass", "--root", str(ws.root), "--project", "p1", "--target", "Introduction", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_real_v180_adapter_end_to_end(tmp_path, monkeypatch):
    configured = os.environ.get("RESEARCH_HUB_TEST_WRITING_ADAPTER")
    if not configured:
        pytest.skip("Set RESEARCH_HUB_TEST_WRITING_ADAPTER to verified academic-writing-skills 1.8.0 checkout")
    monkeypatch.setenv("RESEARCH_HUB_WRITING_ADAPTER", configured)
    adapter = WritingAdapter(configured)

    ws = Workspace(tmp_path / "ws")
    ws.create_project(id="real", title="Real V180")
    ms_md = ws.root / "manuscript.md"
    ms_md.write_text(
        "# 1 Introduction\n\nWe examine basin discharge across 12 gauges with mean R2 of 0.84.\n\n"
        "# 2 Methods\n\nAll 12 gauges were calibrated on daily flow.\n",
        encoding="utf-8",
    )
    ws.register_artifact("real", path="manuscript.md", role="main_manuscript")

    clean_docx = ws.root / "clean.docx"
    _make_minimal_docx(clean_docx, "Basin discharge paragraph.")
    tracked_docx = ws.root / "tracked.docx"
    _make_minimal_docx(tracked_docx, "Basin discharge paragraph.")
    ws.register_artifact("real", path="clean.docx", role="supplement")

    before_md = ws.root / "before.md"
    before_md.write_text("This study is a game-changer across 12 gauges.", encoding="utf-8")
    after_md = ws.root / "after.md"
    after_md.write_text("We examine basin discharge across 12 gauges.", encoding="utf-8")

    cand_res = adapter.audit(ws, "real", operation="candidate", candidate="after.md", before="before.md", prose_diff=True)
    assert "prose_diff" in cand_res["report"]

    docx_res = adapter.audit(ws, "real", operation="docx", docx_mode="clean-submission")
    assert docx_res["ok"] is True
    assert docx_res["report"]["mode"] == "clean-submission"

    ledger_res = adapter.init_ledger(ws, "real", action="init", extended_outline=True)
    assert ledger_res["ok"] is True
    assert ledger_res["report"]["status"] == "PASS"
    assert Path(ledger_res["report"]["ledger_path"]).is_file()

    triad_res = adapter.audit_revision_triad(
        ws,
        "real",
        clean_revision="clean.docx",
        track_change_final="tracked.docx",
        stage="final",
    )
    assert triad_res["ok"] is True
    assert triad_res["report"]["status"] == "PASS"

    prep_res = adapter.scoped_pass(ws, "real", target="1 Introduction", mode="revise")
    assert prep_res["ok"] is True
    assert prep_res["report"]["status"] == "ENVELOPE_READY"
    assert prep_res["report"]["backend"] == "envelope-only"

    reply_file = ws.root / "delegate_reply.json"
    reply_file.write_text(
        json.dumps({
            "revised_target_prose": "We analyze basin discharge across 12 gauges (mean R2 = 0.84).",
            "declared_omitted_to_display": [],
            "cross_section_sync_alerts": [],
            "unverified_context_locks": [],
        }),
        encoding="utf-8",
    )
    verify_res = adapter.scoped_pass(
        ws,
        "real",
        target="1 Introduction",
        mode="revise",
        verify_reply="delegate_reply.json",
        pass_dir=prep_res["pass_dir"],
    )
    assert verify_res["ok"] is True
    assert verify_res["report"]["status"].startswith("PASS")
