import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { dictionaries, en, translator, zhTW } from "./i18n";
import { zhCN } from "./i18n.zhCN";
import {
  localizedCategoryLabel,
  scopeDisplayLabel,
  screeningDisplayLabel,
  type ChartScopeTone,
  type ChartScreeningState,
} from "./chartHelpers";
import { YearCategoryBrickChart } from "./YearCategoryBrickChart";
import { ResearchFlowSankey } from "./ResearchFlowSankey";
import { SmartVisualStudio } from "./SmartSynthesisCharts";
import { IntegrationsSetup } from "./IntegrationsSetup";
import { ThemeModeCards, ThemeQuickButton } from "./ThemeToggle";
import { CommandPalette } from "./CommandPalette";
import type { ResearchRecord, Workspace } from "./types";

vi.mock("./api", () => ({
  api: vi.fn(() => new Promise(() => {})),
  recoverCsrfIfForbidden: vi.fn(async () => false),
  refreshSessionTokens: vi.fn(async () => true),
  ApiError: class ApiError extends Error {
    status = 500;
    code = "error";
  },
  segment: encodeURIComponent,
}));

afterEach(cleanup);

// Strictly Traditional-only CJK glyphs (every character here has a distinct Simplified counterpart
// and must never appear in Mainland Simplified Chinese UI strings).
const TRADITIONAL_ONLY_REGEX =
  /[體語檔專資篩選預設掛檢視標籤網複製貼訊紀錄務單儲確認關閉開啟顯隱錯誤進寫說讀論證圖總時間軸偽實號數學書報僅與為於從這們點雙獻審閱連結態條覽頁欄題類組變動執測驗載匯註刪項畫調構範圍徑線鍵盤鎖轉碼詳細則對齊縮寬壓統計權護離無個裡後發現經過還該請讓給將當應會嗎沒麼樣種內]/;

// Mainland-vs-Taiwan terminology leaks even when converted to Simplified characters.
const TAIWAN_JARGON_REGEX =
  /软体|硬体|滑鼠|快取|介接|语系|唯读|专案|讯息|资料库|记忆体|预设值|视窗系统|档案夹|连结器/;

function extractPlaceholders(value: string): string[] {
  return [...value.matchAll(/\{[a-zA-Z0-9_]+\}/g)]
    .map((m) => m[0])
    .sort();
}

const NON_TEST_SOURCES = import.meta.glob(
  ["./*.ts", "./*.tsx", "!./*.test.*", "!./*.d.ts", "!./i18n.ts", "!./i18n.zhCN.ts"],
  { query: "?raw", import: "default", eager: true },
) as Record<string, string>;

describe("zh-CN dictionary parity and Simplified Chinese purity", () => {
  it("achieves 100% key parity, non-empty values, and 100% {placeholder} parity across en, zh-TW, and zh-CN", () => {
    const enKeys = Object.keys(en).sort();
    const twKeys = Object.keys(zhTW).sort();
    const cnKeys = Object.keys(zhCN).sort();
    const dictCnKeys = Object.keys(dictionaries["zh-CN"]).sort();

    expect(cnKeys).toEqual(enKeys);
    expect(twKeys).toEqual(enKeys);
    expect(dictCnKeys).toEqual(enKeys);

    const emptyKeys: string[] = [];
    const placeholderMismatches: string[] = [];
    for (const key of enKeys as Array<keyof typeof en>) {
      const cnVal = zhCN[key];
      if (typeof cnVal !== "string" || cnVal.trim().length === 0) {
        emptyKeys.push(key);
      }
      const enPh = extractPlaceholders(en[key]);
      const twPh = extractPlaceholders(zhTW[key]);
      const cnPh = extractPlaceholders(cnVal);
      if (
        JSON.stringify(cnPh) !== JSON.stringify(enPh) ||
        JSON.stringify(twPh) !== JSON.stringify(enPh)
      ) {
        placeholderMismatches.push(
          `${key}: en=${JSON.stringify(enPh)} tw=${JSON.stringify(twPh)} cn=${JSON.stringify(cnPh)}`,
        );
      }
    }

    expect(emptyKeys).toEqual([]);
    expect(placeholderMismatches).toEqual([]);
  });

  it("contains zero Traditional-only characters or Taiwan jargon in i18n.zhCN.ts", () => {
    const offenders: string[] = [];
    for (const [key, value] of Object.entries(zhCN)) {
      const tradMatch = value.match(TRADITIONAL_ONLY_REGEX);
      if (tradMatch) {
        offenders.push(`${key} [trad:${tradMatch[0]}]: ${value}`);
      }
      const jargonMatch = value.match(TAIWAN_JARGON_REGEX);
      if (jargonMatch) {
        offenders.push(`${key} [jargon:${jargonMatch[0]}]: ${value}`);
      }
    }
    expect(offenders).toEqual([]);
  });

  it("contains zero Traditional-only characters or Taiwan jargon in inline zh-CN literals across web/src", () => {
    const entries = Object.entries(NON_TEST_SOURCES);
    expect(entries.length).toBeGreaterThan(15);
    const offenders: string[] = [];

    for (const [filePath, content] of entries) {
      const fileName = filePath.replace(/^\.\//, "");
      // Check inline `"zh-CN": "..."` strings and `"zh-CN": { ... }` blocks
      const singleLineMatches = content.matchAll(/"zh-CN"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"/g);
      for (const m of singleLineMatches) {
        const text = m[1];
        const trad = text.match(TRADITIONAL_ONLY_REGEX);
        const jargon = text.match(TAIWAN_JARGON_REGEX);
        if (trad || jargon) {
          offenders.push(`${fileName}: ${m[0]} (${trad?.[0] ?? jargon?.[0]})`);
        }
      }

      // Also scan multiline `"zh-CN": { ... }` blocks
      const lines = content.split(/\r?\n/);
      let braceDepth = 0;
      let inZhCnBlock = false;
      for (let i = 0; i < lines.length; i++) {
        const line = lines[i];
        if (!inZhCnBlock && /"zh-CN"\s*:\s*\{/.test(line)) {
          inZhCnBlock = true;
          braceDepth = 0;
        }
        if (inZhCnBlock) {
          for (const ch of line) {
            if (ch === "{") braceDepth++;
            if (ch === "}") braceDepth--;
          }
          // Skip comments
          const codePart = line.replace(/\/\/.*$/, "");
          const stringLiterals = codePart.matchAll(/"([^"\\]*(?:\\.[^"\\]*)*)"|`([^`\\]*(?:\\.[^`\\]*)*)`/g);
          for (const sm of stringLiterals) {
            const txt = sm[1] ?? sm[2] ?? "";
            const trad = txt.match(TRADITIONAL_ONLY_REGEX);
            const jargon = txt.match(TAIWAN_JARGON_REGEX);
            if (trad || jargon) {
              offenders.push(`${fileName}:${i + 1}: ${txt} (${trad?.[0] ?? jargon?.[0]})`);
            }
          }
          if (braceDepth <= 0 && /\}/.test(line)) {
            inZhCnBlock = false;
          }
        }
      }
    }

    expect(offenders).toEqual([]);
  });

  it("has no unhandled binary locale === 'zh-TW' / locale !== 'zh-TW' / isZh branches in non-test source files", () => {
    const entries = Object.entries(NON_TEST_SOURCES);
    expect(entries.length).toBeGreaterThan(15);

    const allowedLinePatterns = [
      /aria-pressed=\{locale === "zh-TW"\}/,
      /aria-checked=\{currentLocale === "zh-TW"\}/,
      /saved === "zh-TW"/,
      /docLang === "zh-TW"/,
      /t\("language"\) === "介面語言" \? "zh-TW"/,
      /is-selected/,
      /onClick=\{/,
      /lang="zh-TW"/,
      /case "zh-TW"/,
      /"zh-TW":/,
      /'zh-TW':/,
    ];

    const suspicious: string[] = [];
    for (const [filePath, content] of entries) {
      const fileName = filePath.replace(/^\.\//, "");
      const lines = content.split(/\r?\n/);
      lines.forEach((line: string, idx: number) => {
        const trimmed = line.trim();
        if (trimmed.startsWith("//") || trimmed.startsWith("*")) return;
        const hasBinaryZhTw =
          /\b(?:locale|lang|currentLocale|resolvedLocale)\s*[!=]==?\s*["']zh-TW["']/.test(trimmed) ||
          /\bconst\s+isZh\b/.test(trimmed) ||
          /\bisZh\s*\?/.test(trimmed);
        if (!hasBinaryZhTw) return;
        if (allowedLinePatterns.some((pat) => pat.test(trimmed))) return;
        suspicious.push(`${fileName}:${idx + 1}: ${trimmed}`);
      });
    }

    expect(suspicious).toEqual([]);
  });
});

describe("zh-CN rendered component smoke tests", () => {
  const sampleSources: ResearchRecord[] = [
    {
      id: "src-1",
      kind: "source",
      data: {
        title: "Agentic Hydrology Benchmark",
        authors: ["Wei Lin"],
        year: "2024",
        category: "llm",
        reading_scope: "full-text",
        tags: ["hydrology"],
      },
    },
    {
      id: "src-2",
      kind: "source",
      data: {
        title: "Human Reservoir Operators",
        authors: ["Hao Du"],
        year: "2022",
        category: "human",
        reading_scope: "abstract",
        tags: ["reservoir"],
      },
    },
  ];
  const sampleScreenings: ResearchRecord[] = [
    { id: "scr-1", kind: "screening", data: { source_id: "src-1", decision: "include" } },
  ];
  const sampleClaims: ResearchRecord[] = [
    { id: "clm-1", kind: "claim", data: { text: "Claim 1", source_ids: ["src-1"] } },
  ];
  const sampleOutlines: ResearchRecord[] = [
    { id: "out-1", kind: "outline", data: { section: "Methods", claim_ids: ["clm-1"], source_ids: ["src-1"] } },
  ];
  const sampleWorkspace: Workspace = {
    ok: true,
    projects: [{ id: "p1", title: "Demo", archetype: "review", goal: "Goal" }],
    protection_scope: "local",
    capabilities: {
      codex: { status: "available", message: "Ready" },
      writing: { status: "available", message: "Ready" },
      approval: { status: "available", message: "Ready" },
    },
  };

  it("renders YearCategoryBrickChart in zh-CN without Traditional leaks", () => {
    const { container } = render(
      React.createElement(YearCategoryBrickChart, {
        records: sampleSources,
        screenings: sampleScreenings,
        locale: "zh-CN",
        onSelectRecord: () => {},
      }),
    );
    expect(screen.getByText("文献发表时间轴")).toBeInTheDocument();
    expect(screen.getByRole("group", { name: "着色维度" })).toBeInTheDocument();
    expect(container.textContent).not.toMatch(TRADITIONAL_ONLY_REGEX);
  });

  it("renders ResearchFlowSankey in zh-CN without Traditional leaks", () => {
    const { container } = render(
      React.createElement(ResearchFlowSankey, {
        allSources: sampleSources,
        screenings: sampleScreenings,
        claims: sampleClaims,
        outlines: sampleOutlines,
        locale: "zh-CN",
      }),
    );
    expect(screen.getByText("文献到论文研究流向图 (Sankey)")).toBeInTheDocument();
    expect(screen.getByText("数据表")).toBeInTheDocument();
    expect(container.textContent).not.toMatch(TRADITIONAL_ONLY_REGEX);
  });

  it("renders SmartVisualStudio in zh-CN without Traditional leaks", () => {
    const { container } = render(
      React.createElement(SmartVisualStudio, {
        sources: sampleSources,
        allSources: sampleSources,
        screenings: sampleScreenings,
        claims: sampleClaims,
        outlines: sampleOutlines,
        locale: "zh-CN",
        onSelectYear: () => {},
        onSelectScope: () => {},
        onNavigateLiterature: () => {},
        onNavigate: () => {},
      }),
    );
    expect(screen.getByText("智能研究图表工作台")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "年份主题积木墙" })).toBeInTheDocument();
    expect(container.textContent).not.toMatch(TRADITIONAL_ONLY_REGEX);
  });

  it("renders IntegrationsSetup, ThemeQuickButton, ThemeModeCards, and CommandPalette in zh-CN", () => {
    const tCn = translator("zh-CN");
    const { container, unmount } = render(
      React.createElement(
        React.Fragment,
        null,
        React.createElement(IntegrationsSetup, {
          workspace: sampleWorkspace,
          locale: "zh-CN",
          t: tCn,
        }),
        React.createElement(ThemeQuickButton, {
          mode: "light",
          onChange: () => {},
          locale: "zh-CN",
        }),
        React.createElement(ThemeModeCards, {
          mode: "light",
          onChange: () => {},
          locale: "zh-CN",
        }),
      ),
    );
    expect(screen.getByRole("button", { name: "设置" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "切换至深色主题" })).toBeInTheDocument();
    expect(screen.getByRole("radiogroup", { name: "外观主题模式" })).toBeInTheDocument();
    expect(container.textContent).not.toMatch(TRADITIONAL_ONLY_REGEX);
    unmount();

    const paletteResult = render(
      React.createElement(CommandPalette, {
        open: true,
        onClose: () => {},
        projects: sampleWorkspace.projects,
        currentProjectId: "p1",
        onSelectProject: () => {},
        sources: sampleSources,
        onNavigate: () => {},
        locale: "zh-CN",
      }),
    );
    expect(screen.getByRole("dialog", { name: "全局命令面板" })).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(TRADITIONAL_ONLY_REGEX);
    paletteResult.unmount();
  });

  it("ignores Object.prototype keys like constructor and toString in chart label helpers and charts", () => {
    expect(localizedCategoryLabel("constructor", "zh-CN")).toBe("constructor");
    expect(localizedCategoryLabel("toString", "zh-CN")).toBe("toString");
    expect(scopeDisplayLabel("constructor" as ChartScopeTone, "zh-CN")).toBe("未知范围");
    expect(screeningDisplayLabel("toString" as ChartScreeningState, "zh-CN")).toBe("待筛选");

    const protoSources: ResearchRecord[] = [
      {
        id: "proto-1",
        kind: "source",
        data: {
          title: "Prototype Category Paper A",
          authors: ["Wei Lin"],
          year: "2024",
          category: "constructor",
          reading_scope: "full-text",
        },
      },
      {
        id: "proto-2",
        kind: "source",
        data: {
          title: "Prototype Category Paper B",
          authors: ["Hao Du"],
          year: "2024",
          category: "toString",
          reading_scope: "abstract",
        },
      },
    ];

    const brickRender = render(
      React.createElement(YearCategoryBrickChart, {
        records: protoSources,
        screenings: [],
        locale: "zh-CN",
        onSelectRecord: () => {},
      }),
    );
    expect(screen.getByText("全文")).toBeInTheDocument();
    expect(screen.getByText("仅摘要")).toBeInTheDocument();
    expect(brickRender.container.textContent).not.toMatch(TRADITIONAL_ONLY_REGEX);
    fireEvent.click(screen.getByRole("button", { name: "研究主题" }));
    expect(screen.getByText("constructor")).toBeInTheDocument();
    expect(screen.getByText("toString")).toBeInTheDocument();
    expect(brickRender.container.textContent).not.toMatch(TRADITIONAL_ONLY_REGEX);
    brickRender.unmount();

    const studioRender = render(
      React.createElement(SmartVisualStudio, {
        sources: protoSources,
        allSources: protoSources,
        screenings: [],
        claims: [],
        outlines: [],
        locale: "zh-CN",
        onSelectYear: () => {},
        onSelectScope: () => {},
        onNavigateLiterature: () => {},
        onNavigate: () => {},
      }),
    );
    fireEvent.click(screen.getByRole("tab", { name: "PRISMA 与空白矩阵" }));
    expect(screen.getByText("constructor")).toBeInTheDocument();
    expect(screen.getByText("toString")).toBeInTheDocument();
    expect(studioRender.container.textContent).not.toMatch(TRADITIONAL_ONLY_REGEX);
    studioRender.unmount();
  });
});
