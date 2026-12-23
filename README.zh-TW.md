<!-- mcp-name: io.github.WenyuChiou/research-hub -->

<div align="center">

<a id="workspace-preview"></a>

[![文獻閱讀臺，可見搜尋文獻與指令、比對 DOI 書目](docs/images/workspace-ui.zh-TW.png)](docs/images/workspace-ui.zh-TW.png)

<sub>開發版截圖 · <a href="#preview-build">安裝這一版</a></sub>

**繁體中文** · [English](README.md) · [工作區指南](docs/workspace-guide.zh-TW.md) · [安裝](docs/setup.md) · [架構](docs/workspace-architecture.md) · [版本紀錄](CHANGELOG.md)

</div>

# Research Hub

**在自己的電腦上讀文獻、核對原文證據、管理論文草稿。**

<sub>**程式與命令列助手**</sub><br>
<img src="https://raw.githubusercontent.com/WenyuChiou/research-hub/master/docs/images/chips/chip-claude-code.svg" alt="Claude Code" height="28"> <img src="https://raw.githubusercontent.com/WenyuChiou/research-hub/master/docs/images/chips/chip-codex.svg" alt="Codex" height="28"> <img src="https://raw.githubusercontent.com/WenyuChiou/research-hub/master/docs/images/chips/chip-antigravity.svg" alt="Antigravity" height="28"> <img src="https://raw.githubusercontent.com/WenyuChiou/research-hub/master/docs/images/chips/chip-cursor.svg" alt="Cursor" height="28"> <img src="https://raw.githubusercontent.com/WenyuChiou/research-hub/master/docs/images/chips/chip-openclaw.svg" alt="OpenClaw" height="28">

<sub>**個人助手**</sub><br>
<img src="https://raw.githubusercontent.com/WenyuChiou/research-hub/master/docs/images/chips/chip-claude-duet.svg" alt="Claude Duet" height="28"> <img src="https://raw.githubusercontent.com/WenyuChiou/research-hub/master/docs/images/chips/chip-muse.svg" alt="Muse" height="28"> <img src="https://raw.githubusercontent.com/WenyuChiou/research-hub/master/docs/images/chips/chip-grok-bot.svg" alt="Grok Bot" height="28"> <img src="https://raw.githubusercontent.com/WenyuChiou/research-hub/master/docs/images/chips/chip-dots.svg" alt="dots" height="28">

<sub>**網頁對話助手**</sub><br>
<img src="https://raw.githubusercontent.com/WenyuChiou/research-hub/master/docs/images/chips/chip-claude.svg" alt="Claude" height="28"> <img src="https://raw.githubusercontent.com/WenyuChiou/research-hub/master/docs/images/chips/chip-chatgpt.svg" alt="ChatGPT" height="28"> <img src="https://raw.githubusercontent.com/WenyuChiou/research-hub/master/docs/images/chips/chip-gemini.svg" alt="Gemini" height="28">

<sub>**文獻與筆記**</sub><br>
<img src="https://raw.githubusercontent.com/WenyuChiou/research-hub/master/docs/images/chips/chip-zotero.svg" alt="Zotero" height="28"> <img src="https://raw.githubusercontent.com/WenyuChiou/research-hub/master/docs/images/chips/chip-obsidian.svg" alt="Obsidian" height="28"> <img src="https://raw.githubusercontent.com/WenyuChiou/research-hub/master/docs/images/chips/chip-notebooklm.svg" alt="NotebookLM" height="28">

## 30 秒快速開始

<a id="start-here"></a>

從 [PyPI](https://pypi.org/project/research-hub-pipeline/) 安裝並啟動離線示範：

```sh
pip install -U research-hub-pipeline
research-hub open --demo
```

會在 `~/research-hub-workspace` 開啟 [http://127.0.0.1:8765/app/](http://127.0.0.1:8765/app/)（只在全新或空白資料夾建立範例）。

- **路線 A — 僅用 AI 主機：** 載入[可攜式技能](skills/research-hub/)（[技能載入](docs/setup.md#installed-skill-files) · [主機支援](docs/ai-host-support.md)）。不需要安裝 Hub，也不需要 Zotero、Obsidian 或 NotebookLM。試問：「*第一個請求：找 LLM 模擬人類決策的論文，附上連結、相關性與閱讀限制。*」你會取得附連結的來源清單與閱讀範圍。
- **路線 B — 本機工作站：** 需 Python 3.10+、Git 及本機瀏覽器。從[工作臺預覽](#workspace-preview)認識閱讀臺；[成果保存](docs/contracts/native-discovery-view.md)與[任務交接](docs/workspace-guide.zh-TW.md#writing-adapter-preview)僅寫入選定目的地與授權範圍。

<a id="preview-build"></a>

<details>
<summary>在新資料夾安裝截圖中的開發版（git clone）</summary>

先執行第一段，再選作業系統對應的指令。此修訂版已內含編譯好的介面。使用空白示範資料夾，與既有專案分開。

```sh
git clone -c core.autocrlf=false https://github.com/WenyuChiou/research-hub.git
cd research-hub
git fetch --no-tags origin d8ea50d2200ceb6339e68e52618e14353f34c03a
git checkout --detach d8ea50d2200ceb6339e68e52618e14353f34c03a
```

**macOS / Linux**

```sh
python3 -m venv .venv
./.venv/bin/python -m pip install -e .
./.venv/bin/python -m research_hub open --demo --root ./workspace-demo
```

**Windows PowerShell**

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m research_hub open --demo --root ./workspace-demo
```

![兩個起點：在工具可用的相容 AI 主機中研究，不必安裝 Hub；或安裝 Hub，檢視已保存來源與提案。任務交接是選用步驟。由人檢視來源與證據；保存不等於閱讀或核准，也不會自動發布。](docs/images/research-entry-paths.zh-TW.svg)

- **啟動與 MCP 選項：** 支援 `--root`、`--port`、`--obsidian-vault`、`RESEARCH_HUB_WRITING_ADAPTER=/path|off`、`research-hub install --mcp --platform {claude-desktop,claude-code,cursor,antigravity,codex} --workspace-root <path> --dry-run`，以及 `research-hub workspace cleanup --root <path> --dry-run`。
- **手動啟動：** 先執行 `python -m research_hub project demo --root ./workspace-demo --json`，再執行 `python -m research_hub serve --workspace --root ./workspace-demo`。
- 可查閱[截圖環境與雜湊值](docs/workspace-visual-provenance.json)及[早期示範紀錄 `45c5fcc`](docs/readme-verification-history.md#source-demo-first-task-2026-11-07)。

<a id="published-dashboard"></a>

- **舊版靜態儀錶板（`1.2.0`）：** `pip install research-hub-pipeline==1.2.0` 並執行 `research-hub dashboard --sample`（[安裝指南](docs/setup.md) · [導覽](docs/dashboard-walkthrough.md)）。

</details>

## 三步驟上手使用

<a id="first-run-checklist"></a>

1. 在**專案**選擇 `DEMO: floating-point reading and review outline`（`review-demo`），需要時切換 `繁 / 简 / EN`。
2. 開啟**文獻**並點選 **What Every Computer Scientist Should Know About Floating-Point Arithmetic**。
3. 在**搜尋文獻與指令**輸入 `1991` 並按 Enter（示範 DOI `10.1145/103162.103163`）。比對書目前，範例會顯示**尚未驗證**、**範圍未知**與**尚未保存摘要**（僅匯入書目欄位）。

## 核心功能與實機畫面

| 頁面 | 在研究流程中的分工 |
|---|---|
| **研究總覽** | 顯示四階段進度條、四分頁智慧圖表與證據雷達。 |
| **文獻** | 提供閱讀臺、**Markdown**／CSV 總表、矩陣、時間軸與分流。 |
| **證據** | 比對主張與原文，記錄支持、矛盾或證據缺口。 |
| **設計與結果** | 追蹤方法、執行收據、研究限制與 SHA-256 產物。 |
| **論文** | 管理 **Word**、**LaTeX**、**Markdown** 稿件、`.paper/` 與 Writing 介接檢查（測試鎖定 `2.0.1`）。 |
| **審閱與交付** | 審核 AI 提案（`awaiting_human`）、整備清單與交付 ZIP。 |

用**搜尋文獻與指令**（`Ctrl+K` / `⌘+K`）依篇名、DOI 或 `#標籤` 找目前專案的文獻。

- **比對 DOI 書目**只會將選定的 DOI 傳給 Crossref（必要時再查 OpenAlex），不改動已存書目。
- **證據 → 核對原文 → 尋找逐字引文**搜尋已連結文本；儲存判讀需以 `--human-approvals` 在本機確認。
- **證據 → 匯入研究檔案**預覽[三個範例檔](https://github.com/WenyuChiou/ai-research-skills/blob/8bd6a5e444ecc24bc2c4487ff2aecbf5a83a56d5/docs/examples.zh-TW.md#hub-file-check)，在 `.paper/` 內保存原檔、附件與 SHA-256 工作副本。

<details>
<summary>更多實機畫面與流程圖</summary>

[![在 review-demo 搜尋 1991](docs/images/showcase-search.zh-TW.png)](docs/images/showcase-search.zh-TW.png)

[![比對原始清單、附件和工作副本](docs/images/showcase-import.zh-TW.png)](docs/images/showcase-import.zh-TW.png)

[![研究總覽與證據雷達](docs/images/showcase-overview-radar.zh-TW.png)](docs/images/showcase-overview-radar.zh-TW.png)

[![深色文獻閱讀臺](docs/images/showcase-dark-desk.zh-TW.png)](docs/images/showcase-dark-desk.zh-TW.png)

[![深色文獻矩陣](docs/images/showcase-dark-matrix.zh-TW.png)](docs/images/showcase-dark-matrix.zh-TW.png)

[![論文頁，未連接寫作介接器](docs/images/showcase-writing-tools.zh-TW.png)](docs/images/showcase-writing-tools.zh-TW.png)

[![審閱與投稿整備檢查](docs/images/showcase-submission-readiness.zh-TW.png)](docs/images/showcase-submission-readiness.zh-TW.png)

[![尚未連接服務的設定頁](docs/images/showcase-settings-sync.zh-TW.png)](docs/images/showcase-settings-sync.zh-TW.png)

[早期生態系示意圖](docs/images/hero-ecosystem.zh-TW.png)

![研究生命週期概念圖](docs/images/workspace-lifecycle.zh-TW.png)

![寫作交接概念圖](docs/images/workspace-writing.zh-TW.png)

</details>

## 外部工具整合與 AI 協作

<a id="connect-your-ai-host"></a>

| 整合項目 | 快速設定（`設定` 或 CLI） | 同步與輸出 |
|---|---|---|
| **Zotero** | 儲存 `ZOTERO_LIBRARY_ID` 與 `ZOTERO_API_KEY` | Dry-run 預覽並同步 `[Research Hub] <專案名稱>` |
| **Obsidian（＋ Bases）** | 帶入 `--obsidian-vault` 或於**設定**填寫 Vault | 於 `.research/exports/` 產生 `.md` 與 `.base` |
| **NotebookLM** | [設定瀏覽器](docs/setup.md)後執行 `research-hub notebooklm login --auto-detect` | 建立限定來源包並產生 `upload_receipt.json` |
| **MCP、WebMCP 與匯出** | 掛載 [MCP／WebMCP](docs/ai-integrations.md) 或使用**代理交接** | 查詢流程、整理文獻庫或匯出 APA / BibTeX / RIS / CSL |

- DOI 比對確認的是書目紀錄；論點是否成立請在**證據**頁對照原文（未解析的 PDF 不計入全文閱讀）。
- **Stage 4–6 溯源與引文驗證：** 支援 `context check-scope`、`context record-run`、`context revision-impact`、`--strict` 主張／圖表核對，以及 `context verify-citations`／`context sync-citations`。
- **人類確認：** **可攜式交接**與**已連接 Codex** 提案皆先經 `awaiting_human` 審查再授權匯出；詳見 [paper-summarize](skills/paper-summarize/)（[CLI](docs/cli-reference.md#native-authored-source-summaries) · [契約](docs/native-source-summary.md)）。

## 文件導覽與環境設定

<a id="credential-reference"></a>
<details>
<summary>環境變數與選用套件擴充（`research-hub doctor`）</summary>

執行 `research-hub doctor` 健檢連線。選用擴充：Researcher / Humanities（`[playwright,secrets]`）、Analyst / Internal KM（`[import,secrets]`）。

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
- **版本與貢獻：** [版本紀錄](CHANGELOG.md) · [升級](UPGRADE.md) · [驗證與歷史紀錄](docs/readme-verification-history.md) · [參與開發](CONTRIBUTING.md) · [發布流程](docs/RELEASING.md) · [MIT 授權](LICENSE)
