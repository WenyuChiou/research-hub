"""Full v1.8.0 cold-start -> workstation UI -> WebMCP -> same-port restart-resume browser smoke."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import threading
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from research_hub.workspace.core import Workspace
from research_hub.workspace.server import WorkspaceServer

WEBMCP_INIT_SCRIPT = """
window.__webMcpTools = new Map();
Object.defineProperty(document, 'modelContext', {
  configurable: true,
  value: {
    registerTool(tool, opts) {
      window.__webMcpTools.set(tool.name, tool);
      if (opts && opts.signal) {
        opts.signal.addEventListener('abort', () => window.__webMcpTools.delete(tool.name));
      }
    },
    unregisterTool(name) {
      window.__webMcpTools.delete(name);
    }
  }
});
"""


def _check_no_overflow(page, label: str, overflow_failures: list[str]) -> None:
    if page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth + 1"):
        overflow_failures.append(label)


def _start_server(ws_root: Path, *, port: int = 0) -> tuple[WorkspaceServer, threading.Thread, str]:
    srv = WorkspaceServer(ws_root, port=port)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th, f"http://127.0.0.1:{srv.server_port}/app/"


def _stop_server(srv: WorkspaceServer | None, th: threading.Thread | None) -> None:
    if srv is None:
        return
    try:
        srv.shutdown()
        srv.server_close()
    finally:
        if th is not None:
            th.join(timeout=5)


def _exec_webmcp(page, tool_name: str, args: dict | None = None) -> dict:
    res = page.evaluate(
        "async ([name, a]) => await window.__webMcpTools.get(name).execute(a)",
        [tool_name, args or {}],
    )
    assert res["content"][0]["type"] == "text", f"Invalid WebMCP content for {tool_name}"
    return res["structuredContent"]


def run_journey(output_dir: Path | None = None) -> dict[str, object]:
    with tempfile.TemporaryDirectory() as tmp:
        ws_root = Path(tmp) / "workstation-e2e"
        ws_root.mkdir(parents=True, exist_ok=True)
        if output_dir is not None:
            output_dir.mkdir(parents=True, exist_ok=True)

        console_errors: list[str] = []
        page_errors: list[str] = []
        http_failures: list[str] = []
        overflow_failures: list[str] = []
        allow_409_window = {"active": False}
        summary: dict[str, object] = {}

        server1, thread1, url1 = _start_server(ws_root)
        server2: WorkspaceServer | None = None
        thread2: threading.Thread | None = None

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch()
                context = browser.new_context(viewport={"width": 1440, "height": 900})
                context.add_init_script(WEBMCP_INIT_SCRIPT)
                page = context.new_page()

                def on_console(msg):
                    if msg.type == "error":
                        if allow_409_window["active"] and "409" in msg.text:
                            return
                        console_errors.append(msg.text)

                def on_response(resp):
                    status = resp.status
                    if status >= 500 or (
                        status >= 400 and not (allow_409_window["active"] and status == 409)
                    ):
                        http_failures.append(f"{status} {resp.url}")

                page.on("console", on_console)
                page.on("pageerror", lambda exc: page_errors.append(str(exc)))
                page.on("response", on_response)

                # Phase 1: Cold Start -> Settings -> Theme -> zh-TW -> Create Project
                page.goto(url1, wait_until="networkidle")
                page.wait_for_selector("h1, h2", timeout=15000)
                assert page.evaluate("() => window.localStorage.length") == 0
                assert len(page.evaluate("() => [...window.__webMcpTools.keys()]")) == 8

                page.get_by_role("button", name="Setup").first.click()
                page.wait_for_selector('[role="dialog"]', timeout=10000)
                page.get_by_role("tab", name="Appearance & Language").first.click()
                page.locator("button, label").filter(has_text="Dark").first.click()
                assert page.evaluate("() => document.documentElement.getAttribute('data-theme')") == "dark"
                page.locator("button, label").filter(has_text="Light").first.click()
                assert page.evaluate("() => document.documentElement.getAttribute('data-theme')") == "light"
                page.locator("button, label").filter(has_text="繁體中文").first.click()
                page.wait_for_timeout(120)
                page.keyboard.press("Escape")

                form = page.locator(".onboarding-form form")
                form.wait_for(state="visible", timeout=10000)
                _check_no_overflow(page, "phase1_cold_start", overflow_failures)
                if output_dir is not None:
                    page.screenshot(path=str(output_dir / "v180_e2e_cold_start.png"))

                form.get_by_label("標題").fill("流域乾旱韌性整合研究")
                form.get_by_label("專案識別碼（選填）").fill("hydro-e2e")
                form.get_by_label("研究目標").fill("驗證從冷啟動、文獻策展、圖表聯動、WebMCP 到重開續用的完整流程。")
                form.get_by_role("button", name="建立專案").click()
                page.wait_for_function(
                    "() => document.body.innerText.includes('流域乾旱韌性整合研究')",
                    timeout=15000,
                )
                summary["phase1_project_created"] = "hydro-e2e"

                # Phase 2: Quick Add x3, 4 Views, Inspector Rail & Keyboard Triage
                page.get_by_role("link", name="文獻").first.click()
                page.wait_for_selector("button:has-text('新增文獻')", timeout=10000)

                papers = [
                    {
                        "title": "Watershed Baseflow Memory Across Multi-Year Droughts",
                        "locator": "https://example.org/watershed-2024",
                        "doi": "10.1016/j.jhydrol.2024.1001",
                        "scope": "full-text",
                        "cat": "水文韌性",
                        "year": "2024",
                        "venue": "Journal of Hydrology",
                        "authors": "Chen, Alice; Wang, Bo",
                        "tags": "baseflow, drought",
                        "summary": "Catchment storage controls multi-year drought recovery trajectories.",
                    },
                    {
                        "title": "Remote Sensing Soil Moisture Assimilation Benchmark",
                        "locator": "https://example.org/soil-2023",
                        "doi": "10.1016/j.rse.2023.2002",
                        "scope": "abstract",
                        "cat": "遙測資料同化",
                        "year": "2023",
                        "venue": "Remote Sensing of Environment",
                        "authors": "Lin, Kai",
                        "tags": "soil-moisture",
                        "summary": "Satellite L-band brightness improves root-zone drought skill.",
                    },
                    {
                        "title": "Municipal Water Allocation Under Compound Heatwaves",
                        "locator": "https://example.org/allocation-2024",
                        "doi": "",
                        "scope": "metadata",
                        "cat": "",
                        "year": "2024",
                        "venue": "Water Resources Research",
                        "authors": "Huang, Mei",
                        "tags": "allocation",
                        "summary": "",
                    },
                ]
                for paper in papers:
                    page.get_by_role("button", name="新增文獻").first.click()
                    region = page.locator("div.catalog-quick-add-card")
                    region.wait_for(state="visible", timeout=10000)
                    region.get_by_label("標題").fill(paper["title"])
                    region.get_by_label("網址或來源位置").fill(paper["locator"])
                    if paper["doi"]:
                        region.get_by_label("DOI（選填）").fill(paper["doi"])
                    region.get_by_label("宣告閱讀範圍").select_option(paper["scope"])
                    if paper["cat"]:
                        region.get_by_label("分類").fill(paper["cat"])
                    region.get_by_label("年份").fill(paper["year"])
                    region.get_by_label("期刊／會議（選填）").fill(paper["venue"])
                    region.get_by_label("作者（選填）").fill(paper["authors"])
                    region.get_by_label("標籤與關鍵字").fill(paper["tags"])
                    if paper["summary"]:
                        region.get_by_label("摘要筆記（選填）").fill(paper["summary"])
                    region.get_by_role("button", name="記錄來源").click()
                    region.wait_for(state="hidden", timeout=10000)

                for view_name in ("總表", "矩陣", "時間軸", "閱讀"):
                    page.locator(".catalog-view-switch button").filter(has_text=view_name).first.click()
                    page.wait_for_timeout(120)
                    _check_no_overflow(page, f"phase2_view_{view_name}", overflow_failures)

                rail = page.locator(".inspector-rail, [aria-label='工作站上下文檢視欄']").first
                if not rail.is_visible():
                    page.get_by_role("button", name="檢視欄").first.click()
                rail.wait_for(state="visible", timeout=10000)

                page.locator("h1").first.click()
                page.keyboard.press("j")
                page.keyboard.press("p")
                page.keyboard.press("x")
                undo_btn = page.get_by_role("button", name="復原")
                undo_btn.wait_for(state="visible", timeout=8000)
                undo_btn.click()
                page.wait_for_timeout(250)
                page.keyboard.press("i")
                page.wait_for_timeout(250)
                rail.get_by_role("tab", name="引用釘選籃").click()
                rail.get_by_role("tab", name="盲點與脈動").click()
                rail.get_by_role("tab", name="焦點文獻").click()
                page.keyboard.press("?")
                page.locator('[role="dialog"]').filter(has_text="鍵盤策展與快速導覽").wait_for(state="visible", timeout=8000)
                page.keyboard.press("Escape")
                summary["phase2_sources_added"] = 3

                # Phase 3: Smart Visual Studio Charts & Drill-Down
                page.get_by_role("link", name="研究總覽").first.click()
                studio = page.locator(".vr-studio-shell")
                studio.wait_for(state="visible", timeout=10000)
                for tab_label in ("年份主題積木牆", "證據流向圖 (Sankey)", "PRISMA 與空白矩陣", "年份與篩選總覽"):
                    studio.get_by_role("tab", name=tab_label).click()
                    page.wait_for_timeout(120)
                    assert studio.locator("svg").count() >= 1
                    _check_no_overflow(page, f"phase3_chart_{tab_label}", overflow_failures)

                studio.get_by_role("tab", name="年份主題積木牆").click()
                bricks = studio.locator("button.brick-cell[data-source-id]")
                bricks.first.wait_for(state="visible", timeout=8000)
                assert bricks.count() >= 1, "Expected clickable year brick cell"
                brick_title = (bricks.first.get_attribute("title") or "").split("·", 1)[-1].strip()
                bricks.first.click()
                page.wait_for_selector(".catalog-view-switch", timeout=8000)
                if brick_title:
                    assert brick_title in page.locator("main").inner_text()
                summary["phase3_charts_verified"] = 4

                # Phase 4: WebMCP Live Mutations & 409 Conflict Guard
                ov = _exec_webmcp(page, "research_hub_get_overview")
                rev0 = ov["revision"]
                listed = _exec_webmcp(page, "research_hub_list_literature", {"organization": "all"})
                assert listed["ok"] is True and listed["untrusted_content_hint"] is True
                assert len(listed["items"]) == 3
                source_ids = [item["id"] for item in listed["items"]]
                third_id = next(i["id"] for i in listed["items"] if "Compound Heatwaves" in i["title"])
                assert _exec_webmcp(page, "research_hub_get_evidence_flow")["funnel"]["total"] == 3

                curated = _exec_webmcp(
                    page,
                    "research_hub_curate_papers",
                    {"expected_revision": rev0, "items": [{"source_id": third_id, "category": "氣候調適治理"}]},
                )
                rev1 = curated["revision"]
                assert rev1 != rev0

                allow_409_window["active"] = True
                try:
                    conflict = _exec_webmcp(
                        page,
                        "research_hub_screen_papers",
                        {"expected_revision": rev0, "items": [{"source_id": third_id, "decision": "include", "rationale": "Stale"}]},
                    )
                finally:
                    allow_409_window["active"] = False
                assert conflict["ok"] is False and conflict["code"] == "revision_conflict" and conflict["status"] == 409

                screened = _exec_webmcp(
                    page,
                    "research_hub_screen_papers",
                    {
                        "expected_revision": rev1,
                        "items": [
                            {
                                "source_id": sid,
                                "decision": "include" if sid != third_id else "exclude",
                                "rationale": "Empirical core" if sid != third_id else "Municipal scope excluded",
                            }
                            for sid in source_ids
                        ],
                    },
                )
                assert screened["ok"] is True
                assert _exec_webmcp(page, "research_hub_filter_literature_ui", {"mode": "table", "organization": "included"})["ok"]
                assert _exec_webmcp(page, "research_hub_select_paper", {"source_id": source_ids[0]})["ok"]
                bib = _exec_webmcp(page, "research_hub_export_bibliography", {"format": "bibtex", "scope": "included"})
                assert bib["ok"] and bib["count"] == 2
                summary["phase4_webmcp_ops_verified"] = 8

                # Phase 5: Question -> Claim -> Secondary Pages -> Handoff -> Ctrl+K
                page.get_by_role("link", name="研究總覽").first.click()
                q_toggle = page.locator("summary:has-text('記錄研究問題')").first
                q_toggle.wait_for(state="visible", timeout=10000)
                q_toggle.click()
                q_form = q_toggle.locator("xpath=ancestor::details[1]").locator("form")
                q_form.locator("textarea, input[type='text']").first.fill("集水區基流記憶效應如何影響多年期乾旱恢復時間尺度？")
                q_form.get_by_role("button", name="記錄研究問題").click()
                page.wait_for_selector("text=集水區基流記憶效應如何影響多年期乾旱恢復時間尺度？", timeout=10000)

                page.get_by_role("link", name="證據").first.click()
                claim_panel = page.locator("section, article, .panel").filter(has_text="記錄論述").first
                claim_form = claim_panel.locator("form").first
                claim_form.locator("textarea").nth(0).fill("流域深層地下水蓄水延長氣象乾旱至水文乾旱的滯後與恢復期。")
                claim_form.locator("textarea").nth(1).fill("跨氣候區樣本尚缺高寒冰川融雪流域之對照實證。")
                first_cb = claim_form.locator("input[type='checkbox'][name='source_ids']").first
                if first_cb.count() > 0:
                    first_cb.check()
                claim_form.get_by_role("button", name="記錄論述").click()
                page.wait_for_selector("text=流域深層地下水蓄水延長氣象乾旱至水文乾旱的滯後與恢復期。", timeout=10000)

                sec_toggle = page.locator("nav button, nav summary").filter(has_text="分析與寫作").first
                if sec_toggle.count() > 0 and not page.get_by_role("link", name="設計與結果").first.is_visible():
                    sec_toggle.click()
                for nav_name in ("設計與結果", "論文", "審閱與交付"):
                    page.get_by_role("link", name=nav_name).first.click()
                    page.wait_for_timeout(150)
                    _check_no_overflow(page, f"phase5_page_{nav_name}", overflow_failures)

                page.get_by_role("link", name="文獻").first.click()
                page.locator(".catalog-handoff-trigger").first.click()
                modal = page.locator('[role="dialog"]')
                modal.locator(".agent-connect-card").wait_for(state="visible", timeout=10000)
                assert "WebMCP 已註冊工具 · 8" in modal.inner_text()
                modal.get_by_role("button", name="建立追蹤交接任務").click()
                modal.locator("text=已於「審查與交付」建立可追蹤的交接任務").wait_for(state="visible", timeout=10000)
                page.keyboard.press("Escape")

                page.keyboard.press("Control+k")
                pal = page.locator(".command-palette-dialog, [role='dialog']").last
                pal.locator("input").first.fill("Remote Sensing")
                pal.get_by_text("Remote Sensing Soil Moisture Assimilation Benchmark").first.click()
                summary["phase5_pipeline_verified"] = True

                # Phase 6: Reload + Same-Port Server Restart Resume + Post-Restart Write
                page.reload(wait_until="networkidle")
                page.wait_for_function("() => document.body.innerText.includes('流域乾旱韌性整合研究')", timeout=15000)
                assert _exec_webmcp(page, "research_hub_get_overview")["counts"]["total"] == 3

                saved_port = server1.server_port
                _stop_server(server1, thread1)
                server1 = None
                thread1 = None
                server2, thread2, url2 = _start_server(ws_root, port=saved_port)

                page.goto(url2, wait_until="networkidle")
                page.wait_for_function("() => document.body.innerText.includes('流域乾旱韌性整合研究')", timeout=15000)
                assert page.evaluate("() => document.documentElement.getAttribute('data-theme')") == "light"
                assert "文獻" in page.locator("#workspace-navigation").inner_text()

                ov_resume = _exec_webmcp(page, "research_hub_get_overview")
                rev_resumed = ov_resume["revision"]
                post_curate = _exec_webmcp(
                    page,
                    "research_hub_curate_papers",
                    {"expected_revision": rev_resumed, "items": [{"source_id": third_id, "tags": ["resumed-after-restart"]}]},
                )
                assert post_curate["ok"] and post_curate["revision"] != rev_resumed

                ws_check = Workspace(ws_root)
                snap_final = ws_check.snapshot("hydro-e2e")
                assert sum(1 for r in snap_final["records"] if r["kind"] == "source") == 3
                assert sum(1 for r in snap_final["records"] if r["kind"] == "question") == 1
                assert sum(1 for r in snap_final["records"] if r["kind"] == "claim") == 1
                assert len(snap_final["tasks"]) >= 1
                _check_no_overflow(page, "phase6_resumed_after_restart", overflow_failures)
                if output_dir is not None:
                    page.screenshot(path=str(output_dir / "v180_e2e_resumed.png"))

                summary["phase6_restart_resume_verified"] = True
                browser.close()
        finally:
            try:
                _stop_server(server1, thread1)
            finally:
                _stop_server(server2, thread2)

        assert not console_errors, f"Console errors: {console_errors}"
        assert not page_errors, f"Page errors: {page_errors}"
        assert not http_failures, f"HTTP failures: {http_failures}"
        assert not overflow_failures, f"Overflow failures: {overflow_failures}"
        summary.update({"ok": True, "console_errors": 0, "page_errors": 0})
        return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=None, help="Optional directory for journey screenshots")
    args = parser.parse_args()
    print(json.dumps(run_journey(args.output), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
