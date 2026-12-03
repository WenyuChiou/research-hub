"""Tests for academic-writing-skills v2.0.0 WritingAdapter extensions."""

from __future__ import annotations

import json
import os
from pathlib import Path
import struct
import threading
from urllib.request import Request, urlopen
import zlib
import zipfile

import pytest

from research_hub.cli import main as cli_main
from research_hub.workspace.core import Workspace, WorkspaceError, file_hash
from research_hub.workspace.server import WorkspaceServer
from research_hub.workspace.writing import PREFIX, SCRIPTS, WritingAdapter, writing_capability


def _build_fixture_bundle(root: Path, *, include_v200: bool = True, skill_version: str = "2.0.0-fixture") -> WritingAdapter:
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

    extras = {
        "build_context_envelope.py": "import json, sys\nprint(json.dumps({'status': 'PASS', 'argv': sys.argv[1:]}))\n",
        "verify_delegate_numbers.py": "import json, sys\nprint(json.dumps({'status': 'PASS', 'argv': sys.argv[1:]}))\n",
        "init_writing_ledger.py": "import json, sys\nprint(json.dumps({'status': 'PASS', 'argv': sys.argv[1:]}))\n",
        "audit_revision_triad.py": "import json, sys\nprint(json.dumps({'status': 'PASS', 'argv': sys.argv[1:]}))\n",
        "run_scoped_manuscript_pass.py": (
            "import json, pathlib, sys\n"
            "argv = sys.argv[1:]\n"
            "wd = pathlib.Path(argv[argv.index('--workdir') + 1])\n"
            "wd.mkdir(parents=True, exist_ok=True)\n"
            "print(json.dumps({'status': 'ENVELOPE_READY', 'argv': argv}))\n"
        ),
    }
    if include_v200:
        extras.update({
            "manuscript_check.py": (
                "import json, sys\n"
                "argv = sys.argv[1:]\n"
                "ms = argv[0]\n"
                "text = open(ms, encoding='utf-8').read() if ms.endswith('.md') else ''\n"
                "if 'FAIL_FINDING' in text:\n"
                "    print(json.dumps({'status': 'FINDINGS', 'blocking_findings': [{'code': 'COMP008', 'message': 'bad'}], 'diagnostic_findings': [], 'argv': argv}))\n"
                "    raise SystemExit(1)\n"
                "if 'DIAG_ONLY' in text:\n"
                "    print(json.dumps({'status': 'PASS_WITH_DIAGNOSTICS', 'blocking_findings': [], 'diagnostic_findings': [{'code': 'PROSE021', 'message': 'comma'}], 'argv': argv}))\n"
                "    raise SystemExit(0)\n"
                "print(json.dumps({'status': 'PASS', 'blocking_findings': [], 'diagnostic_findings': [], 'argv': argv}))\n"
            ),
            "apply_verified_pass.py": (
                "import json, pathlib, sys\n"
                "argv = sys.argv[1:]\n"
                "ms = pathlib.Path(argv[argv.index('--manuscript') + 1])\n"
                "dry = '--dry-run' in argv\n"
                "in_place = '--in-place' in argv\n"
                "if '--output' in argv:\n"
                "    out = pathlib.Path(argv[argv.index('--output') + 1])\n"
                "elif in_place:\n"
                "    out = ms\n"
                "else:\n"
                "    out = ms.with_name(f'{ms.stem}.revised{ms.suffix}')\n"
                "if not dry:\n"
                "    out.parent.mkdir(parents=True, exist_ok=True)\n"
                "    out.write_text('Updated verified prose.\\n', encoding='utf-8')\n"
                "print(json.dumps({'status': 'DRY_RUN' if dry else 'APPLIED', 'output': str(out), 'blocks_updated': 1, 'argv': argv}))\n"
            ),
            "audit_figure_style.py": (
                "import json, sys\n"
                "argv = sys.argv[1:]\n"
                "bad = any('bad_plot' in arg for arg in argv)\n"
                "status = 'FINDINGS' if bad else 'PASS'\n"
                "findings = [{'code': 'FIG003', 'artifact': 'bad_plot.py', 'message': 'missing unicode_minus'}] if bad else []\n"
                "print(json.dumps({'status': status, 'findings': findings, 'argv': argv}))\n"
                "raise SystemExit(1 if bad else 0)\n"
            ),
        })

    for name, body in extras.items():
        files_content[PREFIX + "scripts/" + name] = body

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
        "skill_version": skill_version,
        "entrypoints": {"state_template": PREFIX + "assets/manuscript_state_template.json"},
        "operations": operations,
        "files": files_hashes,
    }
    (root / "adapter.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return WritingAdapter(root)


def _make_png(path: Path, width: int, height: int = 120) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_row = b"\x00" + b"\xff\xff\xff" * width
    idat = zlib.compress(raw_row * height)
    payload = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")
    path.write_bytes(payload)


def _make_minimal_docx(path: Path, text: str = "Group A reached 12.5% accuracy.") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:body><w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>1. Results</w:t></w:r></w:p>'
        f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body>"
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


def test_manuscript_check_apply_pass_and_figure_style_fixtures(tmp_path, monkeypatch, capsys):
    adapter = _build_fixture_bundle(tmp_path / "bundle_v2")
    monkeypatch.setenv("RESEARCH_HUB_WRITING_ADAPTER", str(adapter.root))

    cap = writing_capability()
    assert cap["status"] == "available"
    assert cap["skill_version"] == "2.0.0-fixture"

    ws = Workspace(tmp_path / "ws")
    ws.create_project(id="p2", title="V200 Study")
    ms = ws.root / "manuscript.md"
    ms.write_text("# Results\n\nDIAG_ONLY sample line.\n", encoding="utf-8")
    ws.register_artifact("p2", path="manuscript.md", role="main_manuscript")

    refs = ws.root / "refs.bib"
    refs.write_text("@article{k1, title={Demo}}\n", encoding="utf-8")
    comp = ws.root / "table.csv"
    comp.write_text("a,b\n1,2\n", encoding="utf-8")
    ws.register_artifact("p2", path="table.csv", role="table")

    chk_diag = adapter.manuscript_check(
        ws, "p2", stage="revision", companion=["table.csv"], bib="refs.bib"
    )
    assert chk_diag["ok"] is True
    assert chk_diag["status"] == "PASS_WITH_DIAGNOSTICS"
    assert chk_diag["semantic_acceptance"] == "not_performed"
    assert "--stage" in chk_diag["report"]["argv"]
    assert "revision" in chk_diag["report"]["argv"]
    assert "table.csv" in chk_diag["checked_files"]
    assert "refs.bib" in chk_diag["checked_files"]

    bad_ms = ws.root / "bad.md"
    bad_ms.write_text("FAIL_FINDING\n", encoding="utf-8")
    chk_fail = adapter.manuscript_check(ws, "p2", manuscript="bad.md", stage="submission")
    assert chk_fail["ok"] is False
    assert chk_fail["exit_code"] == 1
    assert chk_fail["status"] == "FINDINGS"

    with pytest.raises(WorkspaceError):
        adapter.manuscript_check(ws, "p2", stage="invalid")
    with pytest.raises(WorkspaceError) as esc_exc:
        adapter.manuscript_check(ws, "p2", bib="../escape.bib")
    assert esc_exc.value.code == "unsafe_path"

    # apply_verified_pass
    pass_dir = ws.project_dir("p2") / "writing_passes" / "pass-01"
    pass_dir.mkdir(parents=True, exist_ok=True)
    dry_res = adapter.apply_verified_pass(
        ws, "p2", pass_dir=".research/projects/p2/writing_passes/pass-01", dry_run=True
    )
    assert dry_res["ok"] is True
    assert dry_res["dry_run"] is True
    assert dry_res["before_sha256"] == dry_res["after_sha256"]

    apply_res = adapter.apply_verified_pass(
        ws,
        "p2",
        pass_dir=".research/projects/p2/writing_passes/pass-01",
        output="candidates/revised.md",
        docx_mode="clean-replace",
        author="Wenyu",
    )
    assert apply_res["ok"] is True
    assert apply_res["output"] == "candidates/revised.md"
    assert (ws.root / "candidates" / "revised.md").is_file()
    assert apply_res["before_sha256"] == apply_res["after_sha256"]

    with pytest.raises(WorkspaceError):
        adapter.apply_verified_pass(
            ws, "p2", pass_dir=".research/projects/p2/writing_passes/pass-01", output="a.md", in_place=True
        )
    with pytest.raises(WorkspaceError) as escape_dir:
        adapter.apply_verified_pass(ws, "p2", pass_dir=".research/projects/p2")
    assert escape_dir.value.code == "unsafe_path"
    with pytest.raises(WorkspaceError) as research_out:
        adapter.apply_verified_pass(
            ws, "p2", pass_dir=".research/projects/p2/writing_passes/pass-01", output=".research/projects/p2/manuscript_state.json"
        )
    assert research_out.value.code == "unsafe_path"
    with pytest.raises(WorkspaceError) as dir_out:
        adapter.apply_verified_pass(
            ws, "p2", pass_dir=".research/projects/p2/writing_passes/pass-01", output="candidates"
        )
    assert dir_out.value.code == "unsafe_path"
    with pytest.raises(WorkspaceError):
        adapter.apply_verified_pass(
            ws, "p2", pass_dir=".research/projects/p2/writing_passes/pass-01", output="manuscript.md"
        )
    # Leading dash author forwarded safely as --author=-Reviewer
    dash_dry = adapter.apply_verified_pass(
        ws, "p2", pass_dir=".research/projects/p2/writing_passes/pass-01", author="-Reviewer", dry_run=True
    )
    assert "--author=-Reviewer" in dash_dry["report"]["argv"]

    # audit_figure_style: auto-discovery + findings + path guard
    fig_png = ws.root / "figures" / "fig1.png"
    _make_png(fig_png, width=1000)
    ws.register_artifact("p2", path="figures/fig1.png", role="figure")
    good_py = ws.root / "scripts" / "good_plot.py"
    good_py.parent.mkdir(parents=True, exist_ok=True)
    good_py.write_text("import matplotlib.pyplot as plt\n", encoding="utf-8")
    ws.register_artifact("p2", path="scripts/good_plot.py", role="figure")

    fig_ok = adapter.audit_figure_style(ws, "p2", min_width=900)
    assert fig_ok["ok"] is True
    assert set(fig_ok["checked_files"]) == {"figures/fig1.png", "scripts/good_plot.py"}

    bad_py = ws.root / "scripts" / "bad_plot.py"
    bad_py.write_text("print('no unicode minus')\n", encoding="utf-8")
    fig_fail = adapter.audit_figure_style(ws, "p2", paths=["scripts/bad_plot.py"])
    assert fig_fail["ok"] is False
    assert fig_fail["exit_code"] == 1

    with pytest.raises(WorkspaceError):
        adapter.audit_figure_style(ws, "p2", paths=["manuscript.md"])

    # Rebind after registering figure/script artifacts so manuscript_state stays aligned for HTTP /check
    adapter.rebind(ws, "p2")

    # Server HTTP wiring
    server = WorkspaceServer(ws.root, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        for endpoint, body in (
            ("check", {"stage": "draft"}),
            ("apply-pass", {"pass_dir": ".research/projects/p2/writing_passes/pass-01", "dry_run": True}),
            ("figure-style", {"min_width": 900}),
        ):
            req = Request(
                f"{base}/api/v1/projects/p2/{endpoint}",
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf},
            )
            res = json.load(urlopen(req, timeout=5))
            assert res["ok"] is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    # CLI wiring
    assert cli_main(["manuscript", "check", "--root", str(ws.root), "--project", "p2", "--stage", "draft", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert cli_main([
        "manuscript", "apply-pass", "--root", str(ws.root), "--project", "p2",
        "--pass-dir", ".research/projects/p2/writing_passes/pass-01", "--dry-run", "--json",
    ]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert cli_main(["manuscript", "figure-style", "--root", str(ws.root), "--project", "p2", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_v200_operations_fail_closed_on_v180_bundle(tmp_path, monkeypatch):
    old_adapter = _build_fixture_bundle(tmp_path / "bundle_v180", include_v200=False, skill_version="1.8.0-fixture")
    monkeypatch.setenv("RESEARCH_HUB_WRITING_ADAPTER", str(old_adapter.root))

    ws = Workspace(tmp_path / "ws")
    ws.create_project(id="p1", title="V180 Compat")
    (ws.root / "manuscript.md").write_text("# Intro\n\nText.\n", encoding="utf-8")
    ws.register_artifact("p1", path="manuscript.md", role="main_manuscript")
    (ws.project_dir("p1") / "writing_passes" / "pass-01").mkdir(parents=True, exist_ok=True)
    _make_png(ws.root / "fig.png", width=1000)

    # 1.8.0 operations still work
    assert old_adapter.audit(ws, "p1", operation="state")["ok"] is True

    # 2.0.0 operations fail closed cleanly with adapter_invalid
    for fn in (
        lambda: old_adapter.manuscript_check(ws, "p1"),
        lambda: old_adapter.apply_verified_pass(ws, "p1", pass_dir=".research/projects/p1/writing_passes/pass-01", dry_run=True),
        lambda: old_adapter.audit_figure_style(ws, "p1", paths=["fig.png"]),
    ):
        with pytest.raises(WorkspaceError) as exc:
            fn()
        assert exc.value.code == "adapter_invalid"


def test_real_v200_adapter_end_to_end(tmp_path, monkeypatch):
    configured = os.environ.get("RESEARCH_HUB_TEST_WRITING_ADAPTER")
    if not configured:
        pytest.skip("Set RESEARCH_HUB_TEST_WRITING_ADAPTER to verified academic-writing-skills 2.0.0 checkout")
    monkeypatch.setenv("RESEARCH_HUB_WRITING_ADAPTER", configured)
    adapter = WritingAdapter(configured)
    if adapter.manifest.get("skill_version", "").startswith("1."):
        pytest.skip("Configured adapter is < 2.0.0")

    ws = Workspace(tmp_path / "ws_real_v200")
    ws.create_project(id="real200", title="Real V200")

    # 1. manuscript_check on .docx with nested .research/projects/<id>/manuscript_state.json
    ms_docx = ws.root / "study.docx"
    _make_minimal_docx(ms_docx, "Group A reached 12.5% accuracy across 12 gauges.")
    ws.register_artifact("real200", path="study.docx", role="main_manuscript")
    ws.add_record("real200", kind="question", data={"text": "How does Group A perform across 12 gauges?"})
    state_path = adapter.bind(ws, "real200")
    state_obj = json.loads(state_path.read_text(encoding="utf-8"))
    state_obj["contract"].update({"gap": "Gauge gap", "outcomes": ["accuracy"], "contribution": "Gauge validation"})
    state_obj["alignment"][0].update({
        "method": "hydro-eval",
        "evidence": "study.docx",
        "result": "12.5% accuracy",
        "interpretation": "consistent",
        "limitation": "12 gauges",
        "contribution": "validation",
        "status": "DRAFT",
    })
    state_path.write_text(json.dumps(state_obj, indent=2), encoding="utf-8")

    chk_res = adapter.manuscript_check(ws, "real200", stage="draft")
    assert chk_res["ok"] is True
    assert chk_res["report"]["status"] in {"PASS", "PASS_WITH_DIAGNOSTICS"}
    assert not any(
        f.get("code") in {"FILE002", "TEXT000"}
        for f in chk_res["report"].get("blocking_findings", [])
    )

    # 2. audit_figure_style on clean .py and valid >=900px .png
    good_fig = ws.root / "fig1.png"
    _make_png(good_fig, width=1200, height=600)
    good_plot = ws.root / "plot.py"
    good_plot.write_text(
        "import matplotlib as mpl\n"
        "mpl.rcParams['axes.unicode_minus'] = False\n",
        encoding="utf-8",
    )
    ws.register_artifact("real200", path="fig1.png", role="figure")
    ws.register_artifact("real200", path="plot.py", role="figure")
    fig_res = adapter.audit_figure_style(ws, "real200", min_width=900)
    assert fig_res["ok"] is True
    assert fig_res["report"]["status"] == "PASS"

    # Rebind after adding figure artifacts so manuscript_state stays aligned
    adapter.rebind(ws, "real200")

    # 3. scoped_pass prepare -> read pass_manifest block id -> verify -> apply_verified_pass (dry-run & output)
    prep = adapter.scoped_pass(ws, "real200", target="1. Results", mode="proofread")
    assert prep["ok"] is True
    assert prep["report"]["status"] == "ENVELOPE_READY"
    pass_root = ws.root / prep["pass_dir"]
    manifest_doc = json.loads((pass_root / "pass_manifest.json").read_text(encoding="utf-8"))
    assert manifest_doc["blocks"][0]["block_id"]

    reply_file = ws.root / "reply.json"
    reply_file.write_text(
        json.dumps({
            "revised_target_prose": "Across 12 gauges, Group A achieved 12.5% accuracy.",
            "declared_omitted_to_display": [],
            "cross_section_sync_alerts": [],
            "unverified_context_locks": [],
        }),
        encoding="utf-8",
    )
    verified = adapter.scoped_pass(
        ws, "real200", target="1. Results", mode="proofread",
        verify_reply="reply.json", pass_dir=prep["pass_dir"]
    )
    assert verified["ok"] is True
    assert verified["report"]["status"].startswith("PASS")

    dry = adapter.apply_verified_pass(ws, "real200", pass_dir=prep["pass_dir"], dry_run=True)
    assert dry["ok"] is True
    assert dry["report"]["status"] == "DRY_RUN"

    applied = adapter.apply_verified_pass(
        ws,
        "real200",
        pass_dir=prep["pass_dir"],
        output="candidates/study.revised.docx",
        docx_mode="track-changes",
        author="Wenyu Reviewer",
    )
    assert applied["ok"] is True
    assert applied["output"] == "candidates/study.revised.docx"
    assert applied["report"]["status"] == "APPLIED"
    assert (ws.root / "candidates" / "study.revised.docx").is_file()


def test_real_v200_apply_verified_pass_receipt_rejection(tmp_path, monkeypatch):
    configured = os.environ.get("RESEARCH_HUB_TEST_WRITING_ADAPTER")
    if not configured:
        pytest.skip("Set RESEARCH_HUB_TEST_WRITING_ADAPTER to verified academic-writing-skills 2.0.0 checkout")
    monkeypatch.setenv("RESEARCH_HUB_WRITING_ADAPTER", configured)
    adapter = WritingAdapter(configured)
    if adapter.manifest.get("skill_version", "").startswith("1."):
        pytest.skip("Configured adapter is < 2.0.0")

    ws = Workspace(tmp_path / "ws_receipt_reject")
    ws.create_project(id="rej200", title="Receipt Reject V201")
    ms_docx = ws.root / "study.docx"
    _make_minimal_docx(ms_docx, "Group A reached 12.5% accuracy across 12 gauges.")
    ws.register_artifact("rej200", path="study.docx", role="main_manuscript")

    prep = adapter.scoped_pass(ws, "rej200", target="1. Results", mode="proofread")
    assert prep["ok"] is True
    pass_root = ws.root / prep["pass_dir"]
    reply_file = ws.root / "reply.json"
    reply_file.write_text(
        json.dumps({
            "revised_target_prose": "Across 12 gauges, Group A achieved 12.5% accuracy.",
            "declared_omitted_to_display": [],
            "cross_section_sync_alerts": [],
            "unverified_context_locks": [],
        }),
        encoding="utf-8",
    )
    verified = adapter.scoped_pass(
        ws, "rej200", target="1. Results", mode="proofread",
        verify_reply="reply.json", pass_dir=prep["pass_dir"]
    )
    assert verified["ok"] is True

    # Fail-closed against tampered reply.json / missing pass_receipt.json
    source_before = file_hash(ms_docx)
    tampered_reply = json.loads(reply_file.read_text(encoding="utf-8"))
    tampered_reply["revised_target_prose"] = "Tampered unverified 99.9% claim."
    reply_file.write_text(json.dumps(tampered_reply), encoding="utf-8")
    with pytest.raises(WorkspaceError) as tamper_exc:
        adapter.apply_verified_pass(
            ws,
            "rej200",
            pass_dir=prep["pass_dir"],
            output="candidates/tampered.revised.docx",
        )
    assert tamper_exc.value.code == "invalid_request"
    assert file_hash(ms_docx) == source_before
    assert not (ws.root / "candidates" / "tampered.revised.docx").exists()

    (pass_root / "pass_receipt.json").unlink()
    with pytest.raises(WorkspaceError) as missing_receipt_exc:
        adapter.apply_verified_pass(
            ws,
            "rej200",
            pass_dir=prep["pass_dir"],
            output="candidates/missing_receipt.revised.docx",
        )
    assert missing_receipt_exc.value.code == "invalid_request"
    assert file_hash(ms_docx) == source_before
    assert not (ws.root / "candidates" / "missing_receipt.revised.docx").exists()
