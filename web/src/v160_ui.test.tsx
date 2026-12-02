import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AgentHandoffModal } from "./AgentHandoffModal";
import { ApiError, apiAllowingSyncReceipt } from "./api";
import { buildBibtexExport } from "./AgentHandoffModal";
import {
  buildCiteKeyMap,
  buildCslJsonExport,
  makeCiteKey,
  resolveReadingScope,
} from "./citations";
import { DeliveryCard } from "./Delivery";
import {
  apiErrorCodeHint,
  en,
  impactReasonLabel,
  impactSectionLabel,
  paperAuthorityLabel,
  projectWarningLabel,
  translator,
  zhTW,
} from "./i18n";
import { readingScopeTone } from "./LiteratureLibrary";
import { ManuscriptTools } from "./ManuscriptTools";
import { SyncHooksPanel } from "./SyncHooksBar";
import { TaskCard } from "./Tasks";
import type {
  DeliveryAction,
  ProjectDetail,
  ResearchRecord,
  Task,
  Workspace,
} from "./types";
import { ResearchStageStepper } from "./VisualInsights";

const sha = "a".repeat(64);
const jsonResponse = (data: unknown, status = 200) =>
  new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });

function ensureCsrfMeta() {
  let meta = document.querySelector<HTMLMetaElement>(
    'meta[name="research-hub-csrf-token"]',
  );
  if (!meta) {
    meta = document.createElement("meta");
    meta.name = "research-hub-csrf-token";
    document.head.appendChild(meta);
  }
  meta.content = "v160-csrf-token";
}

describe("v1.6.0 UI fixes & features", () => {
  beforeEach(() => {
    ensureCsrfMeta();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  describe("1. P1-4 Stage 4 False-Green Fix (VisualInsights)", () => {
    const baseSource: ResearchRecord = {
      id: "src-1",
      kind: "source",
      data: { title: "Paper 1", reading_scope: "full-text", year: "2024" },
    };
    const completedAction: DeliveryAction = {
      id: "act-1",
      kind: "delivery_bundle",
      status: "completed",
      action_hash: sha,
      packet: {},
    };

    it("never marks Stage 4 ok/100%/Ready when authorityStale is true despite completedDeliveries", () => {
      const { container } = render(
        <ResearchStageStepper
          sources={[baseSource]}
          screenings={[]}
          claims={[]}
          artifacts={[
            {
              id: "art-ms",
              role: "main_manuscript",
              path: "manuscript.md",
              sha256: sha,
              current: true,
            },
          ]}
          warnings={["Manuscript authority needs review: alignment is stale"]}
          actions={[completedAction]}
          locale="en"
          onNavigate={vi.fn()}
        />,
      );

      const stage4Btn = screen.getByRole("button", { name: /4\. Manuscript/ });
      expect(stage4Btn).toHaveClass("is-active");
      expect(stage4Btn).not.toHaveClass("is-ok");
      expect(within(stage4Btn).getByText("Stale after delivery")).toBeVisible();
      expect(within(stage4Btn).getByText("60%")).toBeVisible();
      expect(within(stage4Btn).queryByText("Ready")).not.toBeInTheDocument();
      expect(container.querySelectorAll(".vr-stage-step.is-active").length).toBeGreaterThan(0);
    });

    it("marks Stage 4 active/25% when manuscript artifact is stale and no active manuscript remains", () => {
      render(
        <ResearchStageStepper
          sources={[baseSource]}
          screenings={[]}
          claims={[]}
          artifacts={[
            {
              id: "art-ms",
              role: "main_manuscript",
              path: "manuscript.md",
              sha256: sha,
              current: false,
            },
          ]}
          warnings={[]}
          actions={[completedAction]}
          locale="zh-TW"
          onNavigate={vi.fn()}
        />,
      );

      const stage4Btn = screen.getByRole("button", { name: /4\. 文稿交付/ });
      expect(stage4Btn).toHaveClass("is-active");
      expect(within(stage4Btn).getByText("交付後已有變更")).toBeVisible();
      expect(within(stage4Btn).getByText("25%")).toBeVisible();
    });

    it("flags completed draft/revise/review tasks with stale freshness and outdated packet.tasks references", () => {
      const staleDraft: Task = {
        id: "t-draft",
        operation: "draft",
        mode: "handoff",
        status: "completed",
        action_hash: sha,
        freshness: {
          status: "stale",
          reasons: [],
          input_references: [],
          output_references: [],
        },
      };
      const outdatedDelivery: DeliveryAction = {
        id: "act-old",
        kind: "delivery_bundle",
        status: "completed",
        action_hash: sha,
        packet: { tasks: [{ id: "t-outline", action_hash: "old-hash" }] },
      };
      const outlineCurrent: Task = {
        id: "t-outline",
        operation: "outline",
        mode: "handoff",
        status: "completed",
        action_hash: "new-hash",
      };

      const { rerender } = render(
        <ResearchStageStepper
          sources={[baseSource]}
          screenings={[]}
          claims={[]}
          tasks={[staleDraft]}
          actions={[]}
          locale="en"
          onNavigate={vi.fn()}
        />,
      );

      let stage4Btn = screen.getByRole("button", { name: /4\. Manuscript/ });
      expect(stage4Btn).toHaveClass("is-active");
      expect(within(stage4Btn).getByText("Needs review")).toBeVisible();

      rerender(
        <ResearchStageStepper
          sources={[baseSource]}
          screenings={[]}
          claims={[]}
          tasks={[outlineCurrent]}
          actions={[outdatedDelivery]}
          locale="en"
          onNavigate={vi.fn()}
        />,
      );

      stage4Btn = screen.getByRole("button", { name: /4\. Manuscript/ });
      expect(stage4Btn).toHaveClass("is-active");
      expect(within(stage4Btn).getByText("Stale after delivery")).toBeVisible();
      expect(within(stage4Btn).queryByText("Ready")).not.toBeInTheDocument();

      // Superseded historical stale task no longer blocks Stage 4 once a newer current writing task + fresh delivery exists.
      const oldStaleDraft: Task = {
        ...staleDraft,
        id: "t-draft-old",
        updated_at: "2026-12-01T00:00:00Z",
      };
      const newCurrentRevise: Task = {
        id: "t-revise-new",
        operation: "revise",
        mode: "handoff",
        status: "completed",
        action_hash: "rev-hash",
        updated_at: "2026-12-01T01:00:00Z",
        freshness: {
          status: "current",
          reasons: [],
          input_references: [],
          output_references: [],
        },
      };
      const freshDelivery: DeliveryAction = {
        id: "act-fresh",
        kind: "delivery_bundle",
        status: "completed",
        action_hash: "rev-hash",
        updated_at: "2026-12-01T02:00:00Z",
        packet: { tasks: [{ id: "t-revise-new", action_hash: "rev-hash" }] },
      };

      rerender(
        <ResearchStageStepper
          sources={[baseSource]}
          screenings={[]}
          claims={[]}
          tasks={[oldStaleDraft, newCurrentRevise]}
          actions={[outdatedDelivery, freshDelivery]}
          locale="en"
          onNavigate={vi.fn()}
        />,
      );

      stage4Btn = screen.getByRole("button", { name: /4\. Manuscript/ });
      expect(stage4Btn).toHaveClass("is-ok");
      expect(within(stage4Btn).getByText("Ready")).toBeVisible();
      expect(within(stage4Btn).getByText("100%")).toBeVisible();
    });
  });

  describe("2. P1-4 Manuscript Rebind, regression Option & Impact Localization", () => {
    const baseDetail: ProjectDetail = {
      ok: true,
      project: {
        id: "proj-ms",
        title: "Manuscript Project",
        archetype: "empirical",
        goal: "Test rebind",
      },
      artifacts: [],
      records: [],
      tasks: [],
      actions: [],
      manuscript: { project: { id: "proj-ms" } },
      paper_authority: {
        status: "active",
        scope: "project",
        path: ".research/projects/proj-ms/.paper",
      },
      workflow: null,
      warnings: ["Manuscript authority needs review: Manuscript alignment is stale"],
    };

    it("surfaces paper_authority, highlights Rebind when stale, displays rebind_summary, supports regression audit, and localizes impact", async () => {
      const user = userEvent.setup();
      const onSaved = vi.fn().mockResolvedValue(undefined);
      const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
        if (url.endsWith("/rebind")) {
          return jsonResponse({
            ok: true,
            path: ".research/projects/proj-ms/manuscript_state.json",
            state: baseDetail.manuscript,
            rebind_summary: {
              updated_artifacts: 2,
              preserved_sections: ["Methods", "Results"],
            },
          });
        }
        if (url.endsWith("/audit")) {
          const parsed = JSON.parse(String(init?.body));
          return jsonResponse({
            ok: true,
            operation: parsed.operation,
            report: { passed: true },
            exit_code: 0,
            adapter_sha256: sha,
            semantic_acceptance: "not_performed",
          });
        }
        if (url.endsWith("/impact")) {
          return jsonResponse({
            ok: true,
            impacts: [
              {
                source: "data/results.csv",
                affected: ["Methods", "Results", "Reviewer response"],
                reason:
                  "Registered bytes changed or file is unavailable; human review required",
              },
            ],
            stale_tasks: [],
            automatic_semantic_sync: false,
          });
        }
        return jsonResponse({ ok: true });
      });
      vi.stubGlobal("fetch", fetchMock);

      const tZh = translator("zh-TW");
      render(
        <ManuscriptTools
          detail={baseDetail}
          t={tZh}
          onSaved={onSaved}
        />,
      );

      expect(screen.getByText(tZh("paperAuthorityProject"))).toBeVisible();
      expect(screen.getByText(".research/projects/proj-ms/.paper")).toBeVisible();
      expect(screen.getByText(tZh("writingAuthorityRebindHint"))).toBeVisible();

      const rebindBtn = screen.getByRole("button", {
        name: tZh("rebindManuscript"),
      });
      expect(rebindBtn).toHaveClass("primary");
      await user.click(rebindBtn);

      await waitFor(() =>
        expect(onSaved).toHaveBeenCalledWith(tZh("manuscriptRebound")),
      );
      expect(screen.getByText(tZh("rebindSummaryTitle"))).toBeVisible();
      expect(screen.getByText("updated_artifacts")).toBeVisible();

      await user.selectOptions(
        screen.getByLabelText(new RegExp(`^${tZh("writingCheck")}`)),
        "regression",
      );
      await user.click(
        screen.getByRole("button", { name: tZh("runWritingCheck") }),
      );
      await waitFor(() =>
        expect(onSaved).toHaveBeenCalledWith(tZh("auditUpdated")),
      );
      const auditCall = fetchMock.mock.calls.find(([url]) =>
        url.endsWith("/audit"),
      );
      expect(JSON.parse(String(auditCall?.[1]?.body))).toEqual({
        operation: "regression",
      });

      await user.click(
        screen.getByRole("button", { name: tZh("inspectImpact") }),
      );
      await waitFor(() =>
        expect(screen.getByText(/研究方法, 研究結果, 審查回覆/)).toBeVisible(),
      );
      expect(
        screen.getByText(tZh("impactReasonBytesChanged")),
      ).toBeVisible();
    });
  });

  describe("3. P1-4 Candidate Preview, Baseline Diff, DOCX Disclaimer & Delivery Recovery", () => {
    it("displays task.result.prose cleanly, fetches /preview keyed on id+action_hash, renders diff & docx disclaimer, and degrades gracefully", async () => {
      const user = userEvent.setup();
      const tEn = translator("en");
      const task1: Task = {
        id: "task-prev-1",
        operation: "revise",
        mode: "handoff",
        status: "awaiting_human",
        action_hash: "h".repeat(64),
        result: {
          prose: "Revised Section 2 introduces the boundary condition.",
          artifacts: [{ path: "manuscript.docx", sha256: sha }],
        },
      };

      const fetchMock = vi
        .fn()
        .mockResolvedValueOnce(
          jsonResponse({
            ok: true,
            task_id: "task-prev-1",
            action_hash: "h".repeat(64),
            prose: "Revised Section 2 introduces the boundary condition.",
            candidates: [
              {
                path: "drafts/methods.md",
                status: "verified",
                kind: "text",
                baseline_path: "manuscript/methods.md",
                unified_diff: "--- a/methods.md\n+++ b/methods.md\n@@ -1 +1 @@\n-old\n+new",
                content: "# Methods\nUpdated body text.",
              },
              {
                path: "manuscript.docx",
                status: "hash_mismatch",
                kind: "docx_structure",
                has_tracked_changes: true,
                has_comments: true,
                content: "[H1] Introduction\nParagraph 1",
              },
            ],
          }),
        )
        .mockRejectedValueOnce(new Error("preview missing"));
      vi.stubGlobal("fetch", fetchMock);

      const { rerender } = render(
        <TaskCard
          task={task1}
          t={tEn}
          approvalMessage="CLI"
          onSaved={vi.fn().mockResolvedValue(undefined)}
        />,
      );

      expect(
        screen.getByText("Revised Section 2 introduces the boundary condition."),
      ).toBeVisible();

      await user.click(
        screen.getByRole("button", { name: tEn("previewCandidates") }),
      );
      expect(await screen.findByText("drafts/methods.md")).toBeVisible();
      expect(screen.getByText(tEn("candidateVerificationVerified"))).toBeVisible();
      expect(screen.getByText("manuscript/methods.md")).toBeVisible();
      expect(screen.getByText(/\+new/)).toBeVisible();
      expect(screen.getByText(/Updated body text\./)).toBeVisible();
      expect(screen.getByText(tEn("docxPreviewDisclaimer"))).toBeVisible();
      expect(screen.getByText(tEn("docxTrackedChanges"))).toBeVisible();
      expect(screen.getByText(tEn("docxComments"))).toBeVisible();
      expect(screen.getByText(tEn("candidateVerificationMismatch"))).toBeVisible();

      // Changing action_hash invalidates old preview and degrades gracefully if /preview fails
      rerender(
        <TaskCard
          task={{ ...task1, action_hash: "b".repeat(64) }}
          t={tEn}
          approvalMessage="CLI"
          onSaved={vi.fn().mockResolvedValue(undefined)}
        />,
      );
      expect(screen.queryByText(tEn("docxPreviewDisclaimer"))).not.toBeInTheDocument();

      await user.click(
        screen.getByRole("button", { name: tEn("previewCandidates") }),
      );
      expect(await screen.findByText(tEn("previewUnavailable"))).toBeVisible();
    });

    it("renders prior_rejected_actions badge and recovery actions on pending_external_action", async () => {
      const user = userEvent.setup();
      const tEn = translator("en");
      const onSaved = vi.fn().mockResolvedValue(undefined);
      const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) =>
        jsonResponse({ ok: true, action: {} }),
      );
      vi.stubGlobal("fetch", fetchMock);

      const pendingAction: DeliveryAction = {
        id: "act-rec-1",
        kind: "delivery_bundle",
        status: "pending_external_action",
        action_hash: sha,
        packet: {},
        prior_rejected_actions: [
          {
            action_id: "act-old-0",
            status: "declined",
            rationale: "Need revised figure caption.",
          },
        ],
      };

      render(
        <DeliveryCard action={pendingAction} t={tEn} onSaved={onSaved} />,
      );

      expect(screen.getByText(/Prior rejected attempts \(1\)/)).toBeVisible();
      await user.click(screen.getByText(tEn("priorRejectedActionsBadge")));
      expect(screen.getByText("act-old-0")).toBeVisible();
      await user.click(screen.getByRole("button", { name: tEn("recoverInspect") }));
      await user.click(screen.getByRole("button", { name: tEn("recoverRetry") }));
      await user.click(screen.getByRole("button", { name: tEn("recoverAbandon") }));

      expect(fetchMock).toHaveBeenCalledTimes(3);
      expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/actions/act-rec-1/recover");
      expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toEqual({
        resolution: "inspect",
      });
      expect(JSON.parse(String(fetchMock.mock.calls[1][1]?.body))).toEqual({
        resolution: "retry",
      });
      expect(JSON.parse(String(fetchMock.mock.calls[2][1]?.body))).toEqual({
        resolution: "abandon",
      });
    });
  });

  describe("4. P1-6 Sync Partial Failure Receipt, failed_items & Selection Retention", () => {
    const sources: ResearchRecord[] = [
      {
        id: "s1",
        kind: "source",
        data: { title: "Paper One", doi: "10.1000/1", reading_scope: "full-text" },
      },
      {
        id: "s2",
        kind: "source",
        data: { title: "Paper Two", doi: "10.1000/2", reading_scope: "abstract" },
      },
      {
        id: "s3",
        kind: "source",
        data: { title: "Paper Three", doi: "10.1000/3", reading_scope: "metadata" },
      },
    ];
    const workspace: Workspace = {
      ok: true,
      projects: [{ id: "p1", title: "P1", archetype: "review", goal: "G" }],
      capabilities: {
        local_integrations: {
          version: 1,
          status: "available",
          zotero_configured: true,
          nlm_state_present: true,
        },
        codex: { status: "available", message: "ok" },
        writing: { status: "available", message: "ok" },
        approval: { status: "available", message: "ok" },
      },
      protection_scope: "test",
    };

    it("apiAllowingSyncReceipt returns partial_failure/failed HTTP 200 receipts without throwing, while throwing on errors", async () => {
      vi.stubGlobal(
        "fetch",
        vi
          .fn()
          .mockResolvedValueOnce(
            jsonResponse({
              ok: false,
              status: "partial_failure",
              created_count: 1,
              failed_count: 1,
              failed_items: [{ id: "s2", title: "P2", doi: "10.1/2", reason: "422" }],
            }),
          )
          .mockResolvedValueOnce(
            jsonResponse({ ok: false, status: "failed", failed_count: 1 }),
          )
          .mockResolvedValueOnce(
            jsonResponse({ ok: false, error: "Bad request", code: "invalid_request" }, 400),
          ),
      );

      const partial = await apiAllowingSyncReceipt<{ ok: boolean; status: string }>(
        "/projects/p1/integrations/zotero/sync",
        { dry_run: false },
      );
      expect(partial.ok).toBe(false);
      expect(partial.status).toBe("partial_failure");

      const failed = await apiAllowingSyncReceipt<{ ok: boolean; status: string }>(
        "/projects/p1/integrations/zotero/sync",
        { dry_run: false },
      );
      expect(failed.ok).toBe(false);
      expect(failed.status).toBe("failed");

      await expect(
        apiAllowingSyncReceipt("/projects/p1/integrations/zotero/sync", {}),
      ).rejects.toBeInstanceOf(ApiError);
    });

    it("renders all failed_items & failed_sources without truncation and retains prior receipts across selection changes", async () => {
      vi.stubGlobal(
        "fetch",
        vi
          .fn()
          // 1. NLM upload partial failure with 3 failed_sources
          .mockResolvedValueOnce(
            jsonResponse({
              ok: false,
              status: "partial_failure",
              notebook_id: "nb-1",
              notebook_name: "NB 1",
              notebook_url: "https://notebooklm.google.com/notebook/nb-1",
              uploaded_count: 1,
              skipped_duplicates: 0,
              failed_count: 3,
              failed_sources: [
                { source_id: "s1", title: "Fail Source 1", error: "Err 1" },
                { source_id: "s2", title: "Fail Source 2", error: "Err 2" },
                { source_id: "s3", title: "Fail Source 3", error: "Err 3" },
              ],
            }),
          )
          // 2. Zotero dry-run ready
          .mockResolvedValueOnce(
            jsonResponse({
              ok: true,
              status: "ready",
              dry_run: true,
              would_create: 2,
              duplicates: 0,
              destination_library: "user:1",
              plan_digest: "pd-1",
              source_revisions: { s1: "r1", s2: "r2" },
            }),
          )
          // 3. Zotero live write ok:false status:partial_failure with failed_items
          .mockResolvedValueOnce(
            jsonResponse({
              ok: false,
              status: "partial_failure",
              dry_run: false,
              created_count: 1,
              failed_count: 3,
              failed_items: [
                { id: "s1", title: "Zot Fail 1", doi: "10.1/z1", reason: "Invalid DOI" },
                { id: "s2", title: "Zot Fail 2", doi: "10.1/z2", reason: "Timeout" },
                { id: "s3", title: "Zot Fail 3", doi: "10.1/z3", reason: "Quota" },
              ],
            }),
          ),
      );

      const { rerender } = render(
        <SyncHooksPanel
          projectId="p1"
          projectTitle="P1"
          sources={sources}
          selectedIds={["s1", "s2"]}
          workspace={workspace}
          locale="en"
        />,
      );

      fireEvent.click(screen.getByRole("button", { name: /Upload to NotebookLM/ }));
      expect(await screen.findByText("Fail Source 3")).toBeVisible();
      expect(screen.getByText("Err 3")).toBeVisible();

      fireEvent.click(screen.getByRole("button", { name: "Preview Sync (Dry-run)" }));
      const confirmBtn = await screen.findByRole("button", {
        name: "Confirm Write to Zotero",
      });
      fireEvent.click(confirmBtn);

      expect(await screen.findByText("Zot Fail 3")).toBeVisible();
      expect(screen.getByText("10.1/z3")).toBeVisible();
      expect(screen.getByText("Quota")).toBeVisible();

      // Switch selection -> dry-run confirm button disappears, prior receipts retained with staleSelection badge!
      rerender(
        <SyncHooksPanel
          projectId="p1"
          projectTitle="P1"
          sources={sources}
          selectedIds={["s3"]}
          workspace={workspace}
          locale="en"
        />,
      );

      expect(
        screen.queryByRole("button", { name: "Confirm Write to Zotero" }),
      ).toBeNull();
      expect(screen.getAllByText("Prior receipt (selection changed)")).toHaveLength(2);
      expect(screen.getByText("Zot Fail 3")).toBeVisible();
      expect(screen.getByText("Fail Source 3")).toBeVisible();
    });
  });

  describe("5. P2 @citekey Stabilization & Reading-Scope Intersection", () => {
    it("resolves reading scope failing closed to narrower rank and normalizes fulltext", () => {
      expect(resolveReadingScope({ reading_scope: "fulltext" })).toBe("full-text");
      expect(
        resolveReadingScope({
          reading_scope: "full-text",
          reading_level: "abstract",
        }),
      ).toBe("abstract");
      expect(
        resolveReadingScope({
          reading_scope: "metadata-only",
          reading_level: "full-text",
        }),
      ).toBe("metadata-only");
      expect(resolveReadingScope({})).toBe("unknown");

      expect(
        readingScopeTone({
          id: "x",
          kind: "source",
          data: { reading_scope: "full-text", reading_level: "abstract" },
        }),
      ).toBe("abstract");
    });

    it("stabilizes citekeys for explicit keys, ASCII, CJK/Unicode, deterministic fallback, and project-wide _2 suffixes", async () => {
      const explicitRec: ResearchRecord = {
        id: "r-exp",
        kind: "source",
        data: { citekey: "customKey2025", authors: ["Park, J."], year: "2023", title: "Generative" },
      };
      expect(makeCiteKey(explicitRec)).toBe("customKey2025");

      const asciiRec1: ResearchRecord = {
        id: "r-a1",
        kind: "source",
        data: { authors: ["Park, Joon Sung"], year: "2023", title: "Generative Agents" },
      };
      const asciiRec2: ResearchRecord = {
        id: "r-a2",
        kind: "source",
        data: { authors: ["Park, Joon Sung"], year: "2023", title: "Generative Simulation" },
      };
      expect(makeCiteKey(asciiRec1)).toBe("park2023generative");

      const cjkRec: ResearchRecord = {
        id: "r-cjk",
        kind: "source",
        data: { authors: ["陳小明"], year: "2024", title: "流域治理研究" },
      };
      expect(makeCiteKey(cjkRec)).toBe("陳小明2024流域治理研究");

      const shortTitleRec: ResearchRecord = {
        id: "src-99ab",
        kind: "source",
        data: { authors: ["Lee, A."], year: "2024", title: "AI in Law" },
      };
      expect(makeCiteKey(shortTitleRec, 0)).toBe("lee2024refsrc99ab");
      expect(makeCiteKey(shortTitleRec, 5)).toBe("lee2024refsrc99ab");

      // Project-wide citeKeyMap keeps _2 stable when filtering to only the second colliding paper
      const projectMap = buildCiteKeyMap([asciiRec1, asciiRec2]);
      expect(projectMap.get("r-a1")).toBe("park2023generative");
      expect(projectMap.get("r-a2")).toBe("park2023generative_2");

      const bibSingle = buildBibtexExport([asciiRec2], projectMap);
      expect(bibSingle).toContain("@article{park2023generative_2,");

      const cslSingle = JSON.parse(buildCslJsonExport([asciiRec2], projectMap));
      expect(cslSingle[0].id).toBe("park2023generative_2");

      // AgentHandoffModal + SyncHooksPanel keep _2 when project-wide citeKeyMap is passed
      const capturedBlobs: string[] = [];
      const origCreateObjectURL = URL.createObjectURL;
      URL.createObjectURL = vi.fn((blob: Blob) => {
        void blob.text().then((txt) => capturedBlobs.push(txt));
        return "blob:mock";
      });
      URL.revokeObjectURL = vi.fn();
      try {
        const { unmount } = render(
          <SyncHooksPanel
            projectId="p1"
            sources={[asciiRec1, asciiRec2]}
            selectedIds={["r-a2"]}
            citeKeyMap={projectMap}
            locale="en"
          />,
        );
        fireEvent.click(screen.getByRole("button", { name: "Overleaf .bib" }));
        await waitFor(() => expect(capturedBlobs.length).toBe(1));
        expect(capturedBlobs[0]).toContain("@article{park2023generative_2,");
        unmount();
      } finally {
        URL.createObjectURL = origCreateObjectURL;
      }

      render(
        <AgentHandoffModal
          open
          initialScope="selected"
          selectedRecord={asciiRec2}
          filteredRecords={[asciiRec1, asciiRec2]}
          screenings={new Map()}
          citeKeyMap={projectMap}
          locale="en"
          t={translator("en")}
          onClose={vi.fn()}
        />,
      );
      expect(screen.getByRole("tab", { name: "Direct Local Export" })).toBeVisible();
    });
  });

  describe("6. Traditional Chinese Completeness & Helpers (i18n)", () => {
    it("translates exact backend warnings, paperAuthority, impact labels, and ApiError codes while keeping unknown warnings verbatim", () => {
      const tZh = translator("zh-TW");
      expect(
        projectWarningLabel(
          "Manuscript authority needs review: Manuscript alignment is stale. Review manuscript_state.json",
          tZh,
        ),
      ).toBe(zhTW.warningAuthorityAlignmentStale);
      expect(
        projectWarningLabel(
          "Manuscript authority needs review: adapter fingerprint changed",
          tZh,
        ),
      ).toBe("Manuscript authority needs review: adapter fingerprint changed");
      expect(
        projectWarningLabel("Source changed or unavailable: data/input.csv", tZh),
      ).toBe("來源已變更或無法讀取：data/input.csv");
      expect(
        projectWarningLabel(
          "[WARN] ambiguous .paper/ authority: both exist",
          tZh,
        ),
      ).toBe(zhTW.warningAmbiguousPaper);

      expect(paperAuthorityLabel({ scope: "root", status: "active" }, tZh)).toBe(
        zhTW.paperAuthorityRoot,
      );
      expect(paperAuthorityLabel({ status: "ambiguous" }, tZh)).toBe(
        zhTW.paperAuthorityAmbiguous,
      );
      expect(impactSectionLabel("Methods", tZh)).toBe("研究方法");
      expect(impactReasonLabel("Accepted input changed", tZh)).toBe(
        zhTW.impactReasonAcceptedInputChanged,
      );
      expect(apiErrorCodeHint("stale_preview", tZh)).toBe(
        zhTW.errorCodeStalePreview,
      );
      expect(apiErrorCodeHint("unknown_code", tZh)).toBeNull();

      // Every en key must exist and be non-empty in zhTW
      for (const key of Object.keys(en) as (keyof typeof en)[]) {
        expect(typeof zhTW[key]).toBe("string");
        expect(zhTW[key].trim().length).toBeGreaterThan(0);
      }
    });
  });
});
