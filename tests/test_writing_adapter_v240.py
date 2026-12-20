"""WritingAdapter v2.4.0 compatibility, v2.5.0 forwarding, and tamper-rejection tests."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from research_hub.workspace.core import Workspace, WorkspaceError
from research_hub.workspace.writing import WritingAdapter, discover_local_writing_adapter


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _build_synthetic_aws_bundle(root: Path, skill_version: str, *, include_analysis_echo: bool = False) -> Path:
    scripts = root / "skills" / "academic-writing-skills" / "scripts"
    assets = root / "skills" / "academic-writing-skills" / "assets"
    scripts.mkdir(parents=True, exist_ok=True)
    assets.mkdir(parents=True, exist_ok=True)
    for skill in (
        "academic-writing-skills",
        "paper-review",
        "academic-writing-skills-zh-tw",
        "paper-review-zh-tw",
        "academic-writing-skills-zh-cn",
        "paper-review-zh-cn",
    ):
        p = root / "skills" / skill / "SKILL.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"---\nname: {skill}\ndescription: stub\n---\n", encoding="utf-8")

    (assets / "manuscript_state_template.json").write_text(
        json.dumps({"schema_version": "1.1", "project": {"id": ""}, "artifacts": [], "authority_sources": [], "contract": {"questions": []}, "alignment": [], "issues": [], "release": {"status": "WORKING"}}),
        encoding="utf-8",
    )
    (scripts / "audit_manuscript_state.py").write_text("import json; print(json.dumps({'status':'PASS'}))\n", encoding="utf-8")
    (scripts / "audit_text_consistency.py").write_text("import json; print(json.dumps({'status':'PASS'}))\n", encoding="utf-8")
    (scripts / "audit_prose_patterns.py").write_text("import json; print(json.dumps({'status':'PASS'}))\n", encoding="utf-8")
    (scripts / "audit_candidate_text.py").write_text("import json; print(json.dumps({'status':'PASS'}))\n", encoding="utf-8")
    (scripts / "audit_docx_structure.py").write_text("import json; print(json.dumps({'status':'PASS'}))\n", encoding="utf-8")
    (scripts / "run_regression_tests.py").write_text("import json; print(json.dumps({'status':'PASS'}))\n", encoding="utf-8")
    if include_analysis_echo:
        mc_body = (
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            "has_flag = '--analysis-audit' in args or '--require-analysis-audit' in args\n"
            "print(json.dumps({'status': 'PASS', 'argv': args, 'metadata': {'analysis_audit': {'status': 'passed' if has_flag else 'checked'}}}))\n"
        )
    else:
        mc_body = (
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            "assert '--analysis-audit' not in args and '--require-analysis-audit' not in args, f'unexpected flag: {args}'\n"
            "print(json.dumps({'status': 'PASS', 'argv': args}))\n"
        )
    (scripts / "manuscript_check.py").write_text(mc_body, encoding="utf-8")

    files = {}
    for f in sorted(root.rglob("*")):
        if f.is_file():
            files[f.relative_to(root).as_posix()] = _sha(f)
    manifest = {
        "schema_version": 1,
        "id": "academic-writing-skills",
        "adapter_version": "1.0.0",
        "skill_version": skill_version,
        "state_schema_version": "1.1",
        "skills": [{"id": "academic-writing-skills", "path": "skills/academic-writing-skills/SKILL.md", "mode": "write-proposals"}],
        "entrypoints": {
            "state_template": "skills/academic-writing-skills/assets/manuscript_state_template.json",
            "initialize_state": "skills/academic-writing-skills/scripts/init_manuscript_state.py",
        },
        "operations": {
            "state": {
                "script": "skills/academic-writing-skills/scripts/audit_manuscript_state.py",
                "arguments": {"positional": ["state"], "options": ["--project-root PROJECT_ROOT", "--json"]},
                "json_output": {"supported": True, "flag": "--json", "default": False},
                "success_exit_code": 0,
            },
            "consistency": {
                "script": "skills/academic-writing-skills/scripts/audit_text_consistency.py",
                "arguments": {"positional": ["state"], "options": ["--project-root PROJECT_ROOT", "--json"]},
                "json_output": {"supported": True, "flag": "--json", "default": False},
                "success_exit_code": 0,
            },
            "prose": {
                "script": "skills/academic-writing-skills/scripts/audit_prose_patterns.py",
                "arguments": {"positional": ["state"], "options": ["--project-root PROJECT_ROOT", "--json"]},
                "json_output": {"supported": True, "flag": "--json", "default": False},
                "success_exit_code": 0,
            },
            "candidate": {
                "script": "skills/academic-writing-skills/scripts/audit_candidate_text.py",
                "arguments": {"positional": ["state", "candidate"], "options": ["--label LABEL", "--json"]},
                "json_output": {"supported": True, "flag": "--json", "default": False},
                "success_exit_code": 0,
            },
            "docx": {
                "script": "skills/academic-writing-skills/scripts/audit_docx_structure.py",
                "arguments": {"positional": ["docx [docx ...]"], "options": ["--require-clean", "--require-valid-comments", "--json"]},
                "json_output": {"supported": True, "flag": "--json", "default": False},
                "success_exit_code": 0,
            },
            "regression": {
                "script": "skills/academic-writing-skills/scripts/run_regression_tests.py",
                "arguments": {"positional": [], "options": []},
                "json_output": {"supported": True, "flag": None, "default": True},
                "success_exit_code": 0,
            },
        },
        "files": files,
    }
    (root / "adapter.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return root


def _make_workspace(tmp_path: Path) -> tuple[Workspace, str]:
    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    ws = Workspace(ws_root)
    proj = ws.create_project(id="test-proj", title="Test Project")
    pid = proj["id"]
    ms = ws_root / "manuscript.md"
    ms.write_text("# Title\n\nBody text.\n", encoding="utf-8")
    ws.register_artifact(pid, path="manuscript.md", role="main_manuscript")
    return ws, pid


def test_discovery_prefers_240_over_201_and_rejects_tamper(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    _build_synthetic_aws_bundle(cache / "2.0.1", "2.0.1")
    b240 = _build_synthetic_aws_bundle(cache / "2.4.0", "2.4.0")
    found = discover_local_writing_adapter([cache])
    assert found is not None
    assert found[0] == b240.resolve()
    assert found[1].manifest["skill_version"] == "2.4.0"

    (b240 / "skills/academic-writing-skills/scripts/manuscript_check.py").write_text("# tampered\n", encoding="utf-8")
    fallback = discover_local_writing_adapter([cache])
    assert fallback is not None
    assert fallback[1].manifest["skill_version"] == "2.0.1"


def test_adapter_240_reports_not_performed_and_blocks_audit_flags(tmp_path: Path) -> None:
    b240 = _build_synthetic_aws_bundle(tmp_path / "aws240", "2.4.0", include_analysis_echo=False)
    ws, pid = _make_workspace(tmp_path)
    adapter = WritingAdapter(b240)
    res = adapter.manuscript_check(ws, pid, stage="submission")
    assert res["ok"] is True
    assert res["analysis_audit"] == "not_performed"

    with pytest.raises(WorkspaceError) as exc:
        adapter.manuscript_check(ws, pid, stage="submission", require_analysis_audit=True)
    assert exc.value.code == "adapter_outdated"


def test_adapter_250_forwards_audit_flags_and_tracks_checked_file(tmp_path: Path) -> None:
    b250 = _build_synthetic_aws_bundle(tmp_path / "aws250", "2.5.0", include_analysis_echo=True)
    ws, pid = _make_workspace(tmp_path)
    aa = ws.root / ".research" / "analysis_audit.json"
    aa.parent.mkdir(parents=True, exist_ok=True)
    aa.write_text('{"schema_version":"analysis_verifier.v1"}\n', encoding="utf-8")
    adapter = WritingAdapter(b250)
    res = adapter.manuscript_check(
        ws,
        pid,
        stage="submission",
        analysis_audit=".research/analysis_audit.json",
        require_analysis_audit=True,
        analysis_accept_warn=["RUNS.STALE_OUTPUT"],
    )
    assert res["ok"] is True
    assert res["analysis_audit"] == "passed"
    assert ".research/analysis_audit.json" in res["checked_files"]
    argv = res["report"]["argv"]
    assert "--analysis-audit" in argv and "--require-analysis-audit" in argv and "--analysis-accept-warn" in argv


def test_adapter_250_early_error_without_metadata_reports_not_performed(tmp_path: Path) -> None:
    b250 = _build_synthetic_aws_bundle(tmp_path / "aws250_err", "2.5.0", include_analysis_echo=False)
    mc = b250 / "skills" / "academic-writing-skills" / "scripts" / "manuscript_check.py"
    mc.write_text("import json, sys; print(json.dumps({'status': 'ERROR', 'error': 'boom'})); sys.exit(2)\n", encoding="utf-8")
    manifest = json.loads((b250 / "adapter.json").read_text(encoding="utf-8"))
    manifest["files"]["skills/academic-writing-skills/scripts/manuscript_check.py"] = _sha(mc)
    (b250 / "adapter.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    ws, pid = _make_workspace(tmp_path)
    adapter = WritingAdapter(b250)
    res = adapter.manuscript_check(ws, pid, stage="submission")
    assert res["ok"] is False
    assert res["analysis_audit"] == "not_performed"


def test_workspace_cli_manuscript_check_forwards_analysis_audit_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import argparse
    from research_hub.workspace import cli as ws_cli
    from research_hub.workspace import writing as ws_writing

    captured: dict = {}

    def _fake_call(root: str, resource: str, operation: str, values: dict, proof=None) -> dict:
        captured["root"] = root
        captured["resource"] = resource
        captured["operation"] = operation
        captured["values"] = values
        return {"ok": True}

    monkeypatch.setattr(ws_cli, "call_workspace", _fake_call)
    monkeypatch.setattr(ws_writing, "ensure_writing_adapter_env", lambda: None)
    parser = argparse.ArgumentParser()
    subs = parser.add_subparsers(dest="command", required=True)
    ws_cli.add_workspace_parsers(subs)
    args = parser.parse_args([
        "manuscript",
        "check",
        "--root",
        str(tmp_path),
        "--project",
        "proj-1",
        "--stage",
        "submission",
        "--analysis-audit",
        ".research/alt_audit.json",
        "--require-analysis-audit",
        "--analysis-waiver",
        "not-applicable: demo",
        "--analysis-accept-warn",
        "RUNS.STALE_OUTPUT,RUNS.MISSING_SEED",
    ])
    rc = ws_cli.dispatch_workspace(args)
    assert rc == 0
    assert captured["resource"] == "manuscript"
    assert captured["operation"] == "check"
    vals = captured["values"]
    assert vals["project_id"] == "proj-1"
    assert vals["analysis_audit"] == ".research/alt_audit.json"
    assert vals["require_analysis_audit"] is True
    assert vals["analysis_waiver"] == "not-applicable: demo"
    assert vals["analysis_accept_warn"] == ["RUNS.STALE_OUTPUT", "RUNS.MISSING_SEED"]


def test_optional_real_aws_240_bundle_integrity() -> None:
    env_root = os.environ.get("AWS_TEST_BUNDLE_ROOT", "").strip()
    if not env_root:
        pytest.skip("AWS_TEST_BUNDLE_ROOT not set")
    adapter = WritingAdapter(Path(env_root))
    assert adapter.manifest["skill_version"] >= "2.4.0"
    assert adapter.sha256
