import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import { readinessCategoryLabel, translator } from "./i18n";
import { LiteratureLibrary } from "./LiteratureLibrary";
import { ProjectPages } from "./Pages";
import settingsCss from "./settings.css?raw";
import syncHooksCss from "./syncHooks.css?raw";
import type { ProjectDetail, ResearchRecord, Workspace } from "./types";
import { KeyboardShortcutsModal, WorkstationInspectorRail } from "./WorkstationInspectorRail";

const jsonResponse = (data: unknown, status = 200) =>
  new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });

const minimalWorkspace: Workspace = {
  ok: true,
  projects: [],
  capabilities: {
    codex: { status: "unavailable", message: "off" },
    writing: { status: "unavailable", message: "off" },
    approval: { status: "available", message: "local" },
  },
  protection_scope: "local",
};

const baseDetail: ProjectDetail = {
  ok: true,
  project: {
    id: "p1",
    title: "Hydrology P1 Gate Demo",
    archetype: "empirical",
    goal: "Test P1 gates and stale propagation.",
  },
  artifacts: [
    {
      id: "art-data",
      path: "data/series.csv",
      role: "analysis",
      sha256: "a".repeat(64),
      registered_at: "2026-12-03T10:00:00Z",
      current: false,
    },
  ],
  records: [
    {
      id: "src-1",
      kind: "source",
      data: {
        title: "Rainfall Calibration Study",
        locator: "https://example.org/rain",
        reading_scope: "metadata-only",
        tags: ["#hydrology", "#calibration"],
      },
    },
    {
      id: "clm-1",
      kind: "claim",
      data: {
        text: "Model reduces error by 12%.",
        source_ids: ["src-1"],
        uncertainty: "Metadata-only receipt",
        verification_status: "unverified",
      },
    },
  ],
  tasks: [],
  actions: [],
  manuscript: { project: { id: "p1" } },
  workflow: null,
  decision_preview: {
    project_id: "p1",
    readiness_level: "scaffold_ready",
  },
  stage_gates: {
    project_id: "p1",
    stage1_coverage: {
      status: "incomplete",
      blockers: ["screening-or-evidence-review-incomplete"],
      advisory: [],
      counts: { sources: 1, included: 0, excluded: 0, unreviewed: 1 },
      body_completeness_counts: { confirmed: 0, pending: 0, incomplete: 0, unassessed: 1 },
    },
    claim_grounding: {
      status: "block",
      total_claims: 1,
      checked_claims: 1,
      violations: [
        {
          code: "claim_exceeds_source_receipt",
          claim_id: "clm-1",
          message: "Claim clm-1 claims full-text support, exceeding metadata receipt.",
        },
      ],
      advisory: [],
    },
    direction_review: { exists: false, valid: null, eligible_for_design: null },
    design_brief: {
      exists: true,
      status: "reviewed",
      approved: true,
      ready_for_downstream: true,
      ready_for_confirmatory: false,
      blocking_reasons: [],
    },
    research_plan: {
      exists: false,
      valid: false,
      ready_for_execution_gate: false,
      blocking_reasons: [],
      blocking_unknowns: [],
      blocked_conditions: [],
    },
    blocking_reasons: ["claim_exceeds_source_receipt"],
  },
  stale_impact: {
    dependency_count: 1,
    has_stale: true,
    stale_count: 2,
    stale_nodes: [
      {
        kind: "artifact",
        id: "art-data",
        status: "stale_needs_review",
        direct: true,
        triggers: ["artifact_modified_or_missing"],
      },
      {
        kind: "claim",
        id: "clm-1",
        status: "stale_needs_review",
        direct: false,
        triggers: ["claim_source"],
      },
    ],
    stale_artifact_ids: ["art-data"],
    stale_claim_ids: ["clm-1"],
    stale_figure_ids: [],
    stale_manuscript_ids: [],
    dependencies_digest: "d".repeat(64),
  },
  warnings: [],
};

describe("v1.8.0 P1 UI gates, lineage, and distilled library", () => {
  beforeEach(() => {
    document.head.innerHTML = "";
    const meta = document.createElement("meta");
    meta.name = "research-hub-csrf-token";
    meta.content = "p1-csrf";
    document.head.appendChild(meta);
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("surfaces stale banner on overview, grounding mismatch on evidence, and dependencies on design", async () => {
    const tEn = translator("en");
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/dependencies") && (!init?.method || init.method === "GET")) {
        return jsonResponse({
          ok: true,
          project_id: "p1",
          dependencies: [
            {
              id: "dep-1",
              project_id: "p1",
              upstream_kind: "artifact",
              upstream_id: "art-data",
              downstream_kind: "figure",
              downstream_id: "fig-1",
              relation: "renders",
              created_at: "2026-12-03T10:00:00Z",
            },
          ],
          stale_impact: baseDetail.stale_impact,
        });
      }
      if (url.endsWith("/dependencies") && init?.method === "POST") {
        return jsonResponse({ ok: true, dependencies: [], stale_impact: baseDetail.stale_impact });
      }
      return jsonResponse({ ok: true });
    });
    vi.stubGlobal("fetch", fetchMock);

    const onSaved = vi.fn(async () => {});
    const { rerender } = render(
      <ProjectPages
        detail={baseDetail}
        workspace={minimalWorkspace}
        page="overview"
        locale="en"
        t={tEn}
        onSaved={onSaved}
        navigate={vi.fn()}
      />,
    );

    expect(screen.getByText(new RegExp(tEn("staleBannerTitle")))).toBeInTheDocument();

    rerender(
      <ProjectPages
        detail={baseDetail}
        workspace={minimalWorkspace}
        page="evidence"
        locale="en"
        t={tEn}
        onSaved={onSaved}
        navigate={vi.fn()}
      />,
    );
    expect(screen.getByText(tEn("claimGroundingMismatch"))).toBeInTheDocument();
    expect(screen.getAllByText(tEn("staleNeedsReview")).length).toBeGreaterThanOrEqual(1);

    rerender(
      <ProjectPages
        detail={baseDetail}
        workspace={minimalWorkspace}
        page="design"
        locale="en"
        t={tEn}
        onSaved={onSaved}
        navigate={vi.fn()}
      />,
    );

    expect(screen.getByText(tEn("stageGatesTitle"))).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByText("figure:fig-1")).toBeInTheDocument();
    });
    await userEvent.click(screen.getByRole("button", { name: tEn("dependenciesRemove") }));
    await waitFor(() => {
      expect(onSaved).toHaveBeenCalledWith(tEn("dependenciesRemoved"));
    });
  });

  it("localizes stage_gates and lineage readiness categories cleanly in en and zh-TW", () => {
    const tEn = translator("en");
    const tZh = translator("zh-TW");
    expect(readinessCategoryLabel("stage_gates", tEn)).toBe("Stage 1–3 gates");
    expect(readinessCategoryLabel("lineage", tEn)).toBe("Artifact lineage");
    expect(readinessCategoryLabel("stage_gates", tZh)).toBe("階段 1–3 閘門");
    expect(readinessCategoryLabel("lineage", tZh)).toBe("產物相依譜系");
  });

  it("keeps tag filtering working while stripping rainbow tag walls from split list rows", async () => {
    const tEn = translator("en");
    const sources: ResearchRecord[] = [
      {
        id: "s1",
        kind: "source",
        data: {
          title: "Distilled Paper One",
          locator: "https://example.org/1",
          reading_scope: "full-text",
          tags: ["#hydrology", "#abm"],
        },
      },
      {
        id: "s2",
        kind: "source",
        data: {
          title: "Distilled Paper Two",
          locator: "https://example.org/2",
          reading_scope: "abstract-only",
          tags: ["#calibration"],
        },
      },
    ];
    render(
      <LiteratureLibrary
        sources={sources}
        screenings={[]}
        curations={[]}
        t={tEn}
        onScreen={vi.fn()}
        onPrepare={vi.fn()}
      />,
    );

    const table = screen.getByRole("table");
    expect(within(table).queryByText("#hydrology")).toBeNull();
    const tagGroup = screen.getByRole("group", { name: tEn("catalogFilterByTag") });
    await userEvent.click(within(tagGroup).getByRole("button", { name: /#hydrology/i }));
    expect(within(table).getAllByRole("button")).toHaveLength(1);
  });

  it("renders Undermind [AuthorYY] cite-key chips and switches cleanly into Timeline view", async () => {
    const tEn = translator("en");
    const sources: ResearchRecord[] = [
      {
        id: "s1",
        kind: "source",
        data: {
          title: "Full-Text Hydrological Coupling",
          authors: "Lin, Wei-Ting",
          year: "2025",
          locator: "https://example.org/lin25",
          reading_scope: "full-text",
        },
      },
      {
        id: "s2",
        kind: "source",
        data: {
          title: "Abstract Screening Baseline",
          authors: "Patel, Aria",
          year: "2024",
          locator: "https://example.org/pat24",
          reading_scope: "abstract-only",
        },
      },
    ];
    render(
      <LiteratureLibrary
        sources={sources}
        screenings={[]}
        curations={[]}
        t={tEn}
        onScreen={vi.fn()}
        onPrepare={vi.fn()}
      />,
    );

    expect(screen.getAllByText("Lin25").length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText("Pat24").length).toBeGreaterThanOrEqual(1);

    await userEvent.click(screen.getByRole("button", { name: tEn("catalogViewTimeline") }));
    expect(screen.getByText(tEn("catalogTimelineTitle"))).toBeInTheDocument();
    const col2024 = screen.getByRole("region", { name: "2024" });
    await userEvent.click(within(col2024).getByRole("button", { name: /Pat24/i }));
    expect(screen.getByRole("heading", { name: "Abstract Screening Baseline", level: 3 })).toBeInTheDocument();
  });

  it("keeps Timeline view active on click when inspectorDockedOpen=true and steps selection without resetting filters", async () => {
    const tEn = translator("en");
    const sources: ResearchRecord[] = [
      {
        id: "src-a",
        kind: "source",
        data: {
          title: "River Runoff Methods",
          authors: ["Patel, Asha"],
          year: "2024",
          category: "methodology",
          reading_scope: "full-text",
        },
      },
      {
        id: "src-b",
        kind: "source",
        data: {
          title: "Watershed Method Comparison",
          authors: ["Chen, Bo"],
          year: "2024",
          category: "methodology",
          reading_scope: "abstract-only",
        },
      },
      {
        id: "src-c",
        kind: "source",
        data: {
          title: "Urban Flood Case",
          authors: ["Kim, Ji"],
          year: "2023",
          category: "empirical",
          reading_scope: "metadata-only",
        },
      },
    ];
    const onSelectedSourceChange = vi.fn();

    render(
      <LiteratureLibrary
        sources={sources}
        screenings={[]}
        curations={[]}
        t={tEn}
        onScreen={vi.fn()}
        onPrepare={vi.fn()}
        inspectorDockedOpen
        onSelectedSourceChange={onSelectedSourceChange}
      />,
    );

    const catGroup = screen.getByRole("group", { name: tEn("catalogCategories") });
    const methodBtn = within(catGroup).getByRole("button", { name: /Method/i });
    await userEvent.click(methodBtn);
    expect(methodBtn).toHaveAttribute("aria-pressed", "true");

    fireEvent(
      window,
      new CustomEvent("research-hub:step-literature", { detail: { delta: 1 } }),
    );
    await waitFor(() => {
      expect(onSelectedSourceChange).toHaveBeenCalledWith("src-b");
    });
    expect(methodBtn).toHaveAttribute("aria-pressed", "true");

    await userEvent.click(screen.getByRole("button", { name: tEn("catalogViewTimeline") }));
    const col2024 = screen.getByRole("region", { name: "2024" });
    await userEvent.click(within(col2024).getByRole("button", { name: /River Runoff Methods/i }));
    expect(screen.getByText(tEn("catalogTimelineTitle"))).toBeInTheDocument();
    expect(onSelectedSourceChange).toHaveBeenLastCalledWith("src-a");
  });

  it("renders docked and modal WorkstationInspectorRail with Focus, Pinboard, Pulse, and Escape handling", async () => {
    const tEn = translator("en");
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    const onQuickScreen = vi.fn().mockResolvedValue(undefined);
    const onNavigate = vi.fn();
    const onSelectSource = vi.fn();
    const onClose = vi.fn();

    const richDetail: ProjectDetail = {
      ...baseDetail,
      records: [
        ...baseDetail.records,
        {
          id: "src-2",
          kind: "source",
          data: {
            title: "Basin Gauge Transferability",
            authors: ["Lin, Wei"],
            year: "2025",
            category: "empirical",
            reading_scope: "full-text",
          },
        },
        {
          id: "scr-2",
          kind: "screening",
          data: { source_id: "src-2", decision: "include", rationale: "Core study" },
        },
      ],
    };

    const { rerender } = render(
      <WorkstationInspectorRail
        open
        docked
        projectId="p1"
        detail={richDetail}
        focusedSourceId="src-1"
        onSelectSource={onSelectSource}
        pinnedSourceIds={["src-1", "src-2"]}
        onTogglePin={vi.fn()}
        onClearPins={vi.fn()}
        onQuickScreen={onQuickScreen}
        onOpenInReader={vi.fn()}
        onNavigate={onNavigate}
        onClose={onClose}
        locale="en"
        t={tEn}
      />,
    );

    expect(screen.queryByRole("dialog")).toBeNull();
    const rail = screen.getByRole("complementary", { name: tEn("inspectorAria") });
    await userEvent.click(within(rail).getByRole("button", { name: /Include/i }));
    expect(onQuickScreen).toHaveBeenCalledWith("src-1", "include", "Inspector quick triage: include");

    const screenedDetail: ProjectDetail = {
      ...richDetail,
      records: [
        ...richDetail.records,
        {
          id: "scr-1",
          kind: "screening",
          data: { source_id: "src-1", decision: "include", rationale: "Included" },
        },
      ],
    };
    rerender(
      <WorkstationInspectorRail
        open
        docked
        projectId="p1"
        detail={screenedDetail}
        focusedSourceId="src-1"
        onSelectSource={onSelectSource}
        pinnedSourceIds={["src-1", "src-2"]}
        onTogglePin={vi.fn()}
        onClearPins={vi.fn()}
        onQuickScreen={onQuickScreen}
        onOpenInReader={vi.fn()}
        onNavigate={onNavigate}
        onClose={onClose}
        locale="en"
        t={tEn}
      />,
    );
    await userEvent.click(within(rail).getByRole("button", { name: /Reset/i }));
    expect(onQuickScreen).toHaveBeenCalledWith("src-1", "unscreened", "Inspector triage reset");

    await userEvent.click(within(rail).getByRole("button", { name: /Model reduces error by 12%/i }));
    expect(onNavigate).toHaveBeenCalledWith("evidence", "record-clm-1");

    await userEvent.click(within(rail).getByRole("tab", { name: /Pinboard/i }));
    await userEvent.click(within(rail).getByRole("button", { name: tEn("inspectorCopyMultiKey") }));
    expect(writeText).toHaveBeenCalledWith(expect.stringMatching(/^\[@.+; @.+\]$/));

    await userEvent.click(within(rail).getByRole("tab", { name: /Pulse/i }));
    await userEvent.click(within(rail).getByRole("button", { name: /Basin Gauge Transferability/i }));
    expect(onSelectSource).toHaveBeenCalledWith("src-2");

    rerender(
      <WorkstationInspectorRail
        open
        docked={false}
        projectId="p1"
        detail={richDetail}
        focusedSourceId="src-1"
        onSelectSource={onSelectSource}
        pinnedSourceIds={[]}
        onTogglePin={vi.fn()}
        onClearPins={vi.fn()}
        onQuickScreen={onQuickScreen}
        onOpenInReader={vi.fn()}
        onNavigate={onNavigate}
        onClose={onClose}
        locale="en"
        t={tEn}
      />,
    );
    expect(screen.getByRole("dialog")).toHaveAttribute("aria-modal", "true");
    await userEvent.keyboard("{Escape}");
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("supports keyboard triage shortcuts, ignores typing in inputs, and supports 5s exclude Undo", async () => {
    const tEn = translator("en");
    const postedBodies: Record<string, unknown>[] = [];
    const detailWithProject: ProjectDetail = {
      ...baseDetail,
      project: { ...baseDetail.project },
    };
    const ws: Workspace = {
      ...minimalWorkspace,
      projects: [detailWithProject.project],
    };

    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        if (init?.method === "POST" && url.includes("/records") && typeof init.body === "string") {
          postedBodies.push(JSON.parse(init.body) as Record<string, unknown>);
          return jsonResponse({ ok: true });
        }
        return jsonResponse(url.endsWith("/workspace") ? ws : detailWithProject);
      }),
    );

    window.history.replaceState({}, "", "#literature");
    render(<App />);
    await screen.findByRole("button", { name: tEn("inspectorOpenBtn") });
    expect(screen.queryByRole("button", { name: /AI Assistant/i })).toBeNull();

    const searchInput = await screen.findByLabelText(tEn("catalogSearch"));
    await userEvent.click(searchInput);
    await userEvent.type(searchInput, "x]");
    expect(postedBodies).toHaveLength(0);
    expect(screen.queryByRole("dialog")).toBeNull();

    // Filtering down to zero visible rows makes quick-screen hotkeys safe no-ops
    searchInput.blur();
    fireEvent.keyDown(document.body, { key: "x" });
    expect(postedBodies).toHaveLength(0);

    await userEvent.click(searchInput);
    await userEvent.clear(searchInput);
    searchInput.blur();
    fireEvent.keyDown(document.body, { key: "?" });
    expect(await screen.findByRole("dialog", { name: tEn("shortcutsTitle") })).toBeInTheDocument();
    await userEvent.keyboard("{Escape}");
    await waitFor(() => {
      expect(screen.queryByRole("dialog", { name: tEn("shortcutsTitle") })).toBeNull();
    });

    fireEvent.keyDown(document.body, { key: "]" });
    expect(await screen.findByRole("dialog", { name: tEn("inspectorTitle") })).toBeInTheDocument();

    fireEvent.keyDown(document.body, { key: "]" });
    await waitFor(() => {
      expect(screen.queryByRole("dialog", { name: tEn("inspectorTitle") })).toBeNull();
    });
    const railToggle = screen.getByRole("button", { name: tEn("inspectorOpenBtn") });
    expect(railToggle).toHaveAttribute("aria-pressed", "false");

    fireEvent.keyDown(document.body, { key: "x" });
    await waitFor(() => {
      expect(postedBodies.some((b) => (b.data as Record<string, unknown>)?.decision === "exclude")).toBe(true);
    });
    const undoBtn = await screen.findByRole("button", { name: tEn("triageUndo") });
    await userEvent.click(undoBtn);
    await waitFor(() => {
      expect(postedBodies.some((b) => (b.data as Record<string, unknown>)?.decision === "unscreened")).toBe(true);
    });
  });

  it("enforces zero-truncation CSS rules on settings navigation and sync badges", () => {
    expect(settingsCss).toMatch(/\.settings-nav-label\s*\{[^}]*white-space:\s*normal/s);
    expect(settingsCss).not.toMatch(/\.settings-nav-label\s*\{[^}]*text-overflow:\s*ellipsis/s);
    expect(syncHooksCss).toMatch(/\.sync-card-top\s*\{[^}]*flex-wrap:\s*wrap/s);
    render(<KeyboardShortcutsModal open onClose={vi.fn()} t={translator("en")} />);
    expect(screen.getByRole("dialog", { name: translator("en")("shortcutsTitle") })).toBeInTheDocument();
  });
});
