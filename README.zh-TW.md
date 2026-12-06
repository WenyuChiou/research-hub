<!-- mcp-name: io.github.WenyuChiou/research-hub -->

# research-hub

**本機優先的 AI 研究工作站（Local-First Research Workstation）** —— 串聯 **Claude Code**、**Codex**、**Gemini**、**Antigravity**（[AI Research Skills](https://github.com/WenyuChiou/ai-research-skills)）與 **Zotero**、**Obsidian（含 Bases）**、**NotebookLM**，把文獻篩選、證據審查與稿件交付收斂在可驗證的本機 SQLite ＋ SHA-256 帳本。

繁體中文 · [English](README.md) · [工作區指南](docs/workspace-guide.zh-TW.md) · [安裝指南](docs/setup.md) · [開發者架構](docs/workspace-architecture.md) · [版本紀錄](CHANGELOG.md)

[![PyPI](https://img.shields.io/pypi/v/research-hub-pipeline.svg)](https://pypi.org/project/research-hub-pipeline/) [![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml) [![MIT 授權](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE) [![在 Socialistic 上線上試用 Research Hub: Literature Workspace](https://socialistic.ai/api/embed/research-hub-ba74db?lang=zh-Hant)](https://socialistic.ai/zh-Hant/skill/research-hub-ba74db?utm_source=github&utm_medium=readme&utm_campaign=20261203-trending-skills-active-repos&utm_content=badge)

![Research Hub 生態系主視覺圖：左側呈現 AI 代理協作與搜尋去重，中央顯示實機文獻閱讀臺與證據盲點雷達，右側呈現 Zotero、Obsidian、NotebookLM 三方同步與 SHA-256 溯源。](docs/images/hero-ecosystem.zh-TW.png)

## 30 秒快速開始

<a id="start-here"></a>
<a id="workspace-preview"></a>

從 [PyPI](https://pypi.org/project/research-hub-pipeline/) 安裝並啟動離線示範工作站，只需兩行指令：

```sh
pip install -U research-hub-pipeline
research-hub open --demo
```

執行 `open --demo` 會自動開啟 [http://127.0.0.1:8765/app/](http://127.0.0.1:8765/app/) 並建立 `~/research-hub-workspace`（絕不覆蓋既有資料；可搭配 `--root`、`--port` 或 `--obsidian-vault`）。

- **路線 A — 直接在 AI 主機使用（零安裝）：** 載入[可攜式技能](skills/research-hub/)（[技能載入方式](docs/setup.md#installed-skill-files) · [主機支援表](docs/ai-host-support.md) · [線上試用](https://socialistic.ai/zh-Hant/skill/research-hub-ba74db?utm_source=github&utm_medium=readme&utm_campaign=20261203-trending-skills-active-repos&utm_content=hyperlink)）。不需要安裝 Hub，也不需要 Zotero、Obsidian 或 NotebookLM；Codex MCP 尚未通過版本發布驗證。請試說：「*第一個請求：幫我找 LLM 模擬人類決策的文獻，列出來源連結、相關性、版本與實際讀取範圍。*」預期在主機中取得來源清單並誠實標明未知項目。
- **路線 B — 視覺化 Research Hub 工作站：** 需 Python 3.10+、Git 及本機瀏覽器。立即體驗上方[工作臺預覽](#workspace-preview)，探索範例書目、總表、交叉矩陣與盲點雷達；選用的[成果保存](docs/contracts/native-discovery-view.md)與[任務交接](docs/workspace-guide.zh-TW.md#writing-adapter-preview)僅寫入選定目的地與授權範圍。

<details>
<summary>進階：從原始碼安裝（git clone）、手動啟動與雙路徑示意圖</summary>

![兩個起點：在工具可用的相容 AI 主機中研究，不必安裝 Hub；或安裝 Hub，檢視已保存來源與提案。任務交接是選用步驟。由人檢視來源與證據；保存不等於閱讀或核准，也不會自動發布。](docs/images/research-entry-paths.zh-TW.svg)

```sh
git clone -c core.autocrlf=false https://github.com/WenyuChiou/research-hub.git
cd research-hub
```

**macOS / Linux**

```sh
python3 -m venv .venv
./.venv/bin/python -m pip install -e .
./.venv/bin/python -m research_hub open --demo
```

**Windows PowerShell**

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m research_hub open --demo
```

- **手動兩步驟啟動：** 先執行 `python -m research_hub project demo --root ./workspace-demo --json`，再執行 `python -m research_hub serve --workspace --root ./workspace-demo`。
- **畫面出處：** 上方實機圖擷取自 Windows 11 環境（`b2ca1ad`／`45c5fcc`）搭配離線示範資料（`review-demo`、`llm-decision-showcase`）；`summation-demo` 提供數值範例骨架。跨平臺 CI 與早期 Linux 實測（`2026-11-07`）詳見[驗證與歷史紀錄](docs/readme-verification-history.md#source-demo-first-task-2026-11-07)。

<a id="published-dashboard"></a>

- **舊版靜態儀錶板（`1.2.0`）：** `pip install research-hub-pipeline==1.2.0` 並執行 `research-hub dashboard --sample`（[安裝指南](docs/setup.md) · [儀錶板導覽](docs/dashboard-walkthrough.md)）。

</details>

## 三步驟上手使用

<a id="first-run-checklist"></a>

啟動示範後，跟著這三步在 60 秒內完成首次體驗：

1. 在**專案**選擇 `DEMO: floating-point reading and review outline`（`review-demo`），需要時可點左下角 **中** 切換繁體中文介面。
2. 開啟**文獻**並點選 **What Every Computer Scientist Should Know About Floating-Point Arithmetic**。
3. 確認該篇論文的 DOI `10.1145/103162.103163` 如實標註**尚未驗證**、**範圍未知**與**尚未保存摘要**，接著體驗 `#domain:*`／`#method:*` 標籤、**總表**、**矩陣**、`Ctrl+K`（`⌘K`）或按 `Ctrl+J` 喚出 **`✦ AI 助理`**。準備管理自己的資料時請見[使用自己的專案](docs/workspace-guide.zh-TW.md#使用自己的專案)。

## 核心功能與實機畫面

| 頁面 | 在研究流程中的分工 |
|---|---|
| **研究總覽** | 四階段進度條、四分頁**智慧圖表工作室**（總覽覆蓋率、**年份主題積木牆**、五層**證據流向 Sankey**、**PRISMA 與空白矩陣**）與**證據盲點雷達**。 |
| **文獻** | **閱讀**、**總表**（`Markdown`／`CSV` 匯出）、**矩陣**、**時間軸**、右側**上下文檢視欄**（`]` 切換）與鍵盤快速分流（`j`/`k`/`i`/`x`/`p`/`c` 附 5 秒復原）。 |
| **證據** | 將研究主張綁定至已驗證來源 ID，提前抓出僅憑摘要或單一來源的脆弱論點。 |
| **設計與結果** | 追蹤研究方法、實驗執行收據（`research-hub context record-run`）、研究限制與 SHA-256 分析產物。 |
| **論文** | 追蹤 **Word**、**LaTeX** 或 **Markdown** 稿件、`.paper/` 權威狀態、**Writing 1.8.0** 寫作帳本、修訂三件組稽核與離線分區段落作業。 |
| **審閱與交付** | 審核 AI 寫作提案（`awaiting_human`）、檢視五大支柱**投稿整備清單**與人工授權豁免，並於本機核准打包驗證交付 ZIP。 |

> *點擊下方任意截圖可檢視原始 `2880×1800` 高畫質介面細節。*

[![Research Hub 淺色模式文獻閱讀工作臺：顯示深色 AI-IDE 側欄、閱讀／總表／矩陣視圖切換、結構化標籤、一鍵引文列、篩選狀態與離線 review-demo 誠實揭露的範圍限制。](docs/images/workspace-ui.zh-TW.png)](docs/images/workspace-ui.zh-TW.png)

[![淺色模式研究總覽：顯示四階段研究進度條、出版年份分佈直方圖、閱讀範圍與篩選圓環圖，以及四象限證據風險與研究盲點雷達。](docs/images/showcase-overview-radar.zh-TW.png)](docs/images/showcase-overview-radar.zh-TW.png)

[![深色模式文獻閱讀工作臺：顯示深色巖灰介面、閱讀覆蓋比例條、結構化標籤、已保存摘要與一鍵複製 APA、BibTeX、citekey 及下載 RIS 按鈕。](docs/images/showcase-dark-desk.zh-TW.png)](docs/images/showcase-dark-desk.zh-TW.png)

<details>
<summary>更多實機畫面與架構圖：Writing 1.8.0 寫作工具、投稿整備清單、文獻矩陣、三方同步設定中心與研究流程</summary>

[![淺色模式論文頁面 Writing 1.8.0 工具：顯示文稿檢查、寫作帳本、修訂三件組稽核與分區段落作業分頁，以及離線 envelope-only 分區作業完成結果。](docs/images/showcase-v170-writing-tools.en.png)](docs/images/showcase-v170-writing-tools.en.png)

[![深色模式審閱與交付投稿整備清單：顯示五大支柱整備檢核結果、未授權發表提醒、快照指紋與人工豁免控制項。](docs/images/showcase-v170-submission-readiness.en.png)](docs/images/showcase-v170-submission-readiness.en.png)

[![深色模式文獻交叉矩陣：將專案文獻與閱讀範圍、篩選狀態、證據引用數及結構化主題標籤欄位進行二維交叉比對。](docs/images/showcase-dark-matrix.zh-TW.png)](docs/images/showcase-dark-matrix.zh-TW.png)

[![分類設定中心與同步中樞：顯示連線與同步分頁、即時狀態指示燈、高解析度 Obsidian、Zotero 與 NotebookLM 標誌、本機封裝收據及四種標準書目匯出。](docs/images/showcase-settings-sync.zh-TW.png)](docs/images/showcase-settings-sync.zh-TW.png)

![概念圖：研究問題串連文獻、證據、分析、稿件提案與人工審查；輸入變動後，相關工作需要重新檢視。](docs/images/workspace-lifecycle.zh-TW.png)

![概念圖：研究者準備任務，透過可攜式 AI 交接或已連接的 Codex 文字工作者取得提案，再檢查並明確接受或要求修改。](docs/images/workspace-writing.zh-TW.png)

</details>

## 外部工具整合與 AI 協作

<a id="connect-your-ai-host"></a>

| 整合項目 | 快速設定（`⚙ 設定` 或 CLI） | 連接後的一鍵操作與輸出 |
|---|---|---|
| **Zotero** | 加密儲存 `ZOTERO_LIBRARY_ID` ＋ `ZOTERO_API_KEY`（優先覆蓋環境變數） | **Dry-run 去重預覽** → 自動建立／歸入 `[Research Hub] <專案名稱>` Collection |
| **Obsidian（＋ Bases）** | 帶入 `--obsidian-vault` 或於**設定**填寫 Vault 路徑（單一設定兼做唯讀驗證與瀏覽） | 於 `.research/exports/` 產生 `.md` ＋ `.base` 資料庫檢視並以 `obsidian://` 開啟 |
| **NotebookLM** | 執行 `notebooklm login --auto-detect` 或匯入 `state.json` | 封裝限定來源包並一鍵 **`☁ 上傳至 NotebookLM`**（產生 `upload_receipt.json`） |
| **MCP、WebMCP 與交接** | 透過 **設定／交接卡片** 掛載本機 Stdio [MCP](docs/ai-integrations.md) 或瀏覽器原生 W3C **WebMCP**（`document/navigator.modelContext`） | 由外部代理人以唯讀 `workspace_inspect` 與樂觀鎖批次整理文獻，或匯出 **APA / BibTeX / RIS / CSL** |

- **誠實揭露閱讀邊界：** DOI 可解析絕不等於支持科學主張；未明確讀取的 PDF 與並列翻譯不計入全文精讀。
- **Stage 4–6 完整溯源：** 透過 `context check-scope` 隔離代理程式改動範圍、`context record-run` 寫入不可竄改的實驗收據，並以 `--strict` 驗證 `.paper/claims.yml` ↔ `.paper/figures.yml` 雙向綁定。
- **交付前必經人類確認：** 無論**可攜式交接**或**已連接 Codex／AI 助理**模式，提案都會先進入 `awaiting_human` 等待確認；受限原文檔案僅在明確授權時才會寫入外送 ZIP（詳見 [paper-summarize](skills/paper-summarize/) · [摘要 CLI](docs/cli-reference.md#native-authored-source-summaries) · [摘要契約](docs/native-source-summary.md) · [原生閱讀器匯出指南](src/research_hub/skills_data/research-hub/references/native-discovery-export.md)）。

## 文件導覽與環境設定

<a id="credential-reference"></a>
<details>
<summary>環境變數與選用套件擴充（`research-hub doctor`）</summary>

執行 `research-hub doctor` 可逐項健檢已設定連線。人物角色選用擴充：Researcher／Humanities（`[playwright,secrets]`）、Analyst／Internal KM（`[import,secrets]`）。

<!-- env-vars-table-start -->

| 名稱 | 必要性 | 用途 |
|---|---|---|
| `ZOTERO_API_KEY` | 僅 Zotero | Zotero API 驗證 |
| `ZOTERO_LIBRARY_ID` | 僅 Zotero | Zotero 文獻庫識別碼 |
| `SEMANTIC_SCHOLAR_API_KEY` | 否 | 選用搜尋 API key |
| `SEMANTIC_SCHOLAR_RPS` | 否 | 選用搜尋請求頻率設定 |
| `TAVILY_API_KEY` | 否 | 選用網路搜尋服務 |
| `BRAVE_API_KEY` | 否 | 選用網路搜尋服務 |

<!-- env-vars-table-end -->

</details>

- **使用手冊：** [工作區指南](docs/workspace-guide.zh-TW.md) · [工作區架構](docs/workspace-architecture.md) · [CLI 參考](docs/cli-reference.md) · [MCP 工具](docs/mcp-tools.md) · [穩定 API](docs/stable-api.md) · [能力基線](docs/capability-baseline.md)
- **版本與貢獻：** [版本紀錄](CHANGELOG.md) · [升級指南](UPGRADE.md) · [驗證與歷史紀錄](docs/readme-verification-history.md) · [參與開發](CONTRIBUTING.md) · [發布流程](docs/RELEASING.md) · [MIT 授權](LICENSE)
