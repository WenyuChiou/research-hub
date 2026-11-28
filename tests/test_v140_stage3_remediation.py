"""Stage 3 pragmatic remediation regressions (v1.4.0 / 0.5.46)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import research_hub.cli as cli_mod
from research_hub import mcp_server
from research_hub.cli import _search, build_parser, main
from research_hub.context_cli import CANONICAL_COMPRESSION_PROMPT, context_audit
from research_hub.dedup import DedupHit, DedupIndex
from research_hub.design_brief import check_design_brief_readiness
from research_hub.search import SearchResult
from research_hub.search._rank import rank
from research_hub.workflow_runtime import (
    WorkflowContractError,
    initialize_workflow,
    prepare_external_action,
    validate_state_document,
    validate_workflow,
)
from research_hub.workspace.core import SUPPORTED_ARCHETYPES, Workspace
from research_hub.workspace.executor import _load_skill_material
from research_hub.workspace.tasks import TaskService

ROOT = Path(__file__).resolve().parents[1]


def _write_brief(path: Path, *, status: str = "reviewed", placeholders=None, rq: str = "Does X change Y?") -> None:
    fm = {
        "project": "Test project",
        "last_updated": "2026-11-28",
        "stage": "design",
        "status": status,
        "source": "topic_dossier.gaps.yml#G1",
        "gap_verdict": "conditional-go — Bounded pilot condition",
        "placeholder_segments": placeholders if placeholders is not None else [],
    }
    body = (
        f"---\n{yaml.safe_dump(fm, sort_keys=False)}---\n\n"
        f"# Design brief\n\n## 1. Research question\n\n"
        f"**Sharpened RQ**:\n{rq}\n\n"
        f"**Explicit nonclaims**:\nDoes not generalize outside target period.\n\n"
        f"## 2. Expected mechanism\n\n_TODO: optional note_\n\n"
        f"## 5. Risk register\n\n| # | Risk | Early-warning signal | Mitigation |\n"
        f"|---|---|---|---|\n| 1 | Access | Not assessed in draft | Verify |\n"
    )
    path.write_text(body, encoding="utf-8")


# ---------------------------------------------------------------------------
# Decision #1: whole-brief pragmatic readiness & workflow eligibility
# ---------------------------------------------------------------------------


def test_design_brief_whole_brief_approval_accepts_nonbrittle_reviewed_brief(tmp_path: Path) -> None:
    brief = tmp_path / "design_brief.md"
    _write_brief(brief, status="reviewed", placeholders=[], rq="Does dual-track search prevent classic omission?")
    report = check_design_brief_readiness(brief)
    assert report["approved"] is True
    assert report["ready_for_downstream"] is True
    assert report["blocking_reasons"] == []
    # Optional _TODO_ in §§2-5 emits advisory warning without failing whole-brief readiness.
    assert report["advisory_warnings"]


def test_design_brief_rejects_draft_or_placeholder_or_todo_rq(tmp_path: Path) -> None:
    brief = tmp_path / "design_brief.md"
    _write_brief(brief, status="draft", placeholders=[2, 3], rq="_TODO_")
    gaps = tmp_path / "topic_dossier.gaps.yml"
    gaps.write_text(
        yaml.safe_dump({"gaps": [{"id": "G1", "statement": "_TODO_"}]}),
        encoding="utf-8",
    )
    report = check_design_brief_readiness(brief, dossier_gaps_path=gaps)
    assert report["approved"] is False
    assert report["ready_for_downstream"] is False
    joined = " | ".join(report["blocking_reasons"])
    assert "placeholder_segments" in joined
    assert "Sharpened RQ" in joined
    assert "reviewed, confirmed, or locked" in joined


def test_workflow_validate_flags_ungrounded_execute_stage_and_rejects_terminal_external_action(tmp_path: Path) -> None:
    fixture = ROOT / "tests" / "fixtures" / "research_workflow_state_valid.yml"
    doc = yaml.safe_load(fixture.read_text(encoding="utf-8"))
    doc["current_stage"] = "execute"
    doc["decisions"] = []
    doc["actions"] = []
    doc["artifacts"] = []
    doc["evidence_packet_refs"] = []
    findings = validate_state_document(doc)
    assert any(item["path"] == "$.current_stage" for item in findings)

    state_path = Path(initialize_workflow(tmp_path, workflow_id="wf-term")["state_path"])
    state_doc = yaml.safe_load(state_path.read_text(encoding="utf-8"))
    state_doc["status"] = "cancelled"
    state_doc["decisions"].append(
        {
            "action_id": "cancel-wf",
            "action_hash": "a" * 64,
            "gate": "scope_commitment",
            "outcome": "cancel",
            "scope": [".research/project_manifest.yml"],
            "parameters_hash": "b" * 64,
            "resource_bounds": {},
            "decided_at": "2026-11-28T00:00:00Z",
            "decided_by": "human:tester",
            "rationale": "stop",
            "authorization_source": "direct_human_stop",
        }
    )
    state_path.write_text(yaml.safe_dump(state_doc, sort_keys=False), encoding="utf-8")
    with pytest.raises(WorkflowContractError, match="terminal workflow: cancelled"):
        prepare_external_action(state_path, {"action_id": "write-zotero", "payload": {"k": "v"}})


# ---------------------------------------------------------------------------
# Decision #2: standalone + workspace MCP parity & context_audit / compress
# ---------------------------------------------------------------------------


def test_mcp_workflow_tools_support_nested_workspace_project_paths(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("RESEARCH_HUB_WORKFLOW_ROOT", str(tmp_path))
    ws = Workspace(tmp_path)
    ws.create_project(id="nested-demo", title="Nested Demo", archetype="formal")
    nested_state = tmp_path / ".research" / "projects" / "nested-demo" / "workflow_state.yml"
    status_fn = getattr(mcp_server.workflow_status, "fn", mcp_server.workflow_status)
    validate_fn = getattr(mcp_server.workflow_validate, "fn", mcp_server.workflow_validate)
    init_fn = getattr(mcp_server.workflow_initialize, "fn", mcp_server.workflow_initialize)

    status = status_fn(str(nested_state))
    assert status["ok"] is True
    assert status["workflow_id"] == "workspace-nested-demo"
    assert validate_fn(str(nested_state))["ok"] is True

    second_init = init_fn(str(tmp_path), project_id="second-proj")
    assert second_init["ok"] is True
    assert Path(second_init["state_path"]).name == "workflow_state.yml"
    assert second_init["state"]["workflow_id"] == "workspace-second-proj"


def test_context_audit_catches_malformed_yaml_aware_dates_globs_urls_and_stale_brief(
    tmp_path: Path, capsys
) -> None:
    research = tmp_path / ".research"
    research.mkdir()
    (tmp_path / "data" / "nested").mkdir(parents=True)
    (tmp_path / "data" / "nested" / "sample.csv").write_text("a,b\n1,2\n", encoding="utf-8")

    brief_path = research / "design_brief.md"
    _write_brief(brief_path, status="reviewed", placeholders=[2], rq="Test RQ")
    aware_iso = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    (research / "project_manifest.yml").write_text(
        yaml.safe_dump(
            {
                "project_name": "P",
                "research_area": "Area",
                "research_question": "Test RQ",
                "current_stage": "design",
                "last_updated": aware_iso,
                "provenance": {"from_gap": "topic_dossier.gaps.yml#G1", "brief_sha256": "0" * 64},
            }
        ),
        encoding="utf-8",
    )
    (research / "experiment_matrix.yml").write_text("experiments: [unclosed\n", encoding="utf-8")
    (research / "data_dictionary.yml").write_text(
        yaml.safe_dump(
            {
                "datasets": [
                    {"name": "glob-ok", "path": "data/**/*.csv"},
                    {"name": "missing-modern", "path": "data/does-not-exist.parquet"},
                    {"name": "remote-ref", "path": "https://example.org/dataset.zip"},
                ]
            }
        ),
        encoding="utf-8",
    )
    capsys.readouterr()
    rc = context_audit(SimpleNamespace(vault=str(tmp_path)), cfg=None)
    out = capsys.readouterr().out
    assert rc == 0
    assert "placeholder_segments: [2]" in out
    assert "provenance.brief_sha256 is stale" in out
    assert "experiment_matrix.yml invalid" in out
    assert "missing-modern -> data/does-not-exist.parquet" in out
    assert "https://example.org/dataset.zip" not in out
    assert "CANONICAL" or "design_brief.md" in CANONICAL_COMPRESSION_PROMPT


def test_canonical_compression_prompt_includes_design_brief() -> None:
    assert ".research/design_brief.md" in CANONICAL_COMPRESSION_PROMPT
    assert "placeholder_segments" in CANONICAL_COMPRESSION_PROMPT
    assert "provenance.from_gap" in CANONICAL_COMPRESSION_PROMPT


# ---------------------------------------------------------------------------
# Decision #3: 7 archetypes, task skill routing, & brief_to_docx.js
# ---------------------------------------------------------------------------


def test_workspace_supports_all_seven_archetypes_and_routes_frame_to_gap_to_topic(tmp_path: Path) -> None:
    ws = Workspace(tmp_path)
    for archetype in SUPPORTED_ARCHETYPES:
        pid = f"p-{archetype}"
        created = ws.create_project(id=pid, title=f"Title {archetype}", archetype=archetype)
        assert created["archetype"] == archetype

    (tmp_path / "notes.md").write_text("# Notes\nSource excerpt.\n", encoding="utf-8")
    ws.register_artifact("p-formal", path="notes.md", role="evidence")
    svc = TaskService(ws)
    frame_task = svc.create("p-formal", operation="frame", mode="handoff", instructions="Assess gap")
    assert frame_task["request"]["skill"] == "gap-to-topic"

    mat = _load_skill_material(None, "gap-to-topic")
    assert "skills/gap-to-topic/SKILL.md" in mat
    assert "gap-to-topic" in mat["skills/gap-to-topic/SKILL.md"]
    assert "skills/gap-to-topic/references/contribution-typing.md" in mat
    assert "skills/gap-to-topic/references/dossier-template.md" in mat


def test_brief_to_docx_strips_frontmatter_keeps_risk_cells_unshaded_and_places_toc_early(tmp_path: Path) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    docx_check = subprocess.run(
        [node, "-e", "require.resolve('docx')"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if docx_check.returncode != 0:
        pytest.skip("docx npm package not installed in NODE_PATH")

    brief = tmp_path / "design_brief.zh-TW.md"
    _write_brief(brief, status="reviewed", placeholders=[], rq="測試中文研究問題 `code_token`")
    script = ROOT / "skills" / "research-design-helper" / "scripts" / "brief_to_docx.js"
    res = subprocess.run([node, str(script), str(brief)], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    out_docx = tmp_path / "design_brief.zh-TW.docx"
    assert out_docx.exists()
    with zipfile.ZipFile(out_docx) as zf:
        doc_xml = zf.read("word/document.xml").decode("utf-8")
    assert "placeholder_segments" not in doc_xml
    assert "gap_verdict" not in doc_xml
    assert "EEEEEE" not in doc_xml  # Risk Register 'Not assessed in draft' must stay white
    # TOC appears before §5 Risk register
    assert doc_xml.find("Contents") < doc_xml.find("Risk register")


# ---------------------------------------------------------------------------
# Decision #4: Gate 1 retains already_in_library + 5 funnel counts + classic/dual rank
# ---------------------------------------------------------------------------


def test_search_screen_retains_ingested_doi_and_exposes_five_funnel_counts(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    cfg = SimpleNamespace(research_hub_dir=tmp_path / ".rh")
    cfg.research_hub_dir.mkdir()
    known_doi = "10.1000/already-saved"
    index = DedupIndex(doi_to_hits={known_doi: [DedupHit(source="zotero", doi=known_doi)]})
    index.save(cfg.research_hub_dir / "dedup_index.json")

    batch = [
        SearchResult(
            title="Impossibility Theorem for Multi-Agent Consensus",
            abstract="Classic impossibility proof on consensus agents.",
            doi=known_doi,
            year=2008,
            citation_count=450,
            source="openalex",
        ),
        SearchResult(
            title="New Consensus Agent Heuristic",
            abstract="Evaluates multi-agent consensus benchmark.",
            doi="10.1000/new-work",
            year=2026,
            citation_count=1,
            source="arxiv",
        ),
    ]
    monkeypatch.setattr(cli_mod, "get_config", lambda: cfg)
    import research_hub.search as search_mod

    monkeypatch.setattr(search_mod, "search_papers", lambda *a, **k: list(batch))

    rc = _search("multi-agent consensus", 10, emit_json=True, screen=True)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    summary = payload["screening_summary"]
    assert summary["retrieved"] == 2
    assert summary["retrieved_total"] == 2
    assert summary["returned_after_limit"] == 2
    assert summary["already_in_library"] == 1
    assert summary["assessed"] == 2
    assert summary["excluded"] == 0
    by_doi = {row["doi"]: row for row in payload["results"]}
    assert by_doi[known_doi]["already_in_library"] is True
    assert by_doi["10.1000/new-work"]["already_in_library"] is False
    assert set(by_doi[known_doi]["relevance"]) == {"score", "kept", "tier", "reason"}

    # Plain search without --screen still skips already-ingested unless --include-ingested
    assert _search("multi-agent consensus", 10, emit_json=True, screen=False) == 0
    plain = json.loads(capsys.readouterr().out)
    assert [r["doi"] for r in plain] == ["10.1000/new-work"]

    assert _search("multi-agent consensus", 10, emit_json=True, screen=False, include_ingested=True) == 0
    with_known = json.loads(capsys.readouterr().out)
    assert {r["doi"] for r in with_known} == {known_doi, "10.1000/new-work"}


def test_rank_classic_and_dual_preserve_foundational_classics() -> None:
    classic = SearchResult(
        title="Foundational Proof of Multi-Agent Consensus",
        abstract="Establishes impossibility theorem for multi-agent consensus.",
        year=2002,
        citation_count=1200,
        confidence=0.75,
        source="openalex",
    )
    recent = SearchResult(
        title="Multi-Agent Consensus Demo 2026",
        abstract="Recent multi-agent consensus paper.",
        year=2026,
        citation_count=0,
        confidence=0.75,
        source="arxiv",
    )
    classic_ranked = rank([recent, classic], rank_by="classic", current_year=2026, relevance_query="multi-agent consensus")
    assert classic_ranked[0] is classic

    dual_ranked = rank([recent, classic], rank_by="dual", current_year=2026, relevance_query="multi-agent consensus")
    assert len(dual_ranked) == 2
    assert classic in dual_ranked and recent in dual_ranked

    args = build_parser().parse_args(["search", "consensus", "--rank-by", "dual", "--include-ingested"])
    assert args.rank_by == "dual"
    assert args.include_ingested is True


def test_skills_data_mirror_matches_all_canonical_skills_byte_for_byte() -> None:
    skills_root = ROOT / "skills"
    mirror_root = ROOT / "src" / "research_hub" / "skills_data"
    for canonical in sorted(skills_root.rglob("*")):
        if not canonical.is_file():
            continue
        rel = canonical.relative_to(skills_root)
        mirror = mirror_root / rel
        assert mirror.exists(), f"missing skills_data mirror: {rel}"
        assert mirror.read_bytes() == canonical.read_bytes(), f"mirror drift: {rel}"


def test_design_brief_astra_edge_cases_rq_placeholders_tables_and_list_gaps(tmp_path: Path) -> None:
    empty_rq_brief = tmp_path / "empty_rq.md"
    _write_brief(empty_rq_brief, status="reviewed", placeholders=[], rq="")
    res_empty = check_design_brief_readiness(empty_rq_brief)
    assert res_empty["ready_for_downstream"] is False
    assert any("Sharpened RQ" in reason for reason in res_empty["blocking_reasons"])

    missing_ph_brief = tmp_path / "missing_ph.md"
    missing_ph_brief.write_text(
        "---\nproject: T\nstage: design\nstatus: reviewed\n---\n\n"
        "## 1. Research question\n\n**Sharpened RQ**:\nConcrete RQ\n\n",
        encoding="utf-8",
    )
    res_missing = check_design_brief_readiness(missing_ph_brief)
    assert res_missing["ready_for_downstream"] is False
    assert any("placeholder_segments must be explicitly declared" in r for r in res_missing["blocking_reasons"])

    null_ph_brief = tmp_path / "null_ph.md"
    null_ph_brief.write_text(
        "---\nproject: T\nstage: design\nstatus: reviewed\nplaceholder_segments: null\n---\n\n"
        "## 1. Research question\n\n**Sharpened RQ**:\nConcrete RQ\n\n",
        encoding="utf-8",
    )
    res_null = check_design_brief_readiness(null_ph_brief)
    assert res_null["ready_for_downstream"] is False
    assert any("placeholder_segments must be a YAML list" in r for r in res_null["blocking_reasons"])

    table_todo_brief = tmp_path / "table_todo.md"
    table_todo_brief.write_text(
        "---\nproject: T\nstage: design\nstatus: reviewed\nsource: topic_dossier.gaps.yml#G1\nplaceholder_segments: []\n---\n\n"
        "## 1. Research question\n\n**Sharpened RQ**:\nConcrete RQ\n\n"
        "## 5. Risk register\n\n| # | Risk | Early-warning signal | Mitigation |\n"
        "|---|---|---|---|\n| 1 | Access | _TODO_ | Verify |\n",
        encoding="utf-8",
    )
    gaps_list = tmp_path / "topic_dossier.gaps.yml"
    gaps_list.write_text("- not-a-mapping\n", encoding="utf-8")
    res_table = check_design_brief_readiness(table_todo_brief, dossier_gaps_path=gaps_list)
    assert res_table["ready_for_downstream"] is True
    assert any("1 advisory _TODO_ item" in w for w in res_table["advisory_warnings"])
    assert any("must be a YAML mapping" in w for w in res_table["advisory_warnings"])


def test_workflow_runtime_rejects_brief_only_or_unready_brief_on_execute(tmp_path: Path) -> None:
    import hashlib

    research_dir = tmp_path / ".research"
    research_dir.mkdir(parents=True)
    brief = research_dir / "design_brief.md"
    _write_brief(brief, status="draft", placeholders=["sec3"])
    brief_sha = hashlib.sha256(brief.read_bytes()).hexdigest()

    init = initialize_workflow(tmp_path, workflow_id="wf-brief-gate")
    state_path = Path(init["state_path"])
    doc = yaml.safe_load(state_path.read_text(encoding="utf-8"))
    doc["current_stage"] = "execute"
    doc["artifacts"] = [
        {
            "path": ".research/design_brief.md",
            "stage": "design",
            "sha256": brief_sha,
            "created_at": "2026-11-28T00:00:00Z",
        }
    ]
    findings_only = validate_state_document(doc)
    assert any(f["path"] == "$.current_stage" for f in findings_only)

    doc["decisions"] = [
        {
            "action_id": "approve-brief",
            "action_hash": "a" * 64,
            "gate": "scope_commitment",
            "outcome": "accept",
            "scope": [".research/design_brief.md"],
            "parameters_hash": "b" * 64,
            "resource_bounds": {},
            "decided_at": "2026-11-28T00:00:00Z",
            "decided_by": "human:advisor",
            "rationale": "Proceed",
            "authorization_source": "local_tty",
        }
    ]
    state_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    findings_disk = validate_state_document(doc, state_path=state_path)
    assert any(f["path"] == "$.artifacts[0]" for f in findings_disk)
    val = validate_workflow(state_path)
    assert val["ok"] is False
    assert any(f["path"] == "$.artifacts[0]" for f in val["findings"])


def test_mcp_workflow_initialize_project_id_mismatch_and_derived_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RESEARCH_HUB_WORKFLOW_ROOT", str(tmp_path))
    project_root = tmp_path / "repo"
    project_root.mkdir()
    init_fn = getattr(mcp_server.workflow_initialize, "fn", mcp_server.workflow_initialize)
    bad_mismatch = init_fn(
        project_root=str(project_root),
        project_id="alpha",
        state_path=str(project_root / ".research" / "projects" / "beta" / "workflow_state.yml"),
    )
    assert bad_mismatch["ok"] is False
    assert "does not match" in bad_mismatch["error"]

    bad_wf_id = init_fn(
        project_root=str(project_root),
        workflow_id="wrong-id",
        state_path=str(project_root / ".research" / "projects" / "beta" / "workflow_state.yml"),
    )
    assert bad_wf_id["ok"] is False
    assert "workspace-beta" in bad_wf_id["error"]

    derived = init_fn(
        project_root=str(project_root),
        state_path=str(project_root / ".research" / "projects" / "beta" / "workflow_state.yml"),
    )
    assert derived["ok"] is True
    assert derived["state"]["workflow_id"] == "workspace-beta"


def test_context_audit_deleted_brief_mtime_and_absolute_windows_glob(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    research_dir = tmp_path / ".research"
    research_dir.mkdir(parents=True)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "sample.csv").write_text("x,y\n1,2\n", encoding="utf-8")

    manifest = research_dir / "project_manifest.yml"
    manifest.write_text(
        yaml.safe_dump(
            {
                "project_name": "AuditCheck",
                "research_area": "IR",
                "research_question": "Does it audit cleanly?",
                "current_stage": "design",
                "last_updated": "2026-11-28",
                "provenance": {"brief_sha256": "deadbeef"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (research_dir / "data_dictionary.yml").write_text(
        yaml.safe_dump({"datasets": [{"name": "samples", "path": str(data_dir / "*.csv")}]}, sort_keys=False),
        encoding="utf-8",
    )
    args = SimpleNamespace(vault=str(tmp_path))
    capsys.readouterr()
    rc_missing = context_audit(args, None)
    out_missing = capsys.readouterr().out
    assert rc_missing == 0
    assert "design_brief.md is missing" in out_missing
    assert "all paths exist" in out_missing
    assert "1 warning(s)" in out_missing

    manifest.write_text(
        yaml.safe_dump(
            {
                "project_name": "AuditCheck",
                "research_area": "IR",
                "research_question": "Does it audit cleanly?",
                "current_stage": "design",
                "last_updated": "2026-11-28",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    brief = research_dir / "design_brief.md"
    _write_brief(brief, status="reviewed", placeholders=[])
    manifest_mtime = time.time() - 120
    os.utime(manifest, (manifest_mtime, manifest_mtime))
    os.utime(brief, (time.time(), time.time()))
    rc_newer = context_audit(args, None)
    out_newer = capsys.readouterr().out
    assert rc_newer == 0
    assert "design_brief.md is newer than project_manifest.yml" in out_newer


def test_task_handoff_non_writing_skill_succeeds_even_with_writing_adapter_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import research_hub.workspace.writing as writing_mod

    class _StrictBundle:
        sha256 = "f" * 64

        def bind(self, workspace, project_id):
            state = workspace.root / ".research" / "projects" / project_id / "manuscript_state.json"
            state.parent.mkdir(parents=True, exist_ok=True)
            state.write_text(json.dumps({"project": {"id": project_id}}), encoding="utf-8")
            return state

        def instructions(self, skill_name):
            raise AssertionError(f"WritingAdapter.instructions should not run for {skill_name}")

    monkeypatch.setenv("RESEARCH_HUB_WRITING_ADAPTER", str(tmp_path))
    monkeypatch.setattr(writing_mod, "WritingAdapter", _StrictBundle)

    ws = Workspace(tmp_path)
    proj = ws.create_project(id="bundled-framing", title="Bundled Framing")
    src = tmp_path / "inputs" / "note.md"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text("# Background\n\nEvidence note.\n", encoding="utf-8")
    ws.register_artifact(proj["id"], path="inputs/note.md", role="evidence")
    svc = TaskService(ws)
    task = svc.create(proj["id"], operation="frame", mode="handoff", instructions="Frame next step")
    assert task["request"]["skill"] == "gap-to-topic"

    handed = svc.handoff(task["id"])
    assert handed["ok"] is True
    assert handed["packet"]["skill"] == "gap-to-topic"
    assert "gap-to-topic" in handed["packet"]["skill_material"]["skills/gap-to-topic/SKILL.md"]


def test_adversarial_search_preserves_rank_by_and_ordinary_search_emits_pre_limit_total(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import research_hub.search as search_mod
    from research_hub.search import fallback as fallback_mod

    seen_rank_by: list[str] = []

    def _fake_search_papers(query, *, limit=20, **kwargs):
        seen_rank_by.append(kwargs.get("rank_by"))
        return [
            SearchResult(
                title=f"Hit {i} for {query}",
                abstract="Relevant text",
                year=2000 + i,
                citation_count=500 - i,
                confidence=0.8,
                source="openalex",
                doi=f"10.1000/{i}",
            )
            for i in range(3)
        ][:limit]

    monkeypatch.setattr("research_hub.search.query_expansion.expand_query", lambda q, max_variants=5, llm_cli=None: [q, f"{q} benchmark"])
    monkeypatch.setattr(fallback_mod, "search_papers", _fake_search_papers)
    _, _ = fallback_mod.adversarial_search("consensus", limit=2, rank_by="classic")
    assert seen_rank_by == ["classic", "classic"]

    cfg = SimpleNamespace(research_hub_dir=tmp_path / ".rh")
    cfg.research_hub_dir.mkdir()
    DedupIndex().save(cfg.research_hub_dir / "dedup_index.json")
    monkeypatch.setattr(cli_mod, "get_config", lambda: cfg)

    def _recording_search_papers(query, *, limit=20, **_kwargs):
        fallback_mod._record_pre_limit_count(3)
        return [
            SearchResult(
                title=f"Consensus Study {i}",
                abstract="Consensus mechanism evaluation.",
                year=2024 - i,
                citation_count=100 - i,
                confidence=0.9,
                source="openalex",
                doi=f"10.5555/{i}",
            )
            for i in range(3)
        ][:limit]

    monkeypatch.setattr(search_mod, "search_papers", _recording_search_papers)
    rc = _search("consensus", 1, emit_json=True, screen=True)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["screening_summary"]["retrieved_total"] == 3
    assert payload["screening_summary"]["returned_after_limit"] == 1
    assert payload["screening_summary"]["assessed"] == 1
    assert payload["screening_summary"]["excluded"] == 0


def test_design_brief_rejects_comments_hr_h3_bold_todo_and_escaping_source_and_handles_scalar_gaps(
    tmp_path: Path,
) -> None:
    for rq_body in (
        "",
        "<!-- empty comment only -->",
        "---",
        "***",
        "___",
        "**_TODO_**",
        "`_TODO_`",
        "- _TODO_",
        "- _TODO_\n- _TODO_",
        "- [ ] _TODO_",
        "- [ ] _TODO_\n- [ ] _TODO_",
        "[TODO]",
        "<TODO>",
        "1. [ ] _TODO_",
        "_TODO: Confirm the study population\nwith the advisor_",
        "> - _TODO_\n> - _TODO_",
        "\n### Explicit nonclaims\nDoes not generalize.",
    ):
        brief = tmp_path / "bad_rq.md"
        brief.write_text(
            "---\nproject: T\nstage: design\nstatus: reviewed\nplaceholder_segments: []\n---\n\n"
            "## 1. Research question\n\n"
            "**Sharpened RQ** (one sentence, answerable in the relevant field):\n"
            f"{rq_body}\n\n"
            "**Falsification condition** (if applicable; otherwise evidence or argument\n"
            "that would challenge or revise the proposed answer):\n"
            "Does not apply.\n",
            encoding="utf-8",
        )
        res = check_design_brief_readiness(brief)
        assert res["ready_for_downstream"] is False, f"unexpected pass for {rq_body!r}"

    bold_rq = tmp_path / "bold_rq.md"
    bold_rq.write_text(
        "---\nproject: T\nstage: design\nstatus: reviewed\nplaceholder_segments: []\n"
        "source: ../../outside.yml#G1\n---\n\n"
        "## 1. Research question\n\n**Sharpened RQ**:\n**Can LLM agents predict Y?**\n\n"
        "1. [ ] _TODO_\n+ _TODO_\n",
        encoding="utf-8",
    )
    res_bold = check_design_brief_readiness(bold_rq, dossier_gaps_path=tmp_path / "missing.gaps.yml")
    assert res_bold["ready_for_downstream"] is True
    assert "2 advisory _TODO_ item" in " ".join(res_bold["advisory_warnings"])
    assert any("escapes design brief directory" in w for w in res_bold["advisory_warnings"])

    scalar_gaps = tmp_path / "scalar.gaps.yml"
    scalar_gaps.write_text("gaps: 5\n", encoding="utf-8")
    clean_brief = tmp_path / "clean.md"
    clean_brief.write_text(
        "---\nproject: T\nstage: design\nstatus: reviewed\nsource: scalar.gaps.yml#G1\nplaceholder_segments: []\n---\n\n"
        "## 1. Research question\n\n**Sharpened RQ**:\nValid RQ\n\n",
        encoding="utf-8",
    )
    res_scalar = check_design_brief_readiness(clean_brief, dossier_gaps_path=scalar_gaps)
    assert res_scalar["ready_for_downstream"] is True
    assert any("must be a YAML list" in w for w in res_scalar["advisory_warnings"])


def test_workflow_runtime_hardening_case_escape_hash_and_mutators(tmp_path: Path, monkeypatch) -> None:
    import hashlib
    from research_hub.workflow_runtime import resume_workflow

    monkeypatch.setenv("RESEARCH_HUB_WORKFLOW_ROOT", str(tmp_path))
    project_dir = tmp_path / "proj"
    research_dir = project_dir / ".research"
    research_dir.mkdir(parents=True)
    brief = research_dir / "design_brief.md"
    _write_brief(brief, status="draft", placeholders=[2])
    brief_sha = hashlib.sha256(brief.read_bytes()).hexdigest()

    init = initialize_workflow(project_dir, workflow_id="wf-hardened")
    state_path = Path(init["state_path"])
    doc = yaml.safe_load(state_path.read_text(encoding="utf-8"))
    doc["current_stage"] = "execute"
    doc["artifacts"] = [
        {"path": ".research/DESIGN_BRIEF.MD", "stage": "execute", "sha256": brief_sha, "created_at": "2026-11-28T00:00:00Z"}
    ]
    assert any(f["path"] == "$.current_stage" for f in validate_state_document(doc))

    # Orientation-stage artifacts alone cannot satisfy post-design downstream grounding.
    orient_only_doc = yaml.safe_load(state_path.read_text(encoding="utf-8"))
    orient_only_doc["current_stage"] = "execute"
    orient_only_doc["artifacts"] = [
        {"path": ".research/project_manifest.yml", "stage": "orient", "sha256": "c" * 64, "created_at": "2026-11-28T00:00:00Z"}
    ]
    assert any(f["path"] == "$.current_stage" for f in validate_state_document(orient_only_doc))

    doc["artifacts"][0]["path"] = ".research/design_brief.md"
    doc["decisions"] = [
        {
            "action_id": "approve-brief",
            "action_hash": "a" * 64,
            "gate": "scope_commitment",
            "outcome": "accept",
            "scope": [".research/design_brief.md"],
            "parameters_hash": "b" * 64,
            "resource_bounds": {},
            "decided_at": "2026-11-28T00:00:00Z",
            "decided_by": "human:advisor",
            "rationale": "Proceed",
            "authorization_source": "local_tty",
        }
    ]
    state_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    with pytest.raises(WorkflowContractError, match="not ready for downstream"):
        resume_workflow(state_path)
    with pytest.raises(WorkflowContractError, match="not ready for downstream"):
        prepare_external_action(state_path, {"action_id": "write-ext", "payload": {"x": 1}})

    doc["artifacts"][0]["path"] = ".research/missing/design_brief.md"
    assert any("missing on disk" in f["message"] for f in validate_state_document(doc, state_path=state_path))
    doc["artifacts"][0]["path"] = ".research/design_brief.md"

    # Ready brief with mismatched sha256 or traversal must fail closed too
    _write_brief(brief, status="reviewed", placeholders=[], rq="Solid RQ")
    doc["artifacts"][0]["sha256"] = "0" * 64
    assert any(f["path"] == "$.artifacts[0].sha256" for f in validate_state_document(doc, state_path=state_path))

    doc["artifacts"][0]["path"] = "../outside/design_brief.md"
    doc["artifacts"][0]["sha256"] = hashlib.sha256(brief.read_bytes()).hexdigest()
    assert any(f["path"] == "$.artifacts[0].path" for f in validate_state_document(doc, state_path=state_path))


def test_mcp_rejects_nested_yaml_and_context_audit_catches_from_gap_status_skew_and_gaps_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("RESEARCH_HUB_WORKFLOW_ROOT", str(tmp_path))
    project_root = tmp_path / "repo"
    project_root.mkdir()
    init_fn = getattr(mcp_server.workflow_initialize, "fn", mcp_server.workflow_initialize)
    bad_ext = init_fn(
        project_root=str(project_root),
        state_path=str(project_root / ".research" / "projects" / "beta" / "workflow_state.yaml"),
    )
    assert bad_ext["ok"] is False

    research_dir = tmp_path / "ctx" / ".research"
    research_dir.mkdir(parents=True)
    manifest = research_dir / "project_manifest.yml"
    manifest.write_text(
        yaml.safe_dump(
            {
                "project_name": "P",
                "research_area": "IR",
                "research_question": "Q",
                "current_stage": "design",
                "last_updated": "2026-11-28",
                "provenance": {"from_gap": "topic_dossier.gaps.yml#G1"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (research_dir / "topic_dossier.gaps.yml").write_text("gaps: 5\n", encoding="utf-8")
    capsys.readouterr()
    assert context_audit(SimpleNamespace(vault=str(tmp_path / "ctx")), None) == 0
    out1 = capsys.readouterr().out
    assert "design_brief.md is missing" in out1
    assert "must be a YAML list" in out1
    assert "all checks passed" not in out1

    brief = research_dir / "design_brief.md"
    _write_brief(brief, status="draft", placeholders=[], rq="Draft RQ")
    now_t = time.time()
    os.utime(manifest, (now_t - 0.5, now_t - 0.5))
    os.utime(brief, (now_t, now_t))
    manifest.write_text(
        yaml.safe_dump(
            {
                "project_name": "P",
                "research_area": "IR",
                "research_question": "Q",
                "current_stage": "design",
                "last_updated": "2026-11-28",
                "provenance": {"from_gap": "topic_dossier.gaps.yml#G1", "brief_status": "reviewed"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    os.utime(manifest, (now_t - 0.5, now_t - 0.5))
    os.utime(brief, (now_t, now_t))
    assert context_audit(SimpleNamespace(vault=str(tmp_path / "ctx")), None) == 0
    out2 = capsys.readouterr().out
    assert "disagrees with design_brief.md status" in out2
    assert "design_brief.md is newer than project_manifest.yml" in out2

    # Valid default dossier must not mask malformed selected source dossier
    (research_dir / "topic_dossier.gaps.yml").write_text("gaps: []\n", encoding="utf-8")
    selected_dir = research_dir / "selected"
    selected_dir.mkdir(exist_ok=True)
    (selected_dir / "topic_dossier.gaps.yml").write_text("gaps: 5\n", encoding="utf-8")
    brief.write_text(
        "---\nproject: P\nstage: design\nstatus: reviewed\nsource: selected/topic_dossier.gaps.yml#G1\nplaceholder_segments: []\n---\n\n"
        "## 1. Research question\n\n**Sharpened RQ**:\nSolid RQ\n\n",
        encoding="utf-8",
    )
    assert context_audit(SimpleNamespace(vault=str(tmp_path / "ctx")), None) == 0
    out3 = capsys.readouterr().out
    assert "must be a YAML list" in out3
    assert "all checks passed" not in out3

    (selected_dir / "topic_dossier.gaps.yml").unlink()
    assert context_audit(SimpleNamespace(vault=str(tmp_path / "ctx")), None) == 0
    out4 = capsys.readouterr().out
    assert "referenced by design_brief.md is missing" in out4
    assert "all checks passed" not in out4

    # Missing referenced gap id (#G1 when file only contains G2) must also warn
    (selected_dir / "topic_dossier.gaps.yml").write_text(
        yaml.safe_dump({"gaps": [{"id": "G2", "statement": "Other gap"}]}, sort_keys=False),
        encoding="utf-8",
    )
    assert context_audit(SimpleNamespace(vault=str(tmp_path / "ctx")), None) == 0
    out5 = capsys.readouterr().out
    assert "does not contain referenced gap id" in out5
    assert "disagrees with design_brief.md source" in out5
    assert "all checks passed" not in out5

    # Source without #<gap_id> fragment must also warn rather than passing silently
    brief.write_text(
        "---\nproject: P\nstage: design\nstatus: reviewed\nsource: selected/topic_dossier.gaps.yml#\nplaceholder_segments: []\n---\n\n"
        "## 1. Research question\n\n**Sharpened RQ**:\nSolid RQ\n\n",
        encoding="utf-8",
    )
    assert context_audit(SimpleNamespace(vault=str(tmp_path / "ctx")), None) == 0
    out6 = capsys.readouterr().out
    assert "missing '#<gap_id>' fragment" in out6
    assert "all checks passed" not in out6

    # Populated provenance.from_gap with empty brief source must warn
    brief.write_text(
        "---\nproject: P\nstage: design\nstatus: reviewed\nsource: \"\"\nplaceholder_segments: []\n---\n\n"
        "## 1. Research question\n\n**Sharpened RQ**:\nSolid RQ\n\n",
        encoding="utf-8",
    )
    assert context_audit(SimpleNamespace(vault=str(tmp_path / "ctx")), None) == 0
    out7 = capsys.readouterr().out
    assert "disagrees with design_brief.md source" in out7
    assert "all checks passed" not in out7

    # Fragment-only #G1 pointer must warn when default dossier is missing
    (research_dir / "topic_dossier.gaps.yml").unlink()
    brief.write_text(
        "---\nproject: P\nstage: design\nstatus: reviewed\nsource: \"#G1\"\nplaceholder_segments: []\n---\n\n"
        "## 1. Research question\n\n**Sharpened RQ**:\nSolid RQ\n\n",
        encoding="utf-8",
    )
    assert context_audit(SimpleNamespace(vault=str(tmp_path / "ctx")), None) == 0
    out8 = capsys.readouterr().out
    assert "is missing" in out8
    assert "all checks passed" not in out8

    # Draft brief with empty placeholder_segments and matching status/hash still warns in audit
    import hashlib
    from research_hub.workflow_runtime import record_external_result

    brief.write_text(
        "---\nproject: P\nstage: design\nstatus: draft\nsource: \"\"\nplaceholder_segments: []\n---\n\n"
        "## 1. Research question\n\n**Sharpened RQ**:\nSolid RQ\n\n",
        encoding="utf-8",
    )
    manifest.write_text(
        yaml.safe_dump(
            {
                "project_name": "P",
                "research_area": "IR",
                "research_question": "Solid RQ",
                "current_stage": "design",
                "last_updated": datetime.now(timezone.utc).date().isoformat(),
                "provenance": {
                    "brief_status": "draft",
                    "brief_sha256": hashlib.sha256(brief.read_bytes()).hexdigest(),
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assert context_audit(SimpleNamespace(vault=str(tmp_path / "ctx")), None) == 0
    out9 = capsys.readouterr().out
    assert "design_brief.md not ready:" in out9
    assert "all checks passed" not in out9

    # Completed external action reconciliation must still succeed if brief changed mid-flight
    ext_proj = tmp_path / "ext_proj"
    (ext_proj / ".research").mkdir(parents=True)
    ext_brief = ext_proj / ".research" / "design_brief.md"
    _write_brief(ext_brief, status="reviewed", placeholders=[], rq="Solid RQ")
    ext_init = initialize_workflow(ext_proj, workflow_id="wf-reconcile")
    ext_state = Path(ext_init["state_path"])
    ext_doc = yaml.safe_load(ext_state.read_text(encoding="utf-8"))
    ext_doc["current_stage"] = "execute"
    ext_doc["decisions"] = [
        {
            "action_id": "approve-brief",
            "action_hash": "a" * 64,
            "gate": "scope_commitment",
            "outcome": "accept",
            "scope": [".research/design_brief.md"],
            "parameters_hash": "b" * 64,
            "resource_bounds": {},
            "decided_at": "2026-11-28T00:00:00Z",
            "decided_by": "human:advisor",
            "rationale": "Proceed",
            "authorization_source": "local_tty",
        }
    ]
    ext_doc["artifacts"] = [
        {
            "path": ".research/design_brief.md",
            "stage": "design",
            "sha256": hashlib.sha256(ext_brief.read_bytes()).hexdigest(),
            "created_at": "2026-11-28T00:00:00Z",
        }
    ]
    ext_state.write_text(yaml.safe_dump(ext_doc, sort_keys=False), encoding="utf-8")
    prepared = prepare_external_action(ext_state, {"action_id": "write-zotero", "payload": {"k": "v"}})
    _write_brief(ext_brief, status="draft", placeholders=[2], rq="Edited after write")
    recorded = record_external_result(ext_state, action_hash=prepared["action_hash"], result_ref="zotero:1")
    assert recorded["ok"] is True
    assert recorded["state"]["pending_external_action"] is None

    # Human stop decisions (cancel / decline) must remain possible even when brief was edited/deleted
    from research_hub.workflow_runtime import decide_workflow

    ext_doc_pending = yaml.safe_load(ext_state.read_text(encoding="utf-8"))
    action_hash = "d" * 64
    ext_doc_pending["status"] = "waiting_for_human"
    ext_doc_pending["pending_action"] = {
        "action_id": "run-pilot",
        "action_hash": action_hash,
        "gate": "experiment_authorization",
        "tool": "executor",
        "mode": "write",
        "scope": ["scripts/run.py"],
        "input_hashes": [],
        "parameters_hash": "e" * 64,
        "resource_bounds": {},
        "retry_count": 0,
        "max_retries": 1,
        "validation_contract": "Run bounded pilot",
    }
    ext_state.write_text(yaml.safe_dump(ext_doc_pending, sort_keys=False), encoding="utf-8")
    ext_brief.unlink()
    cancelled = decide_workflow(
        ext_state,
        outcome="cancel",
        actor="human:advisor",
        rationale="Stop after brief deleted",
        action_hash=action_hash,
    )
    assert cancelled["state"]["status"] == "cancelled"
    assert validate_workflow(ext_state)["ok"] is True

    # Directory in source: must report missing gracefully rather than crashing
    dir_source_brief = ext_proj / ".research" / "dir_brief.md"
    dir_source_brief.write_text(
        "---\nproject: P\nstage: design\nstatus: reviewed\nsource: .#G1\nplaceholder_segments: []\n---\n\n"
        "## 1. Research question\n\n**Sharpened RQ**:\nSolid RQ\n\n",
        encoding="utf-8",
    )
    dir_res = check_design_brief_readiness(dir_source_brief, dossier_gaps_path=ext_proj / ".research" / "missing.gaps.yml")
    assert any("is missing" in w for w in dir_res["advisory_warnings"])


def test_malformed_yaml_errors_are_redacted_and_contribution_typing_permits_reframing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = "PRIVATE_SENTINEL_DO_NOT_LEAK"
    secret_tag = "private_sentinel_tag"
    bad_yaml = f"project_name: {secret}\nkey: !{secret_tag} [unclosed\n"
    research = tmp_path / "redact" / ".research"
    research.mkdir(parents=True)
    for name in (
        "project_manifest.yml",
        "experiment_matrix.yml",
        "data_dictionary.yml",
        "topic_dossier.gaps.yml",
    ):
        (research / name).write_text(bad_yaml, encoding="utf-8")
    bad_brief = research / "design_brief.md"
    bad_brief.write_text(f"---\n{bad_yaml}---\n\n## 1. Research question\n", encoding="utf-8")

    readiness = check_design_brief_readiness(bad_brief, dossier_gaps_path=research / "topic_dossier.gaps.yml")
    assert readiness["ready_for_downstream"] is False
    combined_reasons = " | ".join(readiness["blocking_reasons"] + readiness["advisory_warnings"])
    assert "YAML parse error" in combined_reasons
    assert secret not in combined_reasons
    assert secret_tag not in combined_reasons

    assert context_audit(SimpleNamespace(vault=str(tmp_path / "redact")), None) == 0
    audit_out = capsys.readouterr().out
    assert "YAML parse error" in audit_out
    assert secret not in audit_out
    assert secret_tag not in audit_out

    for rel in (
        ROOT / "skills" / "gap-to-topic" / "references" / "contribution-typing.md",
        ROOT / "src" / "research_hub" / "skills_data" / "gap-to-topic" / "references" / "contribution-typing.md",
    ):
        text = rel.read_text(encoding="utf-8")
        normalized = " ".join(text.split())
        assert "| **reframing** |" in normalized
        assert "`problem-solving`, `incremental`, or `reframing`" in normalized
        assert "# | incremental | reframing | borderline" in normalized


def test_adversarial_screened_search_reports_true_pre_limit_total_across_variants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from research_hub.search import fallback as fallback_mod

    cfg = SimpleNamespace(research_hub_dir=tmp_path / ".rh")
    cfg.research_hub_dir.mkdir()
    DedupIndex().save(cfg.research_hub_dir / "dedup_index.json")
    monkeypatch.setattr(cli_mod, "get_config", lambda: cfg)
    monkeypatch.setattr(
        "research_hub.search.query_expansion.expand_query",
        lambda q, max_variants=5, llm_cli=None: [f"{q} alpha", f"{q} beta"],
    )

    class _FakeBackend:
        name = "fake"

        def search(self, query, limit=20, year_from=None, year_to=None):
            tag = "a" if query.endswith("alpha") else "b"
            return [
                SearchResult(
                    title=f"Consensus {tag} paper {i}",
                    abstract="Multi-agent consensus evaluation.",
                    year=2020,
                    citation_count=100 - i,
                    confidence=0.9,
                    source="openalex",
                    doi=f"10.9000/{tag}-{i}",
                )
                for i in range(40)
            ]

    monkeypatch.setitem(fallback_mod._BACKEND_REGISTRY, "fake", _FakeBackend)
    rc = _search(
        "consensus",
        1,
        backends=("fake",),
        emit_json=True,
        screen=True,
        adversarial=True,
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["screening_summary"]["retrieved_total"] == 80
    assert payload["screening_summary"]["returned_after_limit"] == 1
    assert payload["screening_summary"]["assessed"] == 1
