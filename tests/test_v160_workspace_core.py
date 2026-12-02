"""v1.6.0 workspace core invariants: P0-1 redaction, P1-3 recovery/re-propose, P1-4/P1-5 authority/rebind/wrappers/preview."""

from __future__ import annotations

import hashlib
import json
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import zipfile

import pytest

from research_hub.cli import main as cli_main
from research_hub.mcp_server import workspace_action, workspace_project
from research_hub.workspace.actions import ActionService
from research_hub.workspace.core import (
    Workspace,
    WorkspaceError,
    digest,
    encoded,
    file_hash,
    now,
)
from research_hub.workspace import research_draft as draft_route
from research_hub.workspace.server import WorkspaceServer
from research_hub.workspace.service import call_workspace
from research_hub.workspace.tasks import TaskService, _LOCAL_HUMAN
from research_hub.workspace.writing import PREFIX, SCRIPTS, WritingAdapter


def _build_fixture_writing_bundle(root, *, extra_scripts: dict[str, str] | None = None):
    """Create a self-contained hash-verified WritingAdapter fixture bundle."""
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
    if extra_scripts:
        for script_name, code in extra_scripts.items():
            files_content[PREFIX + "scripts/" + script_name] = code

    files_hashes: dict[str, str] = {}
    for rel, text in files_content.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
        files_hashes[rel] = file_hash(target)

    manifest = {
        "schema_version": 1,
        "id": "academic-writing-skills",
        "adapter_version": "1.7.1-fixture",
        "entrypoints": {"state_template": PREFIX + "assets/manuscript_state_template.json"},
        "operations": operations,
        "files": files_hashes,
    }
    (root / "adapter.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return WritingAdapter(root)


def _create_abstract_draft_with_revision(tmp_path):
    ws = Workspace(tmp_path)
    ws.create_project(id="study", title="Restricted Study")
    secret_text = "CANARY_SECRET_SOURCE_TEXT_12345"
    (tmp_path / "source.md").write_text(secret_text, encoding="utf-8")
    art = ws.register_artifact("study", path="source.md", role="evidence")
    rec = ws.add_record("study", kind="source", data={"title": "Source", "locator": "https://example.org/src"})
    tasks = TaskService(ws)
    selection = {"artifact_id": art["id"], "source_record_id": rec["id"], "start": 0, "end": len(secret_text)}
    t1 = tasks.create("study", operation=draft_route.OPERATION, mode="handoff", source_selection=selection)
    r1 = tasks.import_result(
        t1["id"],
        draft_response={
            "summary": [{"text": f"Summary quoting {secret_text}", "quote": secret_text}],
            "findings": [],
            "methodology": [],
            "limitations": [],
        },
        input_hash=digest(t1["request"]),
    )
    t_rev = tasks.decide(
        t1["id"],
        outcome="revise",
        actor="reviewer",
        rationale=f"Revise rationale mentioning {secret_text}",
        action_hash=r1["action_hash"],
        proof=_LOCAL_HUMAN,
    )
    r2 = tasks.import_result(
        t1["id"],
        draft_response={
            "summary": [{"text": f"Revised summary with {secret_text}", "quote": secret_text}],
            "findings": [],
            "methodology": [],
            "limitations": [],
        },
        input_hash=digest(t_rev["request"]),
    )
    accepted = tasks.decide(
        t1["id"],
        outcome="accept",
        actor="reviewer",
        rationale="Accept v2",
        action_hash=r2["action_hash"],
        proof=_LOCAL_HUMAN,
    )
    return ws, accepted, secret_text


def _make_minimal_docx(path, *, tracked_changes=False, comments=False):
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>"
        '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Introduction</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>First body paragraph.</w:t></w:r>'
        + ('<w:ins w:id="1" w:author="A"><w:r><w:t> Added text.</w:t></w:r></w:ins>' if tracked_changes else "")
        + "</w:p>"
        "<w:tbl>"
        "<w:tr><w:tc><w:p><w:r><w:t>A</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>B</w:t></w:r></w:p></w:tc></w:tr>"
        "<w:tr><w:tc><w:p><w:r><w:t>1</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>2</w:t></w:r></w:p></w:tc></w:tr>"
        "<w:tr><w:tc><w:p><w:r><w:t>3</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>4</w:t></w:r></w:p></w:tc></w:tr>"
        "</w:tbl>"
        "</w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", doc_xml)
        if comments:
            zf.writestr(
                "word/comments.xml",
                '<?xml version="1.0" encoding="UTF-8"?><w:comments xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>',
            )


def test_p0_1_pre_approval_redaction_and_legacy_read_stripping(tmp_path, monkeypatch):
    monkeypatch.delenv("RESEARCH_HUB_WRITING_ADAPTER", raising=False)
    ws, accepted, secret_text = _create_abstract_draft_with_revision(tmp_path)
    actions = ActionService(ws)

    # include_restricted_sources=True must STILL redact all restricted text pre-approval
    prep = call_workspace(
        ws.root,
        "action",
        "prepare",
        {"project_id": "study", "task_ids": [accepted["id"]], "include_restricted_sources": True},
    )
    assert prep["ok"] is True
    action = prep["action"]
    assert secret_text not in encoded(action)
    pkt_task = action["packet"]["tasks"][0]
    expected_marker = "[redacted until approved local ZIP delivery; verified locally via restricted_local_receipts]"
    assert pkt_task["request"]["research_draft"]["source_pack"]["text"] == expected_marker
    assert pkt_task["request"]["revision_instruction"] == expected_marker
    assert pkt_task["request"]["revision_context"]["prose"] == expected_marker
    assert pkt_task["result"]["prose"] == expected_marker
    assert pkt_task["attempts"][0]["decision"]["rationale"] == expected_marker
    assert pkt_task["attempts"][0]["result"]["prose"] == expected_marker
    assert action["packet"]["files"]  # candidate hashes kept
    assert pkt_task["result"]["artifacts"]  # {path, sha256} kept
    assert "source.md" in action["packet"]["restricted_local_receipts"]
    assert any(p.endswith("selected-source.txt") for p in action["packet"]["restricted_local_receipts"])

    # Snapshot actions and MCP action reads must never expose secret_text
    assert secret_text not in encoded(ws.snapshot("study")["actions"])
    mcp_proj_fn = getattr(workspace_project, "fn", workspace_project)
    mcp_act_fn = getattr(workspace_action, "fn", workspace_action)
    assert secret_text not in encoded(mcp_proj_fn(str(ws.root), "show", {"project_id": "study"})["actions"])
    assert secret_text not in encoded(mcp_act_fn(str(ws.root), "show", {"action_id": action["id"]}))

    # include_restricted_sources=False retains external redaction marker and omits restricted files
    prep_ext = call_workspace(
        ws.root,
        "action",
        "prepare",
        {"project_id": "study", "task_ids": [accepted["id"]], "include_restricted_sources": False},
    )
    assert prep_ext["ok"] is True
    assert secret_text not in encoded(prep_ext["action"])
    ext_task = prep_ext["action"]["packet"]["tasks"][0]
    assert ext_task["request"]["research_draft"]["source_pack"]["text"].startswith("[redacted from external delivery")
    assert not any(p.endswith("selected-source.txt") for p in prep_ext["action"]["packet"]["files"])

    # Once approved and executed, ZIP packs the approved files
    actions.decide(
        action["id"],
        outcome="accept",
        actor="lead",
        rationale="Approve local ZIP",
        action_hash=action["action_hash"],
        proof=_LOCAL_HUMAN,
    )
    delivered = actions.execute(action["id"])
    assert delivered["status"] == "completed"
    with zipfile.ZipFile(ws.root / delivered["receipt"]["path"]) as zf:
        sel = [m for m in zf.namelist() if m.endswith("selected-source.txt")]
        assert sel and zf.read(sel[0]).decode("utf-8") == secret_text

    # Legacy pre-v1.6.0 unredacted DB row must be stripped on read while preserving action_hash
    legacy_pkt = {
        "schema_version": 1,
        "kind": "accepted-proposal-delivery",
        "project": ws.project("study"),
        "tasks": [accepted],
        "files": action["packet"]["files"],
        "restricted_local_receipts": {},
        "include_restricted_sources": True,
        "release_authorization": "not_publication_authorization",
    }
    legacy_hash = digest(legacy_pkt)
    legacy_action = {
        "id": "legacyaction001",
        "project_id": "study",
        "kind": "delivery_bundle",
        "status": "awaiting_human",
        "action_hash": legacy_hash,
        "packet": legacy_pkt,
        "decisions": [],
        "receipt": None,
        "updated_at": now(),
    }
    with ws.db(write=True) as db:
        db.execute("INSERT INTO actions VALUES (?,?,?)", (legacy_action["id"], "study", encoded(legacy_action)))

    redacted = ActionService.redact_action_for_read(legacy_action)
    assert redacted["action_hash"] == legacy_hash
    assert secret_text not in encoded(redacted)
    shown = call_workspace(ws.root, "action", "show", {"action_id": "legacyaction001"})["action"]
    assert shown["action_hash"] == legacy_hash
    assert secret_text not in encoded(shown)
    snap_legacy = next(a for a in ws.snapshot("study")["actions"] if a["id"] == "legacyaction001")
    assert snap_legacy["action_hash"] == legacy_hash
    assert secret_text not in encoded(snap_legacy)

    # Preview on paper-abstract-draft excludes restricted raw selected-source.txt
    abs_preview = call_workspace(ws.root, "task", "preview", {"task_id": accepted["id"]})
    assert abs_preview["ok"] is True
    assert not any(c["path"].endswith("selected-source.txt") for c in abs_preview["candidates"])


def test_p1_3_repropose_and_interrupted_zip_recovery_and_routes(tmp_path, monkeypatch):
    monkeypatch.delenv("RESEARCH_HUB_WRITING_ADAPTER", raising=False)
    ws = Workspace(tmp_path)
    ws.create_project(id="study", title="Delivery Study")
    cand = tmp_path / "proposal.md"
    cand.write_text("# Proposal\nBody\n", encoding="utf-8")
    tasks = TaskService(ws)
    t = tasks.create("study", operation="review")
    t = tasks.import_result(
        t["id"],
        prose="Review prose",
        artifacts=[{"path": "proposal.md", "sha256": file_hash(cand)}],
        input_hash=digest(t["request"]),
    )
    t = tasks.decide(
        t["id"], outcome="accept", actor="lead", rationale="Accept", action_hash=t["action_hash"], proof=_LOCAL_HUMAN
    )
    actions = ActionService(ws)

    # 1. Declining & cancelling allow fresh re-propose with prior_rejected_actions
    a1 = actions.prepare_delivery("study", task_ids=[t["id"]])
    a1 = actions.decide(a1["id"], outcome="decline", actor="lead", rationale="Need tweak", action_hash=a1["action_hash"], proof=_LOCAL_HUMAN)
    a2 = actions.prepare_delivery("study", task_ids=[t["id"]])
    assert a2["id"] != a1["id"]
    assert a2["status"] == "awaiting_human"
    assert a2["action_hash"] == a1["action_hash"]
    assert a2["decisions"] == []
    assert [p["action_id"] for p in a2["prior_rejected_actions"]] == [a1["id"]]
    assert actions.prepare_delivery("study", task_ids=[t["id"]])["id"] == a2["id"]  # deduplicated

    # 2. Pre-existing mismatched target fails closed with conflict without overwriting
    a2 = actions.decide(a2["id"], outcome="accept", actor="lead", rationale="Ship", action_hash=a2["action_hash"], proof=_LOCAL_HUMAN)
    target = ws.root / f".research/deliveries/{a2['id']}.zip"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"EXISTING_CONFLICT")
    with pytest.raises(WorkspaceError) as conflict_exc:
        actions.execute(a2["id"])
    assert conflict_exc.value.code == "conflict"
    assert target.read_bytes() == b"EXISTING_CONFLICT"
    assert actions.get(a2["id"])["status"] == "approved"
    target.unlink()

    # 3. Interrupted pending_external_action with missing output -> inspect, retry, and complete
    payload = actions._payload(actions.get(a2["id"]))
    expected_sha = hashlib.sha256(payload).hexdigest()
    with ws.db(write=True) as db:
        cur = actions.get(a2["id"], db)
        cur.update(status="pending_external_action", expected_sha256=expected_sha, output_path=f".research/deliveries/{a2['id']}.zip")
        actions._save(db, cur)
    leftover_part = target.parent / f".{a2['id']}.deadbeef.part"
    leftover_part.write_bytes(b"partial")

    inspected = actions.recover(a2["id"], resolution="inspect")
    assert not leftover_part.exists()
    assert inspected["status"] == "pending_external_action"
    assert inspected["recovery_state"] == "missing_output"

    retried = actions.recover(a2["id"], resolution="retry")
    assert retried["status"] == "completed"
    assert retried["recovery_state"] == "complete_matching"
    assert target.is_file() and file_hash(target) == expected_sha
    assert retried["recovery_history"]

    # 4. Corrupt output -> inspect preserves file, retry refused, abandon cancels + preserves, then re-propose works
    a3_prep = actions.prepare_delivery("study", task_ids=[t["id"]])
    assert a3_prep["id"] == retried["id"]  # completed deduplicates!
    # Create second task for corrupt recovery test
    cand2 = tmp_path / "proposal2.md"
    cand2.write_text("# Proposal 2\n", encoding="utf-8")
    t2 = tasks.create("study", operation="draft")
    t2 = tasks.import_result(
        t2["id"],
        prose="Draft prose",
        artifacts=[{"path": "proposal2.md", "sha256": file_hash(cand2)}],
        input_hash=digest(t2["request"]),
    )
    t2 = tasks.decide(t2["id"], outcome="accept", actor="lead", rationale="Ok", action_hash=t2["action_hash"], proof=_LOCAL_HUMAN)
    act_c = actions.prepare_delivery("study", task_ids=[t2["id"]])
    act_c = actions.decide(act_c["id"], outcome="accept", actor="lead", rationale="Ship", action_hash=act_c["action_hash"], proof=_LOCAL_HUMAN)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(actions, "reconcile", lambda _id: (_ for _ in ()).throw(RuntimeError("crash")))
        with pytest.raises(RuntimeError):
            actions.execute(act_c["id"])
    corrupt_zip = ws.root / f".research/deliveries/{act_c['id']}.zip"
    corrupt_zip.write_bytes(b"CORRUPT_BYTES")

    insp_c = actions.recover(act_c["id"], resolution="inspect")
    assert insp_c["recovery_state"] == "corrupt_or_conflicting_output"
    assert corrupt_zip.read_bytes() == b"CORRUPT_BYTES"
    with pytest.raises(WorkspaceError) as retry_err:
        actions.recover(act_c["id"], resolution="retry")
    assert retry_err.value.code == "conflict"

    # Exercise HTTP POST /api/v1/actions/<id>/recover and CLI action recover
    server = WorkspaceServer(ws.root, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        req = Request(
            f"http://127.0.0.1:{server.server_port}/api/v1/actions/{act_c['id']}/recover",
            data=json.dumps({"resolution": "abandon"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf},
        )
        res = json.load(urlopen(req, timeout=5))
        assert res["ok"] is True
        assert res["action"]["status"] == "cancelled"
        assert res["action"]["recovery_state"] == "abandoned_corrupt_or_conflicting_output"
        assert corrupt_zip.read_bytes() == b"CORRUPT_BYTES"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    # Re-propose after abandon succeeds and records prior_rejected_actions
    act_c2 = actions.prepare_delivery("study", task_ids=[t2["id"]])
    assert act_c2["id"] != act_c["id"]
    assert act_c2["prior_rejected_actions"][0]["action_id"] == act_c["id"]
    assert act_c2["prior_rejected_actions"][0]["recovery_state"] == "abandoned_corrupt_or_conflicting_output"


def test_p1_4_paper_authority_rebind_and_wrappers(tmp_path, monkeypatch, capsys):
    from research_hub.workspace.core import resolve_project_paper_authority

    bundle_dir = tmp_path / "bundle"
    extra = {
        "build_context_envelope.py": (
            "import json, sys\n"
            "print(json.dumps({'status': 'PASS', 'meta': {'within_budget': True, 'est_tokens': 120}, 'argv': sys.argv[1:]}))\n"
        ),
        "verify_delegate_numbers.py": (
            "import json, sys\n"
            "print(json.dumps({'status': 'PASS', 'findings': [], 'argv': sys.argv[1:]}))\n"
        ),
    }
    adapter = _build_fixture_writing_bundle(bundle_dir, extra_scripts=extra)
    monkeypatch.setenv("RESEARCH_HUB_WRITING_ADAPTER", str(bundle_dir))

    ws = Workspace(tmp_path / "ws")
    ws.create_project(id="p1", title="Project One", contribution_type="empirical_delta")
    ms1 = ws.root / "manuscript_v1.md"
    ms1.write_text("# Intro\nAlpha.\n", encoding="utf-8")
    ws.register_artifact("p1", path="manuscript_v1.md", role="main_manuscript")
    ev1 = ws.root / "evidence.csv"
    ev1.write_text("k,v\nx,1\n", encoding="utf-8")
    ev_art = ws.register_artifact("p1", path="evidence.csv", role="evidence")
    q1 = ws.add_record("p1", kind="question", data={"text": "Question one?"})

    # Ambiguous .paper/ detection
    (ws.root / ".paper").mkdir()
    (ws.root / ".paper/claims.yml").write_text("claims: []\n", encoding="utf-8")
    proj_paper = ws.project_dir("p1") / ".paper"
    proj_paper.mkdir(parents=True)
    (proj_paper / "claims.yml").write_text("claims: []\n", encoding="utf-8")

    snap_amb = ws.snapshot("p1")
    assert snap_amb["paper_authority"]["status"] == "ambiguous"
    assert any("Ambiguous .paper/" in w for w in snap_amb["warnings"])

    with pytest.raises(WorkspaceError) as amb_exc:
        adapter.build_envelope(ws, "p1", target="Intro")
    assert amb_exc.value.code == "ambiguous_paper_authority"

    # Configure explicit paper_dir_scope via CLI & verify multi-project isolation
    assert cli_main(["project", "paper-authority", "--root", str(ws.root), "--project", "p1", "--scope", "project", "--json"]) == 0
    pa_res = json.loads(capsys.readouterr().out)
    assert pa_res["paper_authority"]["status"] == "active"
    assert pa_res["paper_authority"]["scope"] == "project"

    ws.create_project(id="p2", title="Project Two")
    assert resolve_project_paper_authority(ws.root, "p2", project_meta=ws.project("p2"), multi_project=True)["scope"] == "sql_only"

    # Bind, customize human-authored fields, mutate project, then rebind
    state_path = adapter.bind(ws, "p1")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["contract"]["gap"] = "Human-authored gap"
    state["sections"] = [{"id": "sec1", "status": "DRAFTED"}]
    state["review_rounds"] = [{"round": 1, "notes": "Preserve me"}]
    state["contribution_type"] = "methodological"
    state["authority_sources"][0]["status"] = "VERIFIED"
    state["authority_sources"][0]["last_verified"] = "2026-12-01"
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")

    ms2 = ws.root / "manuscript_v2.md"
    ms2.write_text("# Intro\nBeta.\n", encoding="utf-8")
    ms2_art = ws.register_artifact("p1", path="manuscript_v2.md", role="main_manuscript")
    ev1.write_text("k,v\nx,2\n", encoding="utf-8")  # modified evidence without re-registering -> reset UNVERIFIED
    q2 = ws.add_record("p1", kind="question", data={"text": "Question two?"})

    assert any("Manuscript authority needs review:" in w for w in ws.snapshot("p1")["warnings"])

    rebound = call_workspace(ws.root, "manuscript", "rebind", {"project_id": "p1"})
    assert rebound["ok"] is True
    assert rebound["rebind_summary"]["added_artifacts"] == 1
    assert rebound["rebind_summary"]["superseded_artifacts"] == 1
    assert rebound["rebind_summary"]["added_questions"] == 1
    assert rebound["rebind_summary"]["reset_authority_sources"] == 1
    new_state = rebound["state"]
    assert new_state["contract"]["gap"] == "Human-authored gap"
    assert new_state["sections"] == [{"id": "sec1", "status": "DRAFTED"}]
    assert new_state["review_rounds"] == [{"round": 1, "notes": "Preserve me"}]
    assert new_state["contribution_type"] == "methodological"
    assert new_state["authority_sources"][0]["id"] == ev_art["id"]
    assert new_state["authority_sources"][0]["status"] == "UNVERIFIED"
    assert {q["id"] for q in new_state["contract"]["questions"]} == {q1["id"], q2["id"]}
    assert new_state["release"]["candidate_artifact_ids"] == [ms2_art["id"]]
    assert new_state["paper_authority"]["scope"] == "project"
    assert not any("Manuscript authority needs review:" in w for w in ws.snapshot("p1")["warnings"])

    # Envelope & verify-numbers wrappers via HTTP server & service
    after_file = ws.root / "candidate_after.md"
    after_file.write_text("Value is 42.\n", encoding="utf-8")
    server = WorkspaceServer(ws.root, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        env_req = Request(
            f"{base}/api/v1/projects/p1/envelope",
            data=json.dumps({"target": "Intro", "mode": "revise", "companion": ["evidence.csv"], "max_tokens": 3000}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf},
        )
        env_res = json.load(urlopen(env_req, timeout=5))
        assert env_res["ok"] is True
        assert "--paper-dir" in env_res["report"]["argv"]
        assert "--target" in env_res["report"]["argv"]

        ver_req = Request(
            f"{base}/api/v1/projects/p1/verify-numbers",
            data=json.dumps({"mode": "curated_salience", "after": "candidate_after.md", "source": ["evidence.csv"]}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-CSRF-Token": server.csrf},
        )
        ver_res = json.load(urlopen(ver_req, timeout=5))
        assert ver_res["ok"] is True
        assert "--after" in ver_res["report"]["argv"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_p1_4_freshness_and_candidate_preview_and_docx(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("RESEARCH_HUB_WRITING_ADAPTER", raising=False)
    ws = Workspace(tmp_path)
    ws.create_project(id="study", title="Preview & Freshness")
    base_md = ws.root / "paper.md"
    base_md.write_text("# Introduction\nBaseline line.\n", encoding="utf-8")
    ws.register_artifact("study", path="paper.md", role="main_manuscript")

    paper_dir = ws.project_dir("study") / ".paper"
    paper_dir.mkdir(parents=True)
    (paper_dir / "claims.yml").write_text("claims: []\n", encoding="utf-8")
    brief = ws.project_dir("study") / "design_brief.md"
    brief.write_text("# Design Brief\nRQ: x\n", encoding="utf-8")
    runs_dir = ws.project_dir("study") / "runs"
    runs_dir.mkdir(parents=True)
    (runs_dir / "r1.json").write_text('{"run_id": "r1"}\n', encoding="utf-8")

    tasks = TaskService(ws)
    t_rev = tasks.create("study", operation="review")
    t_revise = tasks.create("study", operation="revise")
    assert tasks.get(t_rev["id"])["freshness"]["status"] == "current"
    assert tasks.get(t_revise["id"])["freshness"]["status"] == "current"

    # Adding a review record leaves operation="review" current, but makes "revise" stale
    ws.add_record("study", kind="review", data={"comment": "Fix figure", "severity": "S2"})
    assert tasks.get(t_rev["id"])["freshness"]["status"] == "current"
    assert tasks.get(t_revise["id"])["freshness"]["status"] == "stale"

    # Mutating .paper/, design_brief.md, or runs/ invalidates writing tasks
    t_draft = tasks.create("study", operation="draft")
    assert tasks.get(t_draft["id"])["freshness"]["status"] == "current"
    (paper_dir / "claims.yml").write_text("claims:\n  - id: C1\n", encoding="utf-8")
    assert tasks.get(t_draft["id"])["freshness"]["status"] == "stale"
    assert any(r["code"] == "writing-state-changed" for r in tasks.get(t_draft["id"])["freshness"]["reasons"])

    # Candidate preview: text diff + DOCX structure + HTTP/CLI
    cand_md = ws.root / "candidates/revised.md"
    cand_md.parent.mkdir(parents=True, exist_ok=True)
    cand_md.write_text("# Introduction\nRevised line.\n", encoding="utf-8")
    cand_docx = ws.root / "candidates/revised.docx"
    _make_minimal_docx(cand_docx, tracked_changes=True, comments=True)

    t_prev = tasks.create("study", operation="revise")
    t_prev = tasks.import_result(
        t_prev["id"],
        prose="Updated text and docx",
        artifacts=[
            {"path": "candidates/revised.md", "sha256": file_hash(cand_md)},
            {"path": "candidates/revised.docx", "sha256": file_hash(cand_docx)},
        ],
        input_hash=digest(t_prev["request"]),
    )

    server = WorkspaceServer(ws.root, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        preview = json.load(urlopen(f"http://127.0.0.1:{server.server_port}/api/v1/tasks/{t_prev['id']}/preview", timeout=5))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert preview["ok"] is True
    assert preview["prose"] == "Updated text and docx"
    md_item = next(c for c in preview["candidates"] if c["path"] == "candidates/revised.md")
    assert md_item["status"] == "verified"
    assert md_item["kind"] == "text"
    assert md_item["baseline_path"] == "paper.md"
    assert "-Baseline line." in md_item["unified_diff"]
    assert "+Revised line." in md_item["unified_diff"]

    docx_item = next(c for c in preview["candidates"] if c["path"] == "candidates/revised.docx")
    assert docx_item["status"] == "verified"
    assert docx_item["kind"] == "docx_structure"
    assert "[H1] Introduction" in docx_item["content"]
    assert "[Table 3x2]" in docx_item["content"]
    assert docx_item["has_tracked_changes"] is True
    assert docx_item["has_comments"] is True
    assert docx_item["coverage_notice"]

    # CLI task preview & missing/mismatched candidate coverage
    assert cli_main(["task", "preview", t_prev["id"], "--root", str(ws.root), "--json"]) == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["task_id"] == t_prev["id"]

    cand_md.write_text("# Introduction\nMutated after import.\n", encoding="utf-8")
    cand_docx.unlink()
    mut_prev = tasks.preview_candidates(t_prev["id"])
    assert next(c for c in mut_prev["candidates"] if c["path"] == "candidates/revised.md")["status"] == "hash_mismatch"
    assert next(c for c in mut_prev["candidates"] if c["path"] == "candidates/revised.docx")["status"] == "missing"

    # Design brief & run receipt changes also mark writing tasks stale
    t_reb = tasks.create("study", operation="rebuttal")
    assert tasks.get(t_reb["id"])["freshness"]["status"] == "current"
    brief.write_text("# Design Brief\nRQ: updated\n", encoding="utf-8")
    assert tasks.get(t_reb["id"])["freshness"]["status"] == "stale"

    t_reb2 = tasks.create("study", operation="rebuttal")
    assert tasks.get(t_reb2["id"])["freshness"]["status"] == "current"
    (runs_dir / "r2.json").write_text('{"run_id": "r2"}\n', encoding="utf-8")
    assert tasks.get(t_reb2["id"])["freshness"]["status"] == "stale"


def test_v160_paper_authority_sqlite_project_json_parity_and_baseline_drift(tmp_path: Path, capsys) -> None:
    from types import SimpleNamespace
    import yaml
    from research_hub.context_cli import context_audit
    from research_hub.workspace.core import Workspace, resolve_project_paper_authority

    ws = Workspace(tmp_path)
    p1 = ws.create_project(id="p1", title="P1", archetype="empirical")
    ws.create_project(id="p2", title="P2", archetype="empirical")
    (ws.root / ".paper").mkdir(parents=True)
    claims_doc = {
        "claims": [
            {
                "id": "C1",
                "text": "Claim one",
                "evidence_artifacts": [],
                "status": "gap",
                "gap_reason": "pending",
            }
        ],
    }
    (ws.root / ".research" / "projects" / "p1" / "project_manifest.yml").write_text(
        yaml.safe_dump(
            {
                "project_name": "p1",
                "research_area": "ML",
                "research_question": "RQ?",
                "current_stage": "exploration",
                "last_updated": "2026-12-01",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (ws.root / ".paper" / "claims.yml").write_text(yaml.safe_dump(claims_doc), encoding="utf-8")
    p1_json = ws.root / ".research" / "projects" / "p1" / "project.json"
    p1_json.write_text(json.dumps({"paper_dir_scope": "root"}), encoding="utf-8")

    # SQLite unset -> falls back to project.json ("root") in both Workspace and context_audit
    assert resolve_project_paper_authority(ws.root, "p1", project_meta=ws.project("p1"), multi_project=True)["scope"] == "root"

    # Explicit SQLite paper_dir_scope takes precedence over conflicting project.json ("none")
    p1_json.write_text(json.dumps({"paper_dir_scope": "none"}), encoding="utf-8")
    ws.configure_project("p1", paper_dir_scope="root")
    # Simulate stale/drifted project.json after configure_project by rewriting project.json
    p1_json.write_text(json.dumps({"paper_dir_scope": "none"}), encoding="utf-8")
    assert resolve_project_paper_authority(ws.root, "p1", project_meta=ws.project("p1"), multi_project=True)["scope"] == "root"
    capsys.readouterr()
    rc = context_audit(SimpleNamespace(vault=str(ws.root), project_id="p1", strict=True), None)
    assert rc == 0
    assert "[INFO] .paper/ authority resolved to workspace root (.paper/)" in capsys.readouterr().out

    # configure_project syncs existing project.json
    ws.configure_project("p1", paper_dir_scope="none")
    assert json.loads(p1_json.read_text(encoding="utf-8"))["paper_dir_scope"] == "none"

    # Preview baseline drift detection
    ms = ws.root / "draft.md"
    ms.write_text("# Draft\nLine A.\n", encoding="utf-8")
    ws.register_artifact("p1", path="draft.md", role="main_manuscript")
    tasks = TaskService(ws)
    t = tasks.create("p1", operation="revise")
    cand = ws.root / "cand.md"
    cand.write_text("# Draft\nLine B.\n", encoding="utf-8")
    t = tasks.import_result(
        t["id"],
        prose="Revised draft",
        artifacts=[{"path": "cand.md", "sha256": file_hash(cand)}],
        input_hash=digest(t["request"]),
    )
    prev_cur = tasks.preview_candidates(t["id"])
    assert prev_cur["baseline_status"] == "current"
    assert prev_cur["candidates"][0]["baseline_status"] == "current"

    ms.write_text("# Draft\nLine A modified independently.\n", encoding="utf-8")
    prev_stale = tasks.preview_candidates(t["id"])
    assert prev_stale["baseline_status"] == "stale"
    assert prev_stale["candidates"][0]["baseline_status"] == "stale"
    assert prev_stale["baseline_expected_sha256"] != prev_stale["baseline_observed_sha256"]


def test_v160_action_service_execute_and_recover_serialized_by_lock(tmp_path: Path, monkeypatch) -> None:
    ws = Workspace(tmp_path)
    ws.create_project(id="p1", title="P1", archetype="empirical")
    src = ws.root / "paper.md"
    src.write_text("# Draft\n", encoding="utf-8")
    tasks = TaskService(ws)
    t = tasks.create("p1", operation="review")
    t = tasks.import_result(
        t["id"],
        prose="Lock test bundle",
        artifacts=[{"path": "paper.md", "sha256": file_hash(src)}],
        input_hash=digest(t["request"]),
    )
    t = tasks.decide(
        t["id"], outcome="accept", actor="lead", rationale="ok", action_hash=t["action_hash"], proof=_LOCAL_HUMAN
    )
    actions = ActionService(ws)
    prep = actions.prepare_delivery("p1", task_ids=[t["id"]])
    actions.decide(
        prep["id"], outcome="accept", actor="user", rationale="ok", action_hash=prep["action_hash"], proof=_LOCAL_HUMAN
    )

    entered_write = threading.Event()
    release_write = threading.Event()
    orig_write = actions._write_delivery_atomically

    def slow_write(action_id: str, target: Path, payload: bytes, expected_sha: str) -> None:
        entered_write.set()
        assert release_write.wait(timeout=5)
        orig_write(action_id, target, payload, expected_sha)

    monkeypatch.setattr(actions, "_write_delivery_atomically", slow_write)

    exec_err: list[Exception] = []
    rec_err: list[Exception] = []

    def run_exec() -> None:
        try:
            actions.execute(prep["id"])
        except Exception as exc:
            exec_err.append(exc)

    def run_recover() -> None:
        assert entered_write.wait(timeout=5)
        # Releasing write shortly after recover starts ensures recover waits on _action_lock
        timer = threading.Timer(0.1, release_write.set)
        timer.start()
        try:
            actions.recover(prep["id"], resolution="inspect")
        except Exception as exc:
            rec_err.append(exc)
        finally:
            timer.join(timeout=2)

    t1 = threading.Thread(target=run_exec)
    t2 = threading.Thread(target=run_recover)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert not exec_err
    assert len(rec_err) == 1
    assert isinstance(rec_err[0], WorkspaceError)
    assert actions.get(prep["id"])["status"] == "completed"
