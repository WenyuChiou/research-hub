import { useEffect, useRef, useSyncExternalStore } from "react";
import { ApiError, api, segment } from "./api";
import { buildBibtexExport } from "./AgentHandoffModal";
import {
  buildApaBibliography,
  buildCiteKeyMap,
  buildCslJsonExport,
  buildRisExport,
} from "./citations";
import {
  applySourceCurations,
  buildLiteratureSummaryStats,
  latestScreeningMap,
  readingScopeTone,
  sourceCategory,
  type ScopeTone,
} from "./LiteratureLibrary";
import type { Page, ProjectDetail, ResearchRecord } from "./types";

export interface WebMcpAnnotations {
  title?: string;
  readOnlyHint: boolean;
  destructiveHint: boolean;
  idempotentHint: boolean;
  openWorldHint: boolean;
}

export interface WebMcpTextContent {
  type: "text";
  text: string;
}

export interface WebMcpCallResult {
  content: WebMcpTextContent[];
  structuredContent: Record<string, unknown>;
}

export interface WebMcpToolDefinition {
  name: string;
  description: string;
  inputSchema: Record<string, unknown>;
  annotations: WebMcpAnnotations;
  execute: (args: Record<string, unknown>) => Promise<WebMcpCallResult>;
}

export interface WebMcpModelContext {
  registerTool?: (
    tool: WebMcpToolDefinition,
    options?: { signal?: AbortSignal },
  ) => void;
  unregisterTool?: (name: string) => void;
  provideContext?: (context: { tools: WebMcpToolDefinition[] }) => void;
  clearContext?: () => void;
}

export interface WebMcpAvailability {
  available: boolean;
  mode: "registerTool" | "provideContext" | "unavailable";
  api: WebMcpModelContext | null;
}

export interface WebMcpFilterRequest {
  mode?: "split" | "table" | "matrix" | "timeline";
  category?: string;
  year?: string;
  scope?: ScopeTone;
  organization?: "all" | "included" | "excluded" | "unscreened";
}

export interface WebMcpBindings {
  detail: ProjectDetail | null;
  page: Page;
  selectedSourceId: string | null;
  navigate: (page: Page, focusId?: string) => void;
  onFilterLiteratureUi: (req: WebMcpFilterRequest) => void;
  onSelectPaper: (sourceId: string, archived: boolean) => void;
  onMutated: (message: string) => Promise<void>;
}

export interface WebMcpBridgeStatus {
  attempted: boolean;
  apiDetected: boolean;
  mode: "registerTool" | "provideContext" | "unavailable";
  registeredCount: number;
  failedCount: number;
}

const DEFAULT_BRIDGE_STATUS: WebMcpBridgeStatus = {
  attempted: false,
  apiDetected: false,
  mode: "unavailable",
  registeredCount: 0,
  failedCount: 0,
};

let currentBridgeStatus: WebMcpBridgeStatus = DEFAULT_BRIDGE_STATUS;
const statusListeners = new Set<() => void>();

function publishBridgeStatus(next: WebMcpBridgeStatus): void {
  currentBridgeStatus = next;
  for (const listener of statusListeners) listener();
}

export function useWebMcpBridgeStatus(): WebMcpBridgeStatus {
  return useSyncExternalStore(
    (listener) => {
      statusListeners.add(listener);
      return () => statusListeners.delete(listener);
    },
    () => currentBridgeStatus,
    () => currentBridgeStatus,
  );
}
const MAX_WEBMCP_BATCH = 20;
const VALID_VIEW_MODES = new Set(["split", "table", "matrix", "timeline"]);
const VALID_SCOPES = new Set(["", "full", "abstract", "metadata", "unknown"]);
const VALID_ORGS = new Set(["all", "included", "excluded", "unscreened"]);
const VALID_LIST_ORGS = new Set(["all", "included", "excluded", "unscreened", "archived"]);
const VALID_EXPORT_FORMATS = new Set(["bibtex", "ris", "csl-json", "apa"]);

export function detectWebMcpAvailability(
  nav: unknown = typeof navigator !== "undefined" ? navigator : null,
  doc: unknown = typeof document !== "undefined" ? document : null,
): WebMcpAvailability {
  const candidates = [doc, nav];
  for (const host of candidates) {
    if (!host || typeof host !== "object") continue;
    const mc = (host as { modelContext?: unknown }).modelContext;
    if (!mc || typeof mc !== "object") continue;
    const ctx = mc as WebMcpModelContext;
    if (typeof ctx.registerTool === "function") {
      return { available: true, mode: "registerTool", api: ctx };
    }
    if (typeof ctx.provideContext === "function") {
      return { available: true, mode: "provideContext", api: ctx };
    }
  }
  return { available: false, mode: "unavailable", api: null };
}

function asString(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function sanitizeWebLocator(raw: unknown): { locator: string; has_local_locator: boolean } {
  const trimmed = asString(raw);
  if (!trimmed) return { locator: "", has_local_locator: false };
  if (/^https?:\/\//i.test(trimmed)) {
    return { locator: trimmed, has_local_locator: false };
  }
  return { locator: "", has_local_locator: true };
}

function wrapWebMcpResult(payload: Record<string, unknown>): WebMcpCallResult {
  return {
    content: [{ type: "text", text: JSON.stringify(payload) }],
    structuredContent: payload,
  };
}

function compactRecordSummary(
  record: ResearchRecord,
  screening: ResearchRecord | undefined,
): Record<string, unknown> {
  const rawSummary = typeof record.data.summary === "string" ? record.data.summary.trim() : "";
  const summaryExcerpt =
    rawSummary.length > 240 ? `${rawSummary.slice(0, 237)}...` : rawSummary;
  const { locator, has_local_locator } = sanitizeWebLocator(record.data.locator);
  return {
    id: record.id,
    title: String(record.data.title ?? record.id),
    authors: record.data.authors ?? [],
    year: record.data.year ?? null,
    venue: record.data.venue ?? "",
    category: sourceCategory(record),
    doi: record.data.doi ?? "",
    locator,
    has_local_locator,
    reading_scope: record.data.reading_scope ?? "unknown",
    scope_tone: readingScopeTone(record),
    screening_decision:
      typeof screening?.data.decision === "string" ? screening.data.decision : "unscreened",
    screening_rationale:
      typeof screening?.data.rationale === "string" ? screening.data.rationale : "",
    archived: record.data.archived === true,
    tags: Array.isArray(record.data.tags) ? record.data.tags : [],
    summary_excerpt: summaryExcerpt,
  };
}

function makeTool(
  spec: Omit<WebMcpToolDefinition, "execute">,
  handler: (args: Record<string, unknown>) => Promise<Record<string, unknown>>,
): WebMcpToolDefinition {
  return {
    ...spec,
    execute: async (args) => wrapWebMcpResult(await handler(args ?? {})),
  };
}

export function buildWebMcpTools(
  getBindings: () => WebMcpBindings,
): WebMcpToolDefinition[] {
  return [
    makeTool(
      {
        name: "research_hub_get_overview",
        description:
          "Inspect the currently open Research Hub project overview, revision hash, active page, source statistics, and stage gates.",
        inputSchema: {
          type: "object",
          properties: {},
          additionalProperties: false,
        },
        annotations: {
          title: "Get Research Hub Project Overview",
          readOnlyHint: true,
          destructiveHint: false,
          idempotentHint: true,
          openWorldHint: false,
        },
      },
      async () => {
        const bindings = getBindings();
        if (!bindings.detail) {
          return {
            ok: false,
            code: "no_project",
            error: "No active research project loaded.",
            page: bindings.page,
          };
        }
        const detail = bindings.detail;
        const allSources = applySourceCurations(
          detail.records.filter((r) => r.kind === "source"),
          detail.records.filter((r) => r.kind === "source_curation"),
        );
        const activeSources = allSources.filter((r) => r.data.archived !== true);
        const screenings = detail.records.filter((r) => r.kind === "screening");
        const stats = buildLiteratureSummaryStats(activeSources, screenings);
        return {
          ok: true,
          project: {
            id: detail.project.id,
            title: detail.project.title,
            archetype: detail.project.archetype,
            goal: detail.project.goal,
          },
          revision: detail.revision ?? null,
          page: bindings.page,
          selected_source_id: bindings.selectedSourceId,
          counts: {
            total: stats.total,
            archived: allSources.length - activeSources.length,
            categorized: stats.categorized,
            included: stats.included,
            excluded: stats.excluded,
            awaiting: stats.awaiting,
            with_summary: stats.withSummary,
          },
          stage_gates: detail.stage_gates ?? null,
          stale_impact: detail.stale_impact ?? null,
          warnings: detail.warnings ?? [],
        };
      },
    ),
    makeTool(
      {
        name: "research_hub_list_literature",
        description:
          "List curated sources in the open Research Hub project with screening decision, reading scope, and category filters.",
        inputSchema: {
          type: "object",
          properties: {
            organization: {
              type: "string",
              enum: ["all", "included", "excluded", "unscreened", "archived"],
            },
            category: { type: "string" },
            year: { type: "string" },
            query: { type: "string" },
            limit: { type: "integer", minimum: 1, maximum: 100 },
            offset: { type: "integer", minimum: 0 },
          },
          additionalProperties: false,
        },
        annotations: {
          title: "List Curated Literature",
          readOnlyHint: true,
          destructiveHint: false,
          idempotentHint: true,
          openWorldHint: false,
        },
      },
      async (args) => {
        const bindings = getBindings();
        if (!bindings.detail) {
          return { ok: false, code: "no_project", error: "No active research project loaded." };
        }
        const detail = bindings.detail;
        const org = asString(args.organization) || "all";
        if (!VALID_LIST_ORGS.has(org)) {
          return { ok: false, code: "invalid_request", error: `Unsupported organization: ${org}` };
        }
        const categoryFilter = asString(args.category);
        const yearFilter = asString(args.year);
        const queryFilter = asString(args.query).toLowerCase();
        const rawLimit = typeof args.limit === "number" ? Math.trunc(args.limit) : 50;
        const limit = Math.max(1, Math.min(100, rawLimit));
        const rawOffset = typeof args.offset === "number" ? Math.trunc(args.offset) : 0;
        const offset = Math.max(0, rawOffset);

        const allSources = applySourceCurations(
          detail.records.filter((r) => r.kind === "source"),
          detail.records.filter((r) => r.kind === "source_curation"),
        );
        const latest = latestScreeningMap(detail.records.filter((r) => r.kind === "screening"));

        const matched = allSources.filter((record) => {
          const isArchived = record.data.archived === true;
          if (org === "archived") {
            if (!isArchived) return false;
          } else {
            if (isArchived) return false;
            const decision = latest.get(record.id)?.data.decision;
            if (org === "included" && decision !== "include") return false;
            if (org === "excluded" && decision !== "exclude") return false;
            if (org === "unscreened" && (decision === "include" || decision === "exclude")) {
              return false;
            }
          }
          if (categoryFilter) {
            const cat = sourceCategory(record);
            if (categoryFilter === "__unclassified__") {
              if (cat) return false;
            } else if (cat !== categoryFilter) {
              return false;
            }
          }
          if (yearFilter && String(record.data.year ?? "").trim() !== yearFilter) {
            return false;
          }
          if (queryFilter) {
            const safeUrl = sanitizeWebLocator(record.data.locator).locator;
            const haystack = [
              record.id,
              record.data.title,
              record.data.venue,
              record.data.doi,
              safeUrl,
              Array.isArray(record.data.authors) ? record.data.authors.join(" ") : record.data.authors,
            ]
              .map((v) => String(v ?? "").toLowerCase())
              .join(" ");
            if (!haystack.includes(queryFilter)) return false;
          }
          return true;
        });

        const pageItems = matched.slice(offset, offset + limit);
        return {
          ok: true,
          project_id: detail.project.id,
          revision: detail.revision ?? null,
          total_matched: matched.length,
          offset,
          limit,
          untrusted_content_hint: true,
          items: pageItems.map((r) => compactRecordSummary(r, latest.get(r.id))),
        };
      },
    ),
    makeTool(
      {
        name: "research_hub_get_evidence_flow",
        description:
          "Inspect PRISMA evidence funnel counts, category/year distributions, stage gates, and missing-evidence blind spots.",
        inputSchema: {
          type: "object",
          properties: {},
          additionalProperties: false,
        },
        annotations: {
          title: "Inspect Evidence Funnel and Blind Spots",
          readOnlyHint: true,
          destructiveHint: false,
          idempotentHint: true,
          openWorldHint: false,
        },
      },
      async () => {
        const bindings = getBindings();
        if (!bindings.detail) {
          return { ok: false, code: "no_project", error: "No active research project loaded." };
        }
        const detail = bindings.detail;
        const activeSources = applySourceCurations(
          detail.records.filter((r) => r.kind === "source"),
          detail.records.filter((r) => r.kind === "source_curation"),
        ).filter((r) => r.data.archived !== true);
        const screenings = detail.records.filter((r) => r.kind === "screening");
        const latest = latestScreeningMap(screenings);
        const stats = buildLiteratureSummaryStats(activeSources, screenings);

        let fullText = 0;
        let abstractOnly = 0;
        let metadataOrUnknown = 0;
        let includedWithoutFullText = 0;
        let missingSummaryIncluded = 0;
        const yearCounts = new Map<string, number>();

        for (const src of activeSources) {
          const tone = readingScopeTone(src);
          if (tone === "full") fullText++;
          else if (tone === "abstract") abstractOnly++;
          else metadataOrUnknown++;

          const decision = latest.get(src.id)?.data.decision;
          if (decision === "include") {
            if (tone !== "full") includedWithoutFullText++;
            if (!asString(src.data.summary)) missingSummaryIncluded++;
          }
          const y = String(src.data.year ?? "").trim() || "Unknown";
          yearCounts.set(y, (yearCounts.get(y) ?? 0) + 1);
        }

        const claims = detail.records.filter((r) => r.kind === "claim").length;
        const analyses = detail.records.filter((r) => r.kind === "analysis").length;
        const outlines = detail.records.filter((r) => r.kind === "outline").length;

        return {
          ok: true,
          project_id: detail.project.id,
          revision: detail.revision ?? null,
          funnel: {
            total: stats.total,
            screened: stats.included + stats.excluded,
            included: stats.included,
            excluded: stats.excluded,
            awaiting_triage: stats.awaiting,
            full_text: fullText,
            abstract_only: abstractOnly,
            metadata_or_unknown: metadataOrUnknown,
            claims,
            analyses,
            outlines,
            artifacts: detail.artifacts.length,
          },
          blind_spots: {
            unclassified_sources: stats.total - stats.categorized,
            awaiting_screening: stats.awaiting,
            included_without_full_text: includedWithoutFullText,
            included_without_summary: missingSummaryIncluded,
          },
          categories: stats.groups,
          years: [...yearCounts.entries()].map(([year, count]) => ({ year, count })),
          stage_gates: detail.stage_gates ?? null,
          stale_impact: detail.stale_impact ?? null,
        };
      },
    ),
    makeTool(
      {
        name: "research_hub_export_bibliography",
        description:
          "Export formatted bibliography from the open Research Hub project in BibTeX, RIS, CSL-JSON, or APA format.",
        inputSchema: {
          type: "object",
          properties: {
            format: {
              type: "string",
              enum: ["bibtex", "ris", "csl-json", "apa"],
            },
            scope: {
              type: "string",
              enum: ["included", "all", "selected"],
            },
            source_ids: {
              type: "array",
              items: { type: "string" },
              maxItems: 100,
            },
          },
          required: ["format"],
          additionalProperties: false,
        },
        annotations: {
          title: "Export Project Bibliography",
          readOnlyHint: true,
          destructiveHint: false,
          idempotentHint: true,
          openWorldHint: false,
        },
      },
      async (args) => {
        const bindings = getBindings();
        if (!bindings.detail) {
          return { ok: false, code: "no_project", error: "No active research project loaded." };
        }
        const format = asString(args.format);
        if (!VALID_EXPORT_FORMATS.has(format)) {
          return {
            ok: false,
            code: "invalid_request",
            error: "Unsupported format; use bibtex, ris, csl-json, or apa.",
          };
        }
        const detail = bindings.detail;
        const activeSources = applySourceCurations(
          detail.records.filter((r) => r.kind === "source"),
          detail.records.filter((r) => r.kind === "source_curation"),
        ).filter((r) => r.data.archived !== true);
        const latest = latestScreeningMap(detail.records.filter((r) => r.kind === "screening"));

        const scope = asString(args.scope) || "included";
        const explicitIds = Array.isArray(args.source_ids)
          ? new Set(args.source_ids.map((v) => String(v).trim()).filter(Boolean))
          : null;

        let target = activeSources;
        if (explicitIds && explicitIds.size > 0) {
          target = activeSources.filter((r) => explicitIds.has(r.id));
        } else if (scope === "selected") {
          if (!bindings.selectedSourceId) {
            return {
              ok: false,
              code: "no_selection",
              error: "No paper is currently selected.",
            };
          }
          target = activeSources.filter((r) => r.id === bindings.selectedSourceId);
        } else if (scope === "included") {
          target = activeSources.filter((r) => latest.get(r.id)?.data.decision === "include");
        }

        const keyMap = buildCiteKeyMap(activeSources);
        let content = "";
        if (format === "bibtex") content = buildBibtexExport(target, keyMap);
        else if (format === "ris") content = buildRisExport(target);
        else if (format === "csl-json") content = buildCslJsonExport(target, keyMap);
        else content = buildApaBibliography(target);

        return {
          ok: true,
          project_id: detail.project.id,
          format,
          count: target.length,
          untrusted_content_hint: true,
          content,
        };
      },
    ),
    makeTool(
      {
        name: "research_hub_filter_literature_ui",
        description:
          "Switch Research Hub Literature view mode (split, table, matrix, timeline) and filter controls in the workstation UI.",
        inputSchema: {
          type: "object",
          properties: {
            mode: { type: "string", enum: ["split", "table", "matrix", "timeline"] },
            category: { type: "string" },
            year: { type: "string" },
            scope: { type: "string", enum: ["", "full", "abstract", "metadata", "unknown"] },
            organization: {
              type: "string",
              enum: ["all", "included", "excluded", "unscreened"],
            },
          },
          additionalProperties: false,
        },
        annotations: {
          title: "Filter Literature Workstation View",
          readOnlyHint: false,
          destructiveHint: false,
          idempotentHint: true,
          openWorldHint: false,
        },
      },
      async (args) => {
        const bindings = getBindings();
        if (!bindings.detail) {
          return { ok: false, code: "no_project", error: "No active research project loaded." };
        }
        const modeRaw = asString(args.mode) || "split";
        if (!VALID_VIEW_MODES.has(modeRaw)) {
          return { ok: false, code: "invalid_request", error: `Unsupported mode: ${modeRaw}` };
        }
        const scopeRaw = typeof args.scope === "string" ? args.scope.trim() : "";
        if (!VALID_SCOPES.has(scopeRaw)) {
          return { ok: false, code: "invalid_request", error: `Unsupported scope: ${scopeRaw}` };
        }
        const orgRaw = asString(args.organization) || "all";
        if (!VALID_ORGS.has(orgRaw)) {
          return {
            ok: false,
            code: "invalid_request",
            error: `Unsupported organization: ${orgRaw}`,
          };
        }
        const req: WebMcpFilterRequest = {
          mode: modeRaw as WebMcpFilterRequest["mode"],
          category: typeof args.category === "string" ? args.category.trim() : "",
          year: typeof args.year === "string" ? args.year.trim() : "",
          ...(scopeRaw ? { scope: scopeRaw as ScopeTone } : {}),
          organization: orgRaw as WebMcpFilterRequest["organization"],
        };
        bindings.onFilterLiteratureUi(req);
        return { ok: true, applied: req };
      },
    ),
    makeTool(
      {
        name: "research_hub_select_paper",
        description:
          "Focus a specific source record by source_id inside the Research Hub reader and right-hand Inspector Rail.",
        inputSchema: {
          type: "object",
          properties: {
            source_id: { type: "string", minLength: 1 },
          },
          required: ["source_id"],
          additionalProperties: false,
        },
        annotations: {
          title: "Select Source in Reader",
          readOnlyHint: false,
          destructiveHint: false,
          idempotentHint: true,
          openWorldHint: false,
        },
      },
      async (args) => {
        const bindings = getBindings();
        if (!bindings.detail) {
          return { ok: false, code: "no_project", error: "No active research project loaded." };
        }
        const detail = bindings.detail;
        const sourceId = asString(args.source_id);
        if (!sourceId) {
          return { ok: false, code: "invalid_request", error: "source_id is required." };
        }
        const curated = applySourceCurations(
          detail.records.filter((r) => r.kind === "source"),
          detail.records.filter((r) => r.kind === "source_curation"),
        );
        const target = curated.find((r) => r.id === sourceId);
        if (!target) {
          return {
            ok: false,
            code: "not_found",
            error: `Source not found in project: ${sourceId}`,
          };
        }
        const archived = target.data.archived === true;
        bindings.onSelectPaper(target.id, archived);
        return {
          ok: true,
          selected: {
            id: target.id,
            title: String(target.data.title ?? target.id),
            archived,
          },
        };
      },
    ),
    makeTool(
      {
        name: "research_hub_curate_papers",
        description:
          "Atomically update curation metadata (category, year, venue, relevance, summary, tags, doi, archived) for 1 to 20 sources with optimistic concurrency.",
        inputSchema: {
          type: "object",
          properties: {
            items: {
              type: "array",
              minItems: 1,
              maxItems: MAX_WEBMCP_BATCH,
              items: {
                type: "object",
                properties: {
                  source_id: { type: "string", minLength: 1 },
                  category: { type: "string" },
                  year: { type: ["integer", "string"] },
                  venue: { type: "string" },
                  relevance: { type: "string", enum: ["high", "medium", "low"] },
                  summary: { type: "string" },
                  tags: { type: "array", items: { type: "string" } },
                  doi: { type: "string" },
                  archived: { type: "boolean" },
                },
                required: ["source_id"],
              },
            },
            expected_revision: { type: "string" },
          },
          required: ["items"],
          additionalProperties: false,
        },
        annotations: {
          title: "Batch Curate Literature Metadata",
          readOnlyHint: false,
          destructiveHint: false,
          idempotentHint: false,
          openWorldHint: false,
        },
      },
      async (args) => {
        const bindings = getBindings();
        if (!bindings.detail) {
          return { ok: false, code: "no_project", error: "No active research project loaded." };
        }
        const detail = bindings.detail;
        const items = args.items;
        if (!Array.isArray(items) || items.length < 1 || items.length > MAX_WEBMCP_BATCH) {
          return {
            ok: false,
            code: "invalid_request",
            error: `items must be a non-empty array of 1..${MAX_WEBMCP_BATCH} curation objects.`,
          };
        }
        for (let idx = 0; idx < items.length; idx++) {
          const item = items[idx] as Record<string, unknown> | null;
          if (!item || typeof item !== "object" || !asString(item.source_id)) {
            return {
              ok: false,
              code: "invalid_request",
              error: `items[${idx}].source_id is required.`,
            };
          }
        }
        const expectedRevision = asString(args.expected_revision) || detail.revision || "";
        const payload: Record<string, unknown> = { items };
        if (expectedRevision) payload.expected_revision = expectedRevision;
        let result: { ok: boolean; revision?: string; count?: number };
        try {
          result = await api<{ ok: boolean; revision?: string; count?: number }>(
            `/projects/${segment(detail.project.id)}/curate-batch`,
            payload,
          );
        } catch (err) {
          if (err instanceof ApiError) {
            return { ok: false, code: err.code, error: err.message, status: err.status };
          }
          return {
            ok: false,
            code: "request_failed",
            error: err instanceof Error ? err.message : String(err ?? "curate-batch failed"),
          };
        }
        let ui_refresh_failed = false;
        try {
          await bindings.onMutated(`WebMCP curated ${items.length} source(s)`);
        } catch {
          ui_refresh_failed = true;
        }
        return {
          ok: true,
          project_id: detail.project.id,
          count: result.count ?? items.length,
          revision: result.revision ?? null,
          ...(ui_refresh_failed ? { ui_refresh_failed: true } : {}),
        };
      },
    ),
    makeTool(
      {
        name: "research_hub_screen_papers",
        description:
          "Atomically record include/exclude screening decisions with rationales for 1 to 20 sources with optimistic concurrency.",
        inputSchema: {
          type: "object",
          properties: {
            items: {
              type: "array",
              minItems: 1,
              maxItems: MAX_WEBMCP_BATCH,
              items: {
                type: "object",
                properties: {
                  source_id: { type: "string", minLength: 1 },
                  decision: { type: "string", enum: ["include", "exclude"] },
                  rationale: { type: "string", minLength: 1 },
                },
                required: ["source_id", "decision", "rationale"],
              },
            },
            expected_revision: { type: "string" },
          },
          required: ["items"],
          additionalProperties: false,
        },
        annotations: {
          title: "Batch Screen Literature Decisions",
          readOnlyHint: false,
          destructiveHint: false,
          idempotentHint: false,
          openWorldHint: false,
        },
      },
      async (args) => {
        const bindings = getBindings();
        if (!bindings.detail) {
          return { ok: false, code: "no_project", error: "No active research project loaded." };
        }
        const detail = bindings.detail;
        const items = args.items;
        if (!Array.isArray(items) || items.length < 1 || items.length > MAX_WEBMCP_BATCH) {
          return {
            ok: false,
            code: "invalid_request",
            error: `items must be a non-empty array of 1..${MAX_WEBMCP_BATCH} screening objects.`,
          };
        }
        for (let idx = 0; idx < items.length; idx++) {
          const item = items[idx] as Record<string, unknown> | null;
          if (!item || typeof item !== "object" || !asString(item.source_id)) {
            return {
              ok: false,
              code: "invalid_request",
              error: `items[${idx}].source_id is required.`,
            };
          }
          const decision = asString(item.decision);
          if (decision !== "include" && decision !== "exclude") {
            return {
              ok: false,
              code: "invalid_request",
              error: `items[${idx}].decision must be 'include' or 'exclude'.`,
            };
          }
          if (!asString(item.rationale)) {
            return {
              ok: false,
              code: "invalid_request",
              error: `items[${idx}].rationale must be non-empty.`,
            };
          }
        }
        const expectedRevision = asString(args.expected_revision) || detail.revision || "";
        const payload: Record<string, unknown> = { items };
        if (expectedRevision) payload.expected_revision = expectedRevision;
        let result: { ok: boolean; revision?: string; count?: number };
        try {
          result = await api<{ ok: boolean; revision?: string; count?: number }>(
            `/projects/${segment(detail.project.id)}/screen-batch`,
            payload,
          );
        } catch (err) {
          if (err instanceof ApiError) {
            return { ok: false, code: err.code, error: err.message, status: err.status };
          }
          return {
            ok: false,
            code: "request_failed",
            error: err instanceof Error ? err.message : String(err ?? "screen-batch failed"),
          };
        }
        let ui_refresh_failed = false;
        try {
          await bindings.onMutated(`WebMCP screened ${items.length} source(s)`);
        } catch {
          ui_refresh_failed = true;
        }
        return {
          ok: true,
          project_id: detail.project.id,
          count: result.count ?? items.length,
          revision: result.revision ?? null,
          ...(ui_refresh_failed ? { ui_refresh_failed: true } : {}),
        };
      },
    ),
  ];
}

export function useWebMcpBridge(bindings: WebMcpBindings): void {
  const bindingsRef = useRef<WebMcpBindings>(bindings);
  bindingsRef.current = bindings;

  useEffect(() => {
    const detected = detectWebMcpAvailability();
    if (!detected.available || !detected.api) {
      publishBridgeStatus({
        attempted: true,
        apiDetected: false,
        mode: "unavailable",
        registeredCount: 0,
        failedCount: 0,
      });
      return () => publishBridgeStatus(DEFAULT_BRIDGE_STATUS);
    }

    const ctx = detected.api;
    const tools = buildWebMcpTools(() => bindingsRef.current);

    if (detected.mode === "registerTool" && typeof ctx.registerTool === "function") {
      const controller =
        typeof AbortController !== "undefined" ? new AbortController() : null;
      const registeredNames: string[] = [];
      let failedCount = 0;
      for (const tool of tools) {
        try {
          if (controller) {
            ctx.registerTool(tool, { signal: controller.signal });
          } else {
            ctx.registerTool(tool);
          }
          registeredNames.push(tool.name);
        } catch {
          failedCount++;
        }
      }
      publishBridgeStatus({
        attempted: true,
        apiDetected: true,
        mode: "registerTool",
        registeredCount: registeredNames.length,
        failedCount,
      });
      return () => {
        controller?.abort();
        if (typeof ctx.unregisterTool === "function") {
          for (const name of registeredNames) {
            try {
              ctx.unregisterTool(name);
            } catch {
              // Ignore teardown cleanup errors when modelContext tears down.
            }
          }
        }
        publishBridgeStatus(DEFAULT_BRIDGE_STATUS);
      };
    }

    if (detected.mode === "provideContext" && typeof ctx.provideContext === "function") {
      try {
        ctx.provideContext({ tools });
        publishBridgeStatus({
          attempted: true,
          apiDetected: true,
          mode: "provideContext",
          registeredCount: tools.length,
          failedCount: 0,
        });
      } catch {
        publishBridgeStatus({
          attempted: true,
          apiDetected: true,
          mode: "provideContext",
          registeredCount: 0,
          failedCount: tools.length,
        });
        return () => publishBridgeStatus(DEFAULT_BRIDGE_STATUS);
      }
      return () => {
        if (typeof ctx.clearContext === "function") {
          try {
            ctx.clearContext();
          } catch {
            // Ignore teardown cleanup errors.
          }
        }
        publishBridgeStatus(DEFAULT_BRIDGE_STATUS);
      };
    }
    return undefined;
  }, []);
}
