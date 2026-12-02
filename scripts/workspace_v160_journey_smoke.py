"""v1.6.0 Playwright Chromium E2E journey smoke across Light and Dark themes.

Exercises a live local WorkspaceServer with real HTTP/SQLite/filesystem state
and deterministic fake Zotero/NotebookLM/WritingAdapter boundaries (zero live
network/model calls):
  (a) Figures/Tables (figures: [] + tables: [...]) & Stage 4 truth
  (b) @citekey copy/export stability (homophone _2, CJK keys, narrowest scope)
  (c) Manuscript Rebind + regression check + candidate diff & .docx preview
  (d) Interrupted external sync (partial failure + retry reconciliation) & ZIP delivery recovery
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
import zipfile

from playwright.sync_api import expect, sync_playwright

from research_hub.workspace import sync_hooks as sync_hooks_mod
from research_hub.workspace.actions import ActionService
from research_hub.workspace.core import Workspace, digest, encoded, file_hash
from research_hub.workspace.server import WorkspaceServer
from research_hub.workspace.tasks import TaskService, _LOCAL_HUMAN
from research_hub.workspace.writing import PREFIX, SCRIPTS


def _make_writing_bundle(bundle_dir: Path) -> None:
    files_content: dict[str, str] = {}
    template = {
        "schema_version": "1.1",
        "project": {"id": "", "title": "", "archetype": "empirical"},
        "artifacts": [],
        "authority_sources": [],
        "contract": {
            "gap": "",
            "task": "",
            "outcomes": [],
            "questions": [],
            "contribution": "",
            "nonclaims": [],
        },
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
    files_hashes: dict[str, str] = {}
    for rel, text in files_content.items():
        target = bundle_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
        files_hashes[rel] = file_hash(target)
    manifest = {
        "schema_version": 1,
        "id": "academic-writing-skills",
        "adapter_version": "1.7.1-smoke",
        "entrypoints": {"state_template": PREFIX + "assets/manuscript_state_template.json"},
        "operations": operations,
        "files": files_hashes,
    }
    (bundle_dir / "adapter.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def _make_docx(path: Path) -> None:
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>"
        '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Introduction</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>Revised manuscript paragraph.</w:t></w:r>'
        '<w:ins w:id="1" w:author="Editor"><w:r><w:t> Tracked addition.</w:t></w:r></w:ins></w:p>'
        "<w:tbl>"
        "<w:tr><w:tc><w:p><w:r><w:t>H1</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>H2</w:t></w:r></w:p></w:tc></w:tr>"
        "<w:tr><w:tc><w:p><w:r><w:t>A</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>B</w:t></w:r></w:p></w:tc></w:tr>"
        "<w:tr><w:tc><w:p><w:r><w:t>C</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>D</w:t></w:r></w:p></w:tc></w:tr>"
        "</w:tbl>"
        "</w:body></w:document>"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", doc_xml)
        zf.writestr(
            "word/comments.xml",
            '<?xml version="1.0" encoding="UTF-8"?><w:comments xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>',
        )


def _nav(page, label: str) -> None:
    nav = page.get_by_role("navigation")
    link = nav.get_by_role("link", name=label, exact=True)
    if not link.is_visible():
        nav.locator("details.secondary-navigation > summary").click()
    link.click()
    expect(page.get_by_role("heading", name=label, level=1, exact=True)).to_be_visible()


def _select_project(page, project_id: str) -> None:
    page.get_by_role("combobox", name="Choose a project").select_option(project_id)
    expect(page.get_by_role("main")).to_contain_text(project_id)


class _FakeZoteroClient:
    def __init__(self):
        self.created_titles: list[str] = []
        self.call_count = 0
        self.collection_key = "COLV160"

    def collections(self):
        return [{"key": self.collection_key, "data": {"key": self.collection_key, "name": "[Research Hub] Sync & Recovery Study"}}]

    def create_collections(self, payload):
        return {"successful": {"0": {"key": self.collection_key}}}

    def items(self, q="", limit=5):
        return []

    def item_template(self, kind):
        return {"itemType": kind}

    def create_items(self, batch):
        self.call_count += 1
        successful = {}
        failed = {}
        for idx, entry in enumerate(batch):
            title = entry.get("title", "")
            if title == "Sync Beta" and self.call_count == 1:
                failed[str(idx)] = {"code": 400, "message": "Rejected transient metadata"}
            else:
                key = f"ZK_{len(self.created_titles) + 1}"
                self.created_titles.append(title)
                successful[str(idx)] = {"key": key}
        return {"successful": successful, "failed": failed}


class _FakeNlmHandle:
    def __init__(self, notebook_id="nb-v160", name="[Research Hub] Sync & Recovery Study"):
        self.notebook_id = notebook_id
        self.name = name
        self.url = f"https://notebooklm.google.com/notebook/{notebook_id}"


class _FakeNlmResult:
    def __init__(self, ok: bool, source_id: str = "", error: str = ""):
        self.ok = ok
        self.source_id = source_id
        self.error = error


class _FakeNlmClient:
    def __init__(self, *args, **kwargs):
        pass

    def resolve_project_notebook(self, title, locked_notebook_id=""):
        return _FakeNlmHandle(notebook_id=locked_notebook_id or "nb-v160", name=title)

    def list_sources(self, notebook_id):
        return []

    def upload_source(self, notebook_id, *, text, title):
        if "Beta" in title:
            return _FakeNlmResult(ok=False, error="Source timeout in NotebookLM")
        return _FakeNlmResult(ok=True, source_id=f"nlm-{len(title)}")

    def close(self):
        pass


def run(output_dir: Path) -> dict:
    output_dir.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    console_errors: list[str] = []
    page_errors: list[str] = []
    checks: list[dict] = []

    with tempfile.TemporaryDirectory(prefix="rh-v160-e2e-") as tmp:
        tmp_path = Path(tmp).resolve()
        ws_root = tmp_path / "workspace"
        bundle_dir = tmp_path / "writing-adapter"
        _make_writing_bundle(bundle_dir)

        cfg_path = tmp_path / "rh-config.json"
        nlm_state = tmp_path / "nlm-state.json"
        nlm_state.write_text(json.dumps({"cookies": [{"name": "SID", "value": "dummy"}]}), encoding="utf-8")
        cfg_path.write_text(
            json.dumps({
                "zotero_library_id": "999999",
                "zotero_library_type": "user",
                "zotero_api_key": "fake-secret-key-v160",
                "nlm_state_file": str(nlm_state),
            }),
            encoding="utf-8",
        )

        old_adapter = os.environ.get("RESEARCH_HUB_WRITING_ADAPTER")
        os.environ["RESEARCH_HUB_WRITING_ADAPTER"] = str(bundle_dir)

        # Monkeypatch Zotero & NotebookLM clients in-process
        import research_hub.notebooklm.auth as nlm_auth
        import research_hub.notebooklm.client as nlm_client

        fake_zot = _FakeZoteroClient()
        old_get_zot = sync_hooks_mod._get_zotero_client
        old_nlm_health = nlm_auth.ensure_session_health
        old_nlm_cls = nlm_client.NotebookLMClient
        sync_hooks_mod._get_zotero_client = lambda lib_id, lib_type, key: fake_zot
        nlm_auth.ensure_session_health = lambda state_file: {"ok": True}
        nlm_client.NotebookLMClient = _FakeNlmClient

        try:
            ws = Workspace(ws_root)
            tasks = TaskService(ws)
            actions = ActionService(ws)

            # (a) Stage 4 Figures/Tables + authorityStale seed
            ws.create_project(id="p1-stage4", title="Stage 4 Tables Study", archetype="empirical")
            s_a = ws.add_record("p1-stage4", kind="source", data={"title": "Anchor Paper", "authors": ["Lin, A."], "year": "2024", "reading_scope": "full-text", "locator": "https://example.org/a"})
            ws.add_record("p1-stage4", kind="screening", data={"source_id": s_a["id"], "decision": "include", "rationale": "Included baseline"})
            ws.add_record("p1-stage4", kind="claim", data={"text": "Table 1 validates metric.", "source_ids": [s_a["id"]]})
            ms_a = ws_root / "ms_stage4.md"
            ms_a.write_text("# Results\nTable 1 shows 0.94.\n", encoding="utf-8")
            ws.register_artifact("p1-stage4", path="ms_stage4.md", role="main_manuscript")
            tbl_a = ws_root / "table1.csv"
            tbl_a.write_text("metric,val\nauc,0.94\n", encoding="utf-8")
            ws.register_artifact("p1-stage4", path="table1.csv", role="table")
            p1_paper = ws.project_dir("p1-stage4") / ".paper"
            p1_paper.mkdir(parents=True, exist_ok=True)
            (p1_paper / "claims.yml").write_text("claims:\n  - id: C1\n    text: 'AUC 0.94'\n    status: supported\n    figure_or_table: [Tab1]\n", encoding="utf-8")
            figures_yml = p1_paper / "figures.yml"
            figures_yml.write_text("figures: []\ntables:\n  - id: Tab1\n    caption: 'Initial table caption'\n    supports_claims: [C1]\n", encoding="utf-8")
            from research_hub.workspace.writing import WritingAdapter
            WritingAdapter().bind(ws, "p1-stage4")
            cand_a = ws_root / "proposals/p1_cand.md"
            cand_a.parent.mkdir(parents=True, exist_ok=True)
            cand_a.write_text("# Results\nDelivered candidate.\n", encoding="utf-8")
            t_a = tasks.create("p1-stage4", operation="draft")
            t_a = tasks.import_result(t_a["id"], prose="Draft candidate", artifacts=[{"path": "proposals/p1_cand.md", "sha256": file_hash(cand_a)}], input_hash=digest(t_a["request"]))
            t_a = tasks.decide(t_a["id"], outcome="accept", actor="lead", rationale="Accept", action_hash=t_a["action_hash"], proof=_LOCAL_HUMAN)
            act_a = actions.prepare_delivery("p1-stage4", task_ids=[t_a["id"]])
            act_a = actions.decide(act_a["id"], outcome="accept", actor="lead", rationale="Ship", action_hash=act_a["action_hash"], proof=_LOCAL_HUMAN)
            actions.execute(act_a["id"])

            # (b) @citekey stability + disagreed scope seed
            ws.create_project(id="p2-citekeys", title="Citation & Scope Study", archetype="review")
            ws.add_record("p2-citekeys", kind="source", data={
                "title": "Hydrology Model A",
                "authors": ["Park, Alice"],
                "year": "2023",
                "reading_scope": "full-text",
                "reading_level": "abstract-only",
                "locator": "https://example.org/p1",
            })
            ws.add_record("p2-citekeys", kind="source", data={
                "title": "Hydrology Model B",
                "authors": ["Park, Bob"],
                "year": "2023",
                "reading_scope": "full-text",
                "reading_level": "fulltext",
                "locator": "https://example.org/p2",
            })
            ws.add_record("p2-citekeys", kind="source", data={
                "title": "水資源 耦合系統分析",
                "authors": ["王小明"],
                "year": "2024",
                "reading_scope": "abstract-snippet",
                "reading_level": "full-text",
                "locator": "https://example.org/wang",
            })

            # (c) Rebind + candidate diff + .docx preview seed
            ws.create_project(id="p3-rebind", title="Rebind & Preview Study", archetype="empirical")
            ms3_v1 = ws_root / "paper_v1.md"
            ms3_v1.write_text("# Introduction\nBaseline v1 line.\n", encoding="utf-8")
            ws.register_artifact("p3-rebind", path="paper_v1.md", role="main_manuscript")
            WritingAdapter().bind(ws, "p3-rebind")
            ms3_v2 = ws_root / "paper_v2.md"
            ms3_v2.write_text("# Introduction\nBaseline v2 line.\n", encoding="utf-8")
            ws.register_artifact("p3-rebind", path="paper_v2.md", role="main_manuscript")
            cand3_md = ws_root / "candidates/revised_p3.md"
            cand3_md.parent.mkdir(parents=True, exist_ok=True)
            cand3_md.write_text("# Introduction\nRevised v3 line.\n", encoding="utf-8")
            cand3_docx = ws_root / "candidates/revised_p3.docx"
            _make_docx(cand3_docx)

            # (d) Sync & delivery recovery seed
            ws.create_project(id="p4-sync-recovery", title="Sync & Recovery Study", archetype="empirical")
            ws.add_record("p4-sync-recovery", kind="source", data={"title": "Sync Alpha", "authors": ["Alpha, A."], "year": "2024", "doi": "10.1000/alpha", "reading_scope": "full-text", "locator": "https://example.org/alpha"})
            ws.add_record("p4-sync-recovery", kind="source", data={"title": "Sync Beta", "authors": ["Beta, B."], "year": "2024", "doi": "10.1000/beta", "reading_scope": "abstract-only", "locator": "https://example.org/beta"})
            cand4 = ws_root / "proposals/p4_cand.md"
            cand4.write_text("# Delivery Candidate\nClean bytes.\n", encoding="utf-8")
            t4 = tasks.create("p4-sync-recovery", operation="review")
            t4 = tasks.import_result(t4["id"], prose="Review complete.", artifacts=[{"path": "proposals/p4_cand.md", "sha256": file_hash(cand4)}], input_hash=digest(t4["request"]))
            t4 = tasks.decide(t4["id"], outcome="accept", actor="lead", rationale="Ok", action_hash=t4["action_hash"], proof=_LOCAL_HUMAN)
            act4 = actions.prepare_delivery("p4-sync-recovery", task_ids=[t4["id"]])
            act4 = actions.decide(act4["id"], outcome="accept", actor="lead", rationale="Approve", action_hash=act4["action_hash"], proof=_LOCAL_HUMAN)
            expected_zip_sha = hashlib.sha256(actions._payload(act4)).hexdigest()
            with ws.db(write=True) as db:
                cur = actions.get(act4["id"], db)
                cur.update(status="pending_external_action", expected_sha256=expected_zip_sha, output_path=f".research/deliveries/{act4['id']}.zip")
                actions._save(db, cur)
            leftover = ws_root / f".research/deliveries/.{act4['id']}.interrupted.part"
            leftover.parent.mkdir(parents=True, exist_ok=True)
            leftover.write_bytes(b"partial-zip")

            server = WorkspaceServer(ws_root, port=0, human=True, integrations_config=cfg_path)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_port}"

            try:
                with sync_playwright() as p:
                    browser = p.chromium.launch(headless=True)
                    context = browser.new_context(
                        viewport={"width": 1440, "height": 960},
                        accept_downloads=True,
                        permissions=["clipboard-read", "clipboard-write"],
                    )
                    page = context.new_page()
                    page.on("pageerror", lambda err: page_errors.append(str(err)))
                    page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)

                    page.goto(f"{base_url}/app/")
                    expect(page.get_by_role("combobox", name="Choose a project")).to_be_visible()

                    # --- Journey (a): Stage 4 Ready -> edit .paper/figures.yml -> Refresh -> drops Ready ---
                    _select_project(page, "p1-stage4")
                    _nav(page, "Overview")
                    stage4 = page.get_by_role("button", name="4. Manuscript", exact=False)
                    expect(stage4).to_be_visible()
                    expect(stage4).to_have_class(re.compile(r"\bis-ok\b"))
                    expect(stage4).to_contain_text("Ready")
                    expect(stage4).to_contain_text("100%")
                    # Full-window Light theme screenshot of Overview
                    light_shot = output_dir / "v160-overview-light.png"
                    page.screenshot(path=str(light_shot), full_page=False)
                    checks.append({"journey": "a-light-ready", "status": "PASS", "screenshot": str(light_shot)})

                    # Toggle to Dark theme on same screen and take matching full-window screenshot
                    page.get_by_role("button", name="Switch to dark theme", exact=True).click()
                    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
                    dark_shot = output_dir / "v160-overview-dark.png"
                    page.screenshot(path=str(dark_shot), full_page=False)
                    checks.append({"journey": "a-dark-ready", "status": "PASS", "screenshot": str(dark_shot)})

                    # Edit .paper/figures.yml (tables) and manuscript -> Refresh -> Stage 4 drops green Ready
                    figures_yml.write_text("figures: []\ntables:\n  - id: Tab1\n    caption: 'Edited table caption after delivery'\n    supports_claims: [C1]\n", encoding="utf-8")
                    ms_a.write_text("# Results\nTable 1 edited after delivery.\n", encoding="utf-8")
                    page.get_by_role("button", name="Refresh", exact=True).click()
                    expect(stage4).not_to_have_class(re.compile(r"\bis-ok\b"))
                    expect(stage4).to_have_class(re.compile(r"\bis-active\b"))
                    expect(stage4).not_to_contain_text("Ready")
                    expect(stage4).to_contain_text("Stale after delivery")
                    checks.append({"journey": "a-stage4-stale-after-edit", "status": "PASS"})

                    # --- Journey (b): @citekey copy & export stability (Dark theme) ---
                    _select_project(page, "p2-citekeys")
                    _nav(page, "Literature")
                    rows = page.locator(".literature-library tbody tr")
                    rows.get_by_role("button", name="Hydrology Model B", exact=True).click()
                    page.get_by_role("button", name="Copy [@key]", exact=True).click()
                    copied_park2 = page.evaluate("() => navigator.clipboard.readText()")
                    assert copied_park2 == "[@park2023hydrology_2]", f"Expected [@park2023hydrology_2], got {copied_park2!r}"

                    rows.get_by_role("button", name="水資源 耦合系統分析", exact=True).click()
                    page.get_by_role("button", name="Copy [@key]", exact=True).click()
                    copied_cjk = page.evaluate("() => navigator.clipboard.readText()")
                    assert copied_cjk == "[@王小明2024水資源]", f"Expected [@王小明2024水資源], got {copied_cjk!r}"

                    # Filter to single item ("Model B") and verify .bib/.csl.json keep _2
                    search_box = page.locator(".literature-library").get_by_role("searchbox", name="Search", exact=True)
                    search_box.fill("Model B")
                    expect(rows).to_have_count(1)
                    page.get_by_role("button", name="AI Agent & Export", exact=True).click()
                    dialog = page.get_by_role("dialog")
                    expect(dialog).to_be_visible()
                    dialog.get_by_role("tab", name="Connected Sync", exact=True).click()
                    with page.expect_download() as bib_dl:
                        dialog.get_by_role("button", name="Overleaf .bib", exact=True).click()
                    bib_text = Path(bib_dl.value.path()).read_text(encoding="utf-8")
                    assert "@article{park2023hydrology_2," in bib_text, bib_text
                    with page.expect_download() as csl_dl:
                        dialog.get_by_role("button", name="Quarto CSL-JSON", exact=True).click()
                    csl_data = json.loads(Path(csl_dl.value.path()).read_text(encoding="utf-8"))
                    assert csl_data[0]["id"] == "park2023hydrology_2", csl_data
                    dialog.get_by_role("button", name="Close", exact=True).click()

                    # Filter to CJK source (disagreed scope: abstract-snippet vs full-text -> narrowest abstract-snippet)
                    search_box.fill("水資源")
                    expect(rows).to_have_count(1)
                    page.get_by_role("button", name="AI Agent & Export", exact=True).click()
                    dialog = page.get_by_role("dialog")
                    expect(dialog).to_contain_text("Full text: 0")
                    expect(dialog).to_contain_text("Abstract / Metadata: 1")
                    expect(dialog).to_contain_text("reading_scope=abstract-snippet")
                    dialog.get_by_role("tab", name="Connected Sync", exact=True).click()
                    expect(dialog).to_contain_text("Full-text 0 · Abstract/Meta 1")
                    with page.expect_download() as cjk_bib_dl:
                        dialog.get_by_role("button", name="Overleaf .bib", exact=True).click()
                    assert "@article{王小明2024水資源," in Path(cjk_bib_dl.value.path()).read_text(encoding="utf-8")
                    dialog.get_by_role("button", name="Close", exact=True).click()
                    search_box.fill("")
                    checks.append({"journey": "b-citekey-and-scope-stability", "status": "PASS"})

                    # --- Journey (c): Manuscript Rebind + regression + Candidate Diff & .docx Preview ---
                    _select_project(page, "p3-rebind")
                    _nav(page, "Manuscript")
                    rebind_btn = page.get_by_role("button", name="Rebind manuscript state", exact=True)
                    expect(rebind_btn).to_have_class("button primary")
                    rebind_btn.click()
                    expect(page.get_by_role("region", name="Rebind summary")).to_be_visible()
                    expect(page.get_by_role("region", name="Rebind summary")).to_contain_text("added_artifacts")

                    page.locator('.writing-tools select[name="operation"]').select_option("regression")
                    page.get_by_role("button", name="Run manuscript check", exact=True).click()
                    expect(page.get_by_role("region", name="Manuscript check report")).to_contain_text("Adapter checks passed")

                    # Create and import the revise task after rebind so its baseline is paper_v2.md
                    t3 = tasks.create("p3-rebind", operation="revise")
                    t3 = tasks.import_result(
                        t3["id"],
                        prose="Candidate prose for section 1.",
                        artifacts=[
                            {"path": "candidates/revised_p3.md", "sha256": file_hash(cand3_md)},
                            {"path": "candidates/revised_p3.docx", "sha256": file_hash(cand3_docx)},
                        ],
                        input_hash=digest(t3["request"]),
                    )
                    page.get_by_role("button", name="Refresh", exact=True).click()

                    _nav(page, "Review & delivery")
                    task_card = page.locator("#review-task-" + t3["id"])
                    expect(task_card).to_contain_text("Candidate prose for section 1.")
                    task_card.get_by_role("button", name="Preview candidates & diff", exact=True).click()
                    expect(task_card).to_contain_text("candidates/revised_p3.md")
                    expect(task_card).to_contain_text("-Baseline v2 line.")
                    expect(task_card).to_contain_text("+Revised v3 line.")
                    expect(task_card).to_contain_text("candidates/revised_p3.docx")
                    expect(task_card).to_contain_text("[H1] Introduction")
                    expect(task_card).to_contain_text("[Table 3x2]")
                    expect(task_card).to_contain_text("Plain-text structure preview only")
                    expect(task_card).to_contain_text("Contains tracked changes")
                    expect(task_card).to_contain_text("Contains comments")
                    checks.append({"journey": "c-rebind-regression-and-preview", "status": "PASS"})

                    # --- Journey (d): Sync partial failure + selection change tag + retry + ZIP recovery ---
                    # Toggle back to Light theme for variety during (d) and check both themes cleanly
                    page.get_by_role("button", name="Switch to light theme", exact=True).click()
                    expect(page.locator("html")).to_have_attribute("data-theme", "light")

                    _select_project(page, "p4-sync-recovery")
                    _nav(page, "Literature")
                    page.locator(".literature-library tbody tr").get_by_role("button", name="Sync Alpha", exact=True).click()
                    page.get_by_role("button", name="AI Agent & Export", exact=True).click()
                    dialog = page.get_by_role("dialog")
                    dialog.get_by_role("tab", name="Connected Sync", exact=True).click()

                    # Zotero dry-run -> confirm -> partial failure -> failed_items visible
                    dialog.get_by_role("button", name="Preview Sync (Dry-run)", exact=True).click()
                    expect(dialog.get_by_role("button", name="Confirm Write to Zotero", exact=True)).to_be_visible()
                    dialog.get_by_role("button", name="Confirm Write to Zotero", exact=True).click()
                    expect(dialog).to_contain_text("Synced 1 to Zotero · 1 rejected")
                    expect(dialog.locator(".sync-failed-list")).to_contain_text("Sync Beta")

                    # NotebookLM upload -> partial failure -> failed_sources visible
                    dialog.get_by_role("button", name="☁ Upload to NotebookLM", exact=True).click()
                    expect(dialog).to_contain_text("Uploaded 1 to NotebookLM (1 failed)")
                    expect(dialog).to_contain_text("Sync Beta")

                    # Switch selection scope -> prior receipts survive with selection-changed badge
                    dialog.get_by_role("button", name="Selected paper (1)", exact=True).click()
                    expect(dialog).to_contain_text("Prior receipt (selection changed)")
                    expect(dialog).to_contain_text("Sync Beta")

                    # Switch back to Filtered set and retry Zotero -> reconciles without duplicating Sync Alpha
                    dialog.get_by_role("button", name="Filtered set (2)", exact=True).click()
                    dialog.get_by_role("button", name="Preview Sync (Dry-run)", exact=True).click()
                    expect(dialog.get_by_role("button", name="Confirm Write to Zotero", exact=True)).to_be_visible()
                    dialog.get_by_role("button", name="Confirm Write to Zotero", exact=True).click()
                    expect(dialog).to_contain_text("Synced 1 to Zotero · 1 skipped")
                    assert fake_zot.created_titles == ["Sync Alpha", "Sync Beta"], fake_zot.created_titles
                    dialog.get_by_role("button", name="Close", exact=True).click()

                    # Interrupted ZIP delivery recovery
                    _nav(page, "Review & delivery")
                    deliv_card = page.locator(".delivery-card").filter(has_text=act4["id"])
                    expect(deliv_card).to_contain_text("Interrupted bundle recovery")
                    deliv_card.get_by_role("button", name="Inspect ZIP state", exact=True).click()
                    expect(page.get_by_text("Interrupted delivery state inspected.", exact=True)).to_be_visible()
                    deliv_card.get_by_role("button", name="Retry ZIP write", exact=True).click()
                    expect(deliv_card).to_contain_text("Local bundle created")
                    final_zip = ws_root / f".research/deliveries/{act4['id']}.zip"
                    assert final_zip.is_file() and file_hash(final_zip) == expected_zip_sha
                    checks.append({"journey": "d-sync-reconcile-and-zip-recovery", "status": "PASS"})

                    assert not console_errors, f"Console errors: {console_errors}"
                    assert not page_errors, f"Page errors: {page_errors}"
                    browser.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
        finally:
            sync_hooks_mod._get_zotero_client = old_get_zot
            nlm_auth.ensure_session_health = old_nlm_health
            nlm_client.NotebookLMClient = old_nlm_cls
            if old_adapter is None:
                os.environ.pop("RESEARCH_HUB_WRITING_ADAPTER", None)
            else:
                os.environ["RESEARCH_HUB_WRITING_ADAPTER"] = old_adapter

    report = {
        "status": "PASS",
        "duration_seconds": round(time.monotonic() - started, 3),
        "console_errors": console_errors,
        "page_errors": page_errors,
        "checks": checks,
    }
    (output_dir / "v160-journey-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="Output directory for screenshots and JSON report")
    args = parser.parse_args()
    print(json.dumps(run(args.output.resolve()), indent=2))
