import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import App from "./App";
import { en, translator } from "./i18n";
import { IntegrationsSetup } from "./IntegrationsSetup";
import { ManuscriptTools } from "./ManuscriptTools";
import { EvidenceBlindSpotRadar, ResearchStageStepper } from "./VisualInsights";
import { WorkstationInspectorRail } from "./WorkstationInspectorRail";
import type { Locale, ProjectDetail, ResearchRecord, Workspace } from "./types";

const RAW_CSS_MODULES = import.meta.glob("./*.css", {
  query: "?raw",
  import: "default",
  eager: true,
}) as Record<string, string>;

const TRADITIONAL_ONLY_REGEX =
  /[體語檔專資篩選預設掛檢視標籤網複製貼訊紀錄務單儲確認關閉開啟顯隱錯誤進寫說讀論證圖總時間軸偽實號數學書報僅與為於從這們點雙獻審閱連結態條覽頁欄題類組變動執測驗載匯註刪項畫調構範圍徑線鍵盤鎖轉碼詳細則對齊縮寬壓統計權護離無個裡後發現經過還該請讓給將當應會嗎沒麼樣種內]/;

const writingWarning = en.writingAuthorityUnbound;
const customWarning = "Custom warning: adapter fingerprint mismatch detected.";

const sampleSources: ResearchRecord[] = [
  {
    id: "src-1",
    kind: "source",
    data: {
      title: "Hydrological Coupling in Coupled Human-Natural Systems",
      authors: ["Lin, Wei", "Chen, Hao"],
      year: "2024",
      venue: "Journal of Hydrology",
      category: "Hydrology & CNHS",
      reading_scope: "full-text",
      tags: ["hydrology", "cnhs", "agent-based", "calibration"],
      locator: "https://example.org/src-1",
      doi: "10.1000/src-1",
    },
  },
  {
    id: "src-2",
    kind: "source",
    data: {
      title: "Abstract-Only Benchmark Study on Basin Governance",
      authors: ["Doe, Jane"],
      year: "2023",
      venue: "Water Resources Research",
      category: "Governance",
      reading_scope: "abstract",
      tags: ["governance", "basin"],
      locator: "https://example.org/src-2",
    },
  },
];

const sampleScreenings: ResearchRecord[] = [
  {
    id: "scr-1",
    kind: "screening",
    data: {
      source_id: "src-1",
      decision: "include",
      rationale: "Full-text empirical validation.",
    },
  },
];

const sampleClaims: ResearchRecord[] = [
  {
    id: "clm-1",
    kind: "claim",
    data: {
      text: "Feedback loops alter peak demand by 14%.",
      source_ids: ["src-2"],
      uncertainty: "Based on abstract-only single source.",
    },
  },
];

const guardrailDetail: ProjectDetail = {
  ok: true,
  project: {
    id: "guardrail-proj",
    title: "Guardrail Verification Project",
    archetype: "empirical",
    goal: "Verify calm UI/UX guardrails.",
  },
  records: [...sampleSources, ...sampleScreenings, ...sampleClaims],
  artifacts: [],
  tasks: [],
  actions: [],
  manuscript: null,
  workflow: null,
  warnings: [writingWarning, customWarning],
};

const guardrailWorkspace: Workspace = {
  ok: true,
  projects: [guardrailDetail.project],
  capabilities: {
    codex: { status: "unavailable", message: "off" },
    writing: { status: "unavailable", message: "off" },
    approval: { status: "available", message: "local" },
  },
  protection_scope: "local",
};

function jsonResponse(value: unknown): Response {
  return new Response(JSON.stringify(value), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function stubGuardrailFetch() {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/workspace")) return jsonResponse(guardrailWorkspace);
      if (url.includes("/dependencies")) return jsonResponse({ ok: true, dependencies: [] });
      return jsonResponse(guardrailDetail);
    }),
  );
}

function collectSelectorStyles(cssText: string, targetSelector: string): CSSStyleDeclaration[] {
  const styleEl = document.createElement("style");
  styleEl.textContent = cssText;
  document.head.append(styleEl);
  try {
    const matches: CSSStyleDeclaration[] = [];
    for (const rule of Array.from(styleEl.sheet?.cssRules ?? [])) {
      if (rule.type === CSSRule.STYLE_RULE) {
        const styleRule = rule as CSSStyleRule;
        const selectors = styleRule.selectorText.split(",").map((s) => s.trim());
        if (selectors.includes(targetSelector)) {
          matches.push(styleRule.style);
        }
      }
    }
    return matches;
  } finally {
    styleEl.remove();
  }
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.localStorage.clear();
  window.history.replaceState({}, "", "#overview");
});

describe("UI/UX PR 1 Guardrails", () => {
  it("1. Primary CTA Uniqueness: Overview, Literature, Evidence, and Design each expose <= 1 primary CTA in workspace headers/action bars", async () => {
    const user = userEvent.setup();
    stubGuardrailFetch();
    window.history.replaceState({}, "", "#overview");
    const { container } = render(<App />);

    await screen.findByText(customWarning);

    // Overview
    const overviewRoot = container.querySelector(
      '.page-content:not([hidden])',
    ) as HTMLElement;
    expect(overviewRoot).not.toBeNull();
    const overviewHeaderButtons = overviewRoot.querySelectorAll(
      ".next-step-actions .button.primary, .page-heading .button.primary",
    );
    expect(overviewHeaderButtons.length).toBeLessThanOrEqual(1);

    // Literature
    const sidebar = screen.getByRole("navigation");
    await user.click(within(sidebar).getByRole("link", { name: /Literature/i }));
    const litHeadingActions = container.querySelector(
      ".literature-library .catalog-heading-actions",
    ) as HTMLElement;
    expect(litHeadingActions).not.toBeNull();
    expect(litHeadingActions.querySelectorAll(".button.primary")).toHaveLength(1);
    const addSourceBtn = litHeadingActions.querySelector(".catalog-quick-add-trigger");
    const exportSyncBtn = litHeadingActions.querySelector(".catalog-handoff-trigger");
    expect(addSourceBtn).toHaveClass("button", "primary");
    expect(exportSyncBtn).toHaveClass("button", "secondary");

    // Evidence
    await user.click(within(sidebar).getByRole("link", { name: /Evidence/i }));
    const evidenceRoot = container.querySelector(
      '.page-content:not([hidden])',
    ) as HTMLElement;
    expect(evidenceRoot).not.toBeNull();
    const evidenceHeaderPrimary = evidenceRoot.querySelectorAll(
      ".vr-radar-panel .button.primary, .panel-heading .button.primary",
    );
    expect(evidenceHeaderPrimary.length).toBeLessThanOrEqual(1);

    // Design
    await user.click(within(sidebar).getByRole("link", { name: /Design/i }));
    const designRoot = container.querySelector(
      '.page-content:not([hidden])',
    ) as HTMLElement;
    expect(designRoot).not.toBeNull();
    const designActionPrimary = Array.from(
      designRoot.querySelectorAll(".button.primary"),
    ).filter((btn) => !btn.closest("form"));
    expect(designActionPrimary.length).toBeLessThanOrEqual(1);
  });

  it("2. Calm Metadata Badge Cap: Literature rows keep <= 2 enclosed pill/tag chips and render secondary metadata as plain middot text", async () => {
    const user = userEvent.setup();
    stubGuardrailFetch();
    window.history.replaceState({}, "", "#literature");
    const { container } = render(<App />);

    await screen.findAllByText(sampleSources[0].data.title as string);

    // Split view rows: <= 2 enclosed pills/badges per row and middot plain text submeta
    const splitRows = Array.from(
      container.querySelectorAll(".catalog-list table tbody tr"),
    );
    expect(splitRows.length).toBeGreaterThanOrEqual(2);
    for (const row of splitRows) {
      const pills = row.querySelectorAll(
        ".cite-key-chip, .badge, .scope-pill, .catalog-cat-pill, .tag-chip",
      );
      expect(pills.length).toBeLessThanOrEqual(2);
      const submeta = row.querySelector(".catalog-submeta");
      expect(submeta).not.toBeNull();
      expect(submeta!.textContent).toContain("·");
    }

    // Master Table view: title cell has 0 enclosed tag pills and renders inline middot tags/submeta
    await user.click(
      screen.getByRole("button", { name: new RegExp(en.catalogViewTable, "i") }),
    );
    const masterRows = Array.from(
      container.querySelectorAll("table.catalog-master-table tbody tr"),
    );
    expect(masterRows.length).toBeGreaterThanOrEqual(2);
    for (const row of masterRows) {
      const cells = row.querySelectorAll("td");
      const titleCell = cells[1];
      expect(
        titleCell.querySelectorAll(".tag-chip, .badge, .scope-pill, .catalog-cat-pill")
          .length,
      ).toBe(0);
      const submeta = titleCell.querySelector(".catalog-submeta");
      expect(submeta).not.toBeNull();
      expect(submeta!.textContent).toContain("·");
    }
    const inlineTags = container.querySelector(".catalog-row-tags-inline");
    expect(inlineTags).not.toBeNull();
    expect(inlineTags!.textContent).toContain("#hydrology · #cnhs · #agent-based · +1");
  });

  it("3. Zero Unlocalized Stepper Labels: ResearchStageStepper stage1Sub–stage4Sub have zero English in zh-TW/zh-CN and zero Traditional Chinese in zh-CN", () => {
    for (const locale of ["en", "zh-TW", "zh-CN"] as Locale[]) {
      const view = render(
        <ResearchStageStepper
          sources={sampleSources}
          screenings={sampleScreenings}
          claims={sampleClaims}
          outlines={[]}
          manuscript={null}
          artifacts={[]}
          warnings={[]}
          actions={[]}
          tasks={[]}
          currentPage="overview"
          locale={locale}
          onNavigate={() => {}}
        />,
      );
      const subs = Array.from(
        view.container.querySelectorAll(".vr-stage-meta > span:first-child"),
      );
      expect(subs).toHaveLength(4);
      if (locale === "zh-TW" || locale === "zh-CN") {
        for (const sub of subs) {
          expect(sub.textContent ?? "").not.toMatch(/[A-Za-z]/);
        }
      }
      if (locale === "zh-CN") {
        expect(view.container.textContent ?? "").not.toMatch(TRADITIONAL_ONLY_REGEX);
      }
      view.unmount();
    }
  });

  it("4. Cross-surface Warning Suppression + Light Wireframe + Appearance Tab LED removal", async () => {
    const user = userEvent.setup();
    stubGuardrailFetch();
    window.history.replaceState({}, "", "#overview");
    const { container, unmount } = render(<App />);

    await screen.findByText(customWarning);

    // Overview collapses writingAuthorityUnbound into details.writing-warning-disclosure, keeps customWarning in .notice.warnings
    const overviewDisclosure = container.querySelector(
      "details.writing-warning-disclosure",
    ) as HTMLDetailsElement | null;
    expect(overviewDisclosure).not.toBeNull();
    expect(overviewDisclosure!.open).toBe(false);
    expect(overviewDisclosure!.textContent).toContain(writingWarning);
    const overviewNotice = container.querySelector(".notice.warnings");
    expect(overviewNotice).not.toBeNull();
    expect(overviewNotice!.textContent).toContain(customWarning);
    expect(overviewNotice!.textContent).not.toContain(writingWarning);

    // Literature, Evidence, Design never render writingAuthorityUnbound inside .notice.warnings
    const sidebar = screen.getByRole("navigation");
    for (const navPattern of [/Literature/i, /Evidence/i, /Design/i]) {
      await user.click(within(sidebar).getByRole("link", { name: navPattern }));
      const notice = container.querySelector(".notice.warnings");
      expect(notice).not.toBeNull();
      expect(notice!.textContent).toContain(customWarning);
      expect(notice!.textContent).not.toContain(writingWarning);
    }

    // Manuscript keeps writingAuthorityUnbound visible inside .notice.warnings (uncollapsed)
    await user.click(within(sidebar).getByRole("link", { name: /Manuscript/i }));
    const manuscriptNotice = container.querySelector(".notice.warnings");
    expect(manuscriptNotice).not.toBeNull();
    expect(manuscriptNotice!.textContent).toContain(writingWarning);
    expect(manuscriptNotice!.textContent).toContain(customWarning);
    expect(container.querySelector("details.writing-warning-disclosure")).toBeNull();
    unmount();

    // Light ThemePreviewWireframe + Appearance tab LED removal
    render(<IntegrationsSetup workspace={guardrailWorkspace} t={translator("en")} />);
    await user.click(screen.getByRole("button", { name: en.integrationsSetup }));
    const dialog = screen.getByRole("dialog");
    const appearanceTab = dialog.querySelector(
      '[data-category="appearance"]',
    ) as HTMLElement | null;
    expect(appearanceTab).not.toBeNull();
    expect(appearanceTab!.querySelector(".status-led, .settings-led")).toBeNull();

    await user.click(appearanceTab!);
    const appearancePanel = dialog.querySelector('[role="tabpanel"]') as HTMLElement;
    expect(appearancePanel).not.toBeNull();
    expect(appearancePanel.querySelector(".status-led, .settings-led")).toBeNull();

    const lightCard = within(appearancePanel).getByRole("radio", { name: /Light/i });
    const rects = Array.from(lightCard.querySelectorAll("svg.theme-preview-svg rect"));
    expect(rects.length).toBeGreaterThan(0);
    const fills = rects.map((r) => (r.getAttribute("fill") ?? "").toLowerCase());
    expect(fills).not.toContain("#151f32");
    expect(fills).toContain("#e8ecf2");
  });

  it("5. Ellipsis CSS Guard: library.css enforces single-line ellipsis on .cat-nav-item / .cat-nav-label", () => {
    const libraryCss = RAW_CSS_MODULES["./library.css"];
    expect(typeof libraryCss).toBe("string");

    const labelRules = collectSelectorStyles(libraryCss, ".cat-nav-label");
    expect(labelRules.length).toBeGreaterThan(0);
    const hasNoWrap = labelRules.some((s) => s.whiteSpace === "nowrap");
    const hasOverflowHidden = labelRules.some((s) => s.overflow === "hidden");
    const hasEllipsis = labelRules.some((s) => s.textOverflow === "ellipsis");
    expect(hasNoWrap).toBe(true);
    expect(hasOverflowHidden).toBe(true);
    expect(hasEllipsis).toBe(true);

    const itemRules = collectSelectorStyles(libraryCss, ".cat-nav-item");
    expect(itemRules.length).toBeGreaterThan(0);
    expect(itemRules.some((s) => s.overflow === "hidden")).toBe(true);
    expect(itemRules.some((s) => s.minWidth === "0" || s.minWidth === "0px")).toBe(true);
  });

  it("6. Evidence Self-Link & Duplicate KPI Suppression: Evidence workspace hides .evidence-kpi-strip and self-navigation buttons", async () => {
    const user = userEvent.setup();
    const evidenceButtonPattern = /View evidence|Inspect Evidence|檢視證據|查看证据/i;
    stubGuardrailFetch();
    window.history.replaceState({}, "", "#evidence");
    const { container } = render(<App />);

    await screen.findByText(sampleClaims[0].data.text as string);

    expect(container.querySelector(".evidence-kpi-strip")).toBeNull();
    const radar = container.querySelector(".vr-radar-panel") as HTMLElement | null;
    expect(radar).not.toBeNull();
    expect(
      within(radar!).queryByRole("button", { name: evidenceButtonPattern }),
    ).toBeNull();

    const appToggle = radar!.querySelector(
      ".vr-radar-compact-toggle",
    ) as HTMLButtonElement | null;
    expect(appToggle).not.toBeNull();
    await user.click(appToggle!);
    const appGrid = radar!.querySelector(".vr-radar-grid") as HTMLElement | null;
    expect(appGrid).not.toBeNull();
    expect(appGrid!.getAttribute("role")).toBe("group");
    expect(
      within(radar!).queryByRole("button", { name: evidenceButtonPattern }),
    ).toBeNull();

    for (const locale of ["en", "zh-TW", "zh-CN"] as Locale[]) {
      const r = render(
        <EvidenceBlindSpotRadar
          sources={sampleSources}
          screenings={sampleScreenings}
          claims={sampleClaims}
          locale={locale}
          compact
          currentPage="evidence"
          onNavigate={() => {}}
        />,
      );
      expect(
        within(r.container).queryByRole("button", { name: evidenceButtonPattern }),
      ).toBeNull();

      const toggle = r.container.querySelector(
        ".vr-radar-compact-toggle",
      ) as HTMLButtonElement | null;
      expect(toggle).not.toBeNull();
      await user.click(toggle!);
      const grid = r.container.querySelector(".vr-radar-grid") as HTMLElement | null;
      expect(grid).not.toBeNull();
      expect(grid!.getAttribute("role")).toBe("group");
      expect(
        within(r.container).queryByRole("button", { name: evidenceButtonPattern }),
      ).toBeNull();
      r.unmount();
    }
  });

  it("7. Unlinked Claims Compact Radar: never shows All clear next to 35% and suppresses self-link on Evidence", async () => {
    const user = userEvent.setup();
    const unlinkedClaim: ResearchRecord = {
      id: "clm-unlinked-only",
      kind: "claim",
      data: {
        text: "Unlinked claim with zero supporting sources.",
        source_ids: [],
        uncertainty: "Needs supporting literature.",
      },
    };
    const expectedByLocale: Record<
      Locale,
      {
        clearText: string;
        highRiskPill: string;
        highRiskBadge: string;
        unlinkedTitle: string;
      }
    > = {
      en: {
        clearText: "All clear",
        highRiskPill: "1 high risk",
        highRiskBadge: "1 high risk",
        unlinkedTitle: "Unsupported Claims",
      },
      "zh-TW": {
        clearText: "無風險",
        highRiskPill: "1 高風險",
        highRiskBadge: "1 項高風險",
        unlinkedTitle: "無來源支撐主張",
      },
      "zh-CN": {
        clearText: "无风险",
        highRiskPill: "1 高风险",
        highRiskBadge: "1 项高风险",
        unlinkedTitle: "无来源支撑论点",
      },
    };
    const evidenceButtonPattern = /View evidence|Inspect Evidence|檢視證據|查看证据/i;

    for (const locale of ["en", "zh-TW", "zh-CN"] as Locale[]) {
      const expected = expectedByLocale[locale];
      const r = render(
        <EvidenceBlindSpotRadar
          compact
          currentPage="evidence"
          sources={[]}
          screenings={[]}
          claims={[unlinkedClaim]}
          locale={locale}
          onNavigate={() => {}}
        />,
      );

      expect(within(r.container).queryByText(expected.clearText)).toBeNull();
      expect(r.container.querySelector(".vr-radar-summary-pill.is-ok")).toBeNull();
      const dangerPill = r.container.querySelector(
        ".vr-radar-summary-pill.is-danger",
      ) as HTMLElement | null;
      expect(dangerPill).not.toBeNull();
      expect(dangerPill!.textContent).toContain(expected.highRiskPill);
      expect(within(r.container).getByText("35%")).toBeVisible();

      const toggle = r.container.querySelector(
        ".vr-radar-compact-toggle",
      ) as HTMLButtonElement | null;
      expect(toggle).not.toBeNull();
      await user.click(toggle!);

      expect(within(r.container).getByText(expected.unlinkedTitle)).toBeVisible();
      const cardBadge = r.container.querySelector(".vr-risk-badge.is-danger");
      expect(cardBadge).not.toBeNull();
      expect(cardBadge!.textContent).toBe(expected.highRiskBadge);
      expect(
        within(r.container).queryByRole("button", { name: evidenceButtonPattern }),
      ).toBeNull();
      if (locale === "zh-CN") {
        expect(r.container.textContent ?? "").not.toMatch(TRADITIONAL_ONLY_REGEX);
      }
      r.unmount();
    }
  });
});

describe("UI/UX PR 2 Guardrails", () => {
  it("8. Unified Reader + Inspector: docked readerPaneActive renders .inspector-reader-sync without duplicating .inspector-paper-card, while readerPaneActive=false restores .inspector-paper-card", async () => {
    const user = userEvent.setup();
    const onTogglePin = vi.fn();
    const onSwitchToTable = vi.fn();
    const tEn = translator("en");

    const baseProps = {
      open: true,
      docked: true,
      projectId: guardrailDetail.project.id,
      detail: guardrailDetail,
      focusedSourceId: "src-1",
      onSelectSource: vi.fn(),
      pinnedSourceIds: [],
      onTogglePin,
      onClearPins: vi.fn(),
      onQuickScreen: vi.fn().mockResolvedValue(undefined),
      onOpenInReader: vi.fn(),
      onNavigate: vi.fn(),
      onClose: vi.fn(),
      locale: "en" as Locale,
      t: tEn,
    };

    const activeView = render(
      <WorkstationInspectorRail
        {...baseProps}
        readerPaneActive
        onSwitchToTable={onSwitchToTable}
      />,
    );

    const syncCard = activeView.container.querySelector(".inspector-reader-sync") as HTMLElement | null;
    expect(syncCard).not.toBeNull();
    expect(syncCard).toBeVisible();
    expect(activeView.container.querySelector(".inspector-paper-card")).toBeNull();

    const pinBtn = within(syncCard!).getByRole("button", {
      name: new RegExp(en.inspectorPin, "i"),
    });
    await user.click(pinBtn);
    expect(onTogglePin).toHaveBeenCalledWith("src-1");

    const switchBtn = within(syncCard!).getByRole("button", {
      name: en.inspectorSwitchToTable,
    });
    await user.click(switchBtn);
    expect(onSwitchToTable).toHaveBeenCalledTimes(1);
    activeView.unmount();

    const tableView = render(
      <WorkstationInspectorRail
        {...baseProps}
        readerPaneActive={false}
        onSwitchToTable={onSwitchToTable}
      />,
    );
    expect(tableView.container.querySelector(".inspector-reader-sync")).toBeNull();
    const paperCard = tableView.container.querySelector(".inspector-paper-card") as HTMLElement | null;
    expect(paperCard).not.toBeNull();
    expect(paperCard).toBeVisible();
    tableView.unmount();
  });

  it("9. Calm Split Reader Header & Folded Cite Export: <= 2 enclosed badges in .catalog-meta, .catalog-meta-inline middot text, and collapsed details.cite-export-disclosure", async () => {
    stubGuardrailFetch();
    window.history.replaceState({}, "", "#literature");
    const { container } = render(<App />);

    await screen.findAllByText(sampleSources[0].data.title as string);

    const detailMeta = container.querySelector(
      ".catalog-detail-top .catalog-meta",
    ) as HTMLElement | null;
    expect(detailMeta).not.toBeNull();
    const enclosedBadges = detailMeta!.querySelectorAll(
      ".cite-key-chip, .scope-pill, .badge, .catalog-cat-pill, .catalog-year-pill",
    );
    expect(enclosedBadges.length).toBeGreaterThanOrEqual(1);
    expect(enclosedBadges.length).toBeLessThanOrEqual(2);

    const metaInline = detailMeta!.querySelector(".catalog-meta-inline") as HTMLElement | null;
    expect(metaInline).not.toBeNull();
    expect(metaInline!.textContent).toContain("2024");
    expect(metaInline!.textContent).toContain("·");

    const citeBar = container.querySelector(".catalog-cite-bar") as HTMLElement | null;
    expect(citeBar).not.toBeNull();
    expect(within(citeBar!).getByRole("button", { name: en.citeCopyApa })).toBeVisible();
    expect(within(citeBar!).getByRole("button", { name: en.citeCopyBib })).toBeVisible();
    expect(within(citeBar!).getByRole("button", { name: en.citeCopyKey })).toBeVisible();

    const exportDisclosure = citeBar!.querySelector(
      "details.cite-export-disclosure",
    ) as HTMLDetailsElement | null;
    expect(exportDisclosure).not.toBeNull();
    expect(exportDisclosure!.open).toBe(false);
    expect(
      within(exportDisclosure!).getByRole("button", {
        name: new RegExp(en.citeDownloadBib, "i"),
      }),
    ).toBeInTheDocument();
    expect(
      within(exportDisclosure!).getByRole("button", {
        name: new RegExp(en.citeDownloadRis, "i"),
      }),
    ).toBeInTheDocument();
  });

  it("10. Flat Evidence Rows & Empty Uncertainty Guard: empty/whitespace uncertainty omits .limitation, non-empty renders it, and library.css styles flat hairline .evidence-source-card", async () => {
    const mixedClaims: ResearchRecord[] = [
      {
        id: "clm-with-uncertainty",
        kind: "claim",
        data: {
          text: "Claim with recorded uncertainty.",
          source_ids: ["src-1"],
          uncertainty: "Based on single-basin calibration.",
        },
      },
      {
        id: "clm-empty-uncertainty",
        kind: "claim",
        data: {
          text: "Claim with empty uncertainty string.",
          source_ids: ["src-1"],
          uncertainty: "",
        },
      },
      {
        id: "clm-whitespace-uncertainty",
        kind: "claim",
        data: {
          text: "Claim with whitespace uncertainty.",
          source_ids: ["src-2"],
          uncertainty: "   \n  ",
        },
      },
    ];
    const evidenceDetail: ProjectDetail = {
      ...guardrailDetail,
      records: [...sampleSources, ...sampleScreenings, ...mixedClaims],
    };

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (url.endsWith("/workspace")) return jsonResponse(guardrailWorkspace);
        if (url.includes("/dependencies")) return jsonResponse({ ok: true, dependencies: [] });
        return jsonResponse(evidenceDetail);
      }),
    );

    window.history.replaceState({}, "", "#evidence");
    const { container } = render(<App />);

    await screen.findByText("Claim with recorded uncertainty.");

    const withUncertaintyCard = container.querySelector("#record-clm-with-uncertainty");
    const emptyUncertaintyCard = container.querySelector("#record-clm-empty-uncertainty");
    const whitespaceUncertaintyCard = container.querySelector("#record-clm-whitespace-uncertainty");

    expect(withUncertaintyCard).not.toBeNull();
    expect(emptyUncertaintyCard).not.toBeNull();
    expect(whitespaceUncertaintyCard).not.toBeNull();

    expect(withUncertaintyCard!.querySelectorAll(".limitation")).toHaveLength(1);
    expect(emptyUncertaintyCard!.querySelectorAll(".limitation")).toHaveLength(0);
    expect(whitespaceUncertaintyCard!.querySelectorAll(".limitation")).toHaveLength(0);

    const libraryCss = RAW_CSS_MODULES["./library.css"];
    expect(typeof libraryCss).toBe("string");
    const cardRules = collectSelectorStyles(libraryCss, ".evidence-source-card");
    expect(cardRules.length).toBeGreaterThan(0);
    expect(
      cardRules.some(
        (s) => s.backgroundColor === "transparent" || s.background === "transparent",
      ),
    ).toBe(true);
    expect(
      cardRules.some(
        (s) =>
          s.borderTopWidth === "1px" ||
          s.borderTop.includes("1px solid"),
      ),
    ).toBe(true);
  });

  it("11. WritingToolReportView Folded Raw JSON & Two-Tier Scoped Pass: renders .writing-report-summary above collapsed details.writing-raw-report and splits Scoped Pass into core + advanced tiers", async () => {
    const user = userEvent.setup();
    const meta = document.createElement("meta");
    meta.name = "research-hub-csrf-token";
    meta.content = "guardrail-csrf-token";
    document.head.appendChild(meta);

    try {
      vi.stubGlobal(
        "fetch",
        vi.fn(async () =>
          jsonResponse({
            ok: true,
            operation: "state",
            report: {
              status: "PASS",
              summary: "All manuscript authority checks passed cleanly.",
              findings: [],
            },
            exit_code: 0,
            adapter_sha256: "b".repeat(64),
            semantic_acceptance: "not_performed",
          }),
        ),
      );

      const { container } = render(
        <ManuscriptTools
          detail={guardrailDetail}
          writingCapability={{ status: "available", message: "Verified adapter" }}
          t={translator("en")}
          onSaved={async () => {}}
        />,
      );

      await user.click(screen.getByRole("button", { name: en.runWritingCheck }));
      const summary = await container.querySelector(".writing-report-summary")
        ? (container.querySelector(".writing-report-summary") as HTMLElement)
        : await screen.findByText("All manuscript authority checks passed cleanly.").then(
            () => container.querySelector(".writing-report-summary") as HTMLElement,
          );
      expect(summary).not.toBeNull();
      expect(summary).toBeVisible();
      expect(summary.textContent).toContain("All manuscript authority checks passed cleanly.");

      const rawDetails = container.querySelector(
        "details.writing-raw-report",
      ) as HTMLDetailsElement | null;
      expect(rawDetails).not.toBeNull();
      expect(rawDetails!.open).toBe(false);
      const rawPre = rawDetails!.querySelector("pre");
      expect(rawPre).not.toBeNull();
      expect(rawPre!.textContent).toContain('"status": "PASS"');

      await user.click(screen.getByRole("tab", { name: en.writingTabScopedPass }));
      const coreSection = container.querySelector(".writing-form-section") as HTMLElement | null;
      const advancedFieldset = container.querySelector(
        "fieldset.writing-advanced-fieldset",
      ) as HTMLFieldSetElement | null;
      expect(coreSection).not.toBeNull();
      expect(coreSection).toBeVisible();
      expect(advancedFieldset).not.toBeNull();
      expect(advancedFieldset).toBeVisible();
      expect(within(coreSection!).getByLabelText(en.scopedPassMode)).toBeInTheDocument();
      expect(
        within(advancedFieldset!).getByLabelText(en.scopedVerificationMode),
      ).toBeInTheDocument();
    } finally {
      meta.remove();
    }
  });

  it("12. PASS_WITH_DIAGNOSTICS Summary & Mobile .writing-section-grid Cascade: surfaces diagnostic_findings in .writing-report-summary and orders @media (max-width: 760px) 1fr rule after 2-col base", async () => {
    const user = userEvent.setup();
    const meta = document.createElement("meta");
    meta.name = "research-hub-csrf-token";
    meta.content = "guardrail-csrf-token";
    document.head.appendChild(meta);

    try {
      vi.stubGlobal(
        "fetch",
        vi.fn(async () =>
          jsonResponse({
            ok: true,
            operation: "state",
            report: {
              status: "PASS_WITH_DIAGNOSTICS",
              summary: "Passed with minor diagnostic suggestions.",
              diagnostic_findings: ["Tighten claim scope in Section 3"],
            },
            exit_code: 0,
            adapter_sha256: "c".repeat(64),
            semantic_acceptance: "not_performed",
          }),
        ),
      );

      const { container } = render(
        <ManuscriptTools
          detail={guardrailDetail}
          writingCapability={{ status: "available", message: "Verified adapter" }}
          t={translator("en")}
          onSaved={async () => {}}
        />,
      );

      await user.click(screen.getByRole("button", { name: en.runWritingCheck }));
      await screen.findByText("Passed with minor diagnostic suggestions.");

      const summary = container.querySelector(".writing-report-summary") as HTMLElement | null;
      expect(summary).not.toBeNull();
      expect(summary).toBeVisible();
      expect(summary!.textContent).toContain("Tighten claim scope in Section 3");

      const rawDetails = container.querySelector(
        "details.writing-raw-report",
      ) as HTMLDetailsElement | null;
      expect(rawDetails).not.toBeNull();
      expect(rawDetails!.open).toBe(false);
      const rawPre = rawDetails!.querySelector("pre");
      expect(rawPre).not.toBeNull();
      expect(rawPre!.textContent).toContain('"status": "PASS_WITH_DIAGNOSTICS"');
    } finally {
      meta.remove();
    }

    const stylesCss = RAW_CSS_MODULES["./styles.css"];
    expect(typeof stylesCss).toBe("string");
    const styleEl = document.createElement("style");
    styleEl.textContent = stylesCss;
    document.head.append(styleEl);
    try {
      const rules = Array.from(styleEl.sheet?.cssRules ?? []);
      const baseTwoColIndices: number[] = [];
      const mobileOneColIndices: number[] = [];

      rules.forEach((rule, index) => {
        if (rule.type === CSSRule.STYLE_RULE) {
          const styleRule = rule as CSSStyleRule;
          const selectors = styleRule.selectorText.split(",").map((s) => s.trim());
          if (
            selectors.includes(".writing-section-grid") &&
            styleRule.style.gridTemplateColumns.includes("repeat(2")
          ) {
            baseTwoColIndices.push(index);
          }
        } else if (rule.type === CSSRule.MEDIA_RULE) {
          const mediaRule = rule as CSSMediaRule;
          if (!mediaRule.conditionText.includes("max-width: 760px")) return;
          for (const inner of Array.from(mediaRule.cssRules)) {
            if (inner.type !== CSSRule.STYLE_RULE) continue;
            const styleRule = inner as CSSStyleRule;
            const selectors = styleRule.selectorText.split(",").map((s) => s.trim());
            if (selectors.includes(".writing-section-grid")) {
              expect(styleRule.style.gridTemplateColumns).toBe("1fr");
              mobileOneColIndices.push(index);
            }
          }
        }
      });

      expect(baseTwoColIndices.length).toBeGreaterThan(0);
      expect(mobileOneColIndices.length).toBeGreaterThan(0);
      const lastBaseIndex = Math.max(...baseTwoColIndices);
      expect(mobileOneColIndices.every((idx) => idx > lastBaseIndex)).toBe(true);
    } finally {
      styleEl.remove();
    }
  });

  it("13. Docked Inspector Pinboard Recovery: shows full .inspector-paper-card and Open in Reader when focusedSourceId differs from Split Reader visible paper", async () => {
    const user = userEvent.setup();
    vi.stubGlobal("matchMedia", (query: string) => ({
      matches: query.includes("1320"),
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    }));
    stubGuardrailFetch();
    window.history.replaceState({}, "", "#literature");

    const { container } = render(<App />);
    await screen.findAllByText(sampleSources[0].data.title as string);

    // Open docked Inspector rail
    await user.click(screen.getByRole("button", { name: en.inspectorOpenBtn }));
    const dockedInspector = container.querySelector("aside.inspector-rail.is-docked") as HTMLElement | null;
    expect(dockedInspector).not.toBeNull();
    expect(dockedInspector!.querySelector(".inspector-reader-sync")).not.toBeNull();
    expect(dockedInspector!.querySelector(".inspector-paper-card")).toBeNull();

    // Pin src-1 while it is active in Split Reader
    await user.click(
      within(dockedInspector!).getByRole("button", {
        name: new RegExp(en.inspectorPin, "i"),
      }),
    );

    // Filter Literature so src-1 is filtered out and src-2 becomes Split Reader's visible paper
    const searchInput = screen.getByPlaceholderText(en.catalogSearchHint);
    await user.type(searchInput, "Basin Governance");

    // Select pinned src-1 from Inspector Pinboard
    await user.click(
      within(dockedInspector!).getByRole("tab", { name: new RegExp(en.inspectorTabPinboard, "i") }),
    );
    const pinSelectBtn = dockedInspector!.querySelector(
      ".inspector-pin-select",
    ) as HTMLButtonElement | null;
    expect(pinSelectBtn).not.toBeNull();
    expect(pinSelectBtn!.textContent).toContain(sampleSources[0].data.title as string);
    await user.click(pinSelectBtn!);

    // Docked Inspector must now render readerPaneActive={false}: full .inspector-paper-card + Open in Reader for src-1
    expect(dockedInspector!.querySelector(".inspector-reader-sync")).toBeNull();
    const paperCard = dockedInspector!.querySelector(".inspector-paper-card") as HTMLElement | null;
    expect(paperCard).not.toBeNull();
    expect(paperCard).toBeVisible();
    expect(paperCard!.textContent).toContain(sampleSources[0].data.title as string);
    expect(
      within(paperCard!).getByRole("button", { name: new RegExp(en.inspectorOpenReader, "i") }),
    ).toBeVisible();
  });
});
