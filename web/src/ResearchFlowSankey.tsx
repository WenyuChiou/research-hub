import { useMemo, useRef, useState } from "react";
import {
  asChartText,
  effectiveDecision,
  exportSvgElement,
  latestScreeningDecisionMap,
  localizedCategoryLabel,
  NEUTRAL_SERIES_COLOR,
  OKABE_ITO_PALETTE,
  recordCategoryKey,
  recordScopeTone,
} from "./chartHelpers";
import { buildCiteKeyMap, buildShortCiteKeyMap, formatShortCiteKey } from "./citations";
import { pickLocale } from "./i18n";
import type { ScopeTone } from "./LiteratureLibrary";
import type { Locale, Page, ResearchRecord } from "./types";

export interface SankeyNode {
  id: string;
  stage: number;
  label: string;
  count: number;
  color: string;
  x: number;
  y: number;
  width: number;
  height: number;
  filterCategory?: string;
  filterScope?: ScopeTone;
  filterOrganization?: "included" | "excluded" | "unscreened";
  targetPage?: Page;
}

export interface SankeyLink {
  id: string;
  sourceId: string;
  targetId: string;
  value: number;
  stageFrom: number;
  stageTo: number;
  color: string;
  path: string;
  sourceLabel: string;
  targetLabel: string;
}

export interface SankeyGraph {
  stages: string[];
  nodes: SankeyNode[];
  links: SankeyLink[];
  totalCount: number;
  outlineSectionCount: number;
}

export interface ComputeResearchSankeyInput {
  allSources: ResearchRecord[];
  screenings: ResearchRecord[];
  claims: ResearchRecord[];
  outlines: ResearchRecord[];
  locale?: Locale;
}

function claimSourceIds(claim: ResearchRecord): string[] {
  if (!Array.isArray(claim.data.source_ids)) return [];
  const seen = new Set<string>();
  const out: string[] = [];
  for (const raw of claim.data.source_ids) {
    const id = asChartText(raw).trim();
    if (id && !seen.has(id)) {
      seen.add(id);
      out.push(id);
    }
  }
  return out;
}

function computeOutlinedSourceIds(
  sources: ResearchRecord[],
  claims: ResearchRecord[],
  outlines: ResearchRecord[],
): Set<string> {
  const outlined = new Set<string>();
  if (outlines.length === 0) return outlined;
  const citeKeyMap = buildShortCiteKeyMap(sources);
  const fullCiteKeyMap = buildCiteKeyMap(sources);

  const combinedOutlineBlob = outlines
    .map((ol) =>
      [
        asChartText(ol.data.section),
        asChartText(ol.data.claim),
        asChartText(ol.data.evidence),
        asChartText(ol.data.bridge),
      ]
        .join(" ")
        .toLowerCase(),
    )
    .join("\n");

  const outlinedClaimIds = new Set<string>();
  for (const ol of outlines) {
    if (Array.isArray(ol.data.claim_ids)) {
      for (const cid of ol.data.claim_ids) {
        const text = asChartText(cid).trim();
        if (text) outlinedClaimIds.add(text);
      }
    }
    if (Array.isArray(ol.data.source_ids)) {
      for (const sid of ol.data.source_ids) {
        const text = asChartText(sid).trim();
        if (text) outlined.add(text);
      }
    }
  }

  for (const claim of claims) {
    const claimText = (asChartText(claim.data.text) || asChartText(claim.data.claim)).trim();
    const matchedByClaim =
      outlinedClaimIds.has(claim.id) ||
      (claimText.length >= 6 && combinedOutlineBlob.includes(claimText.slice(0, 24).toLowerCase()));
    if (!matchedByClaim) continue;
    for (const sid of claimSourceIds(claim)) {
      outlined.add(sid);
    }
  }

  const outlineTokens = new Set(combinedOutlineBlob.split(/[^a-z0-9_-]+/).filter(Boolean));
  for (const src of sources) {
    const shortKey = formatShortCiteKey(src, citeKeyMap).toLowerCase();
    const fullKey = (fullCiteKeyMap.get(src.id) ?? "").toLowerCase();
    if (
      outlineTokens.has(src.id.toLowerCase()) ||
      (shortKey.length >= 4 && outlineTokens.has(shortKey)) ||
      (fullKey.length >= 4 && outlineTokens.has(fullKey))
    ) {
      outlined.add(src.id);
    }
  }
  return outlined;
}

const SANKEY_STAGES: Record<Locale, string[]> = {
  en: ["Cohort", "Topics", "Screening", "Evidence", "Outline"],
  "zh-TW": ["文獻收錄", "研究主題", "篩選與深度", "證據主張", "論文大綱"],
  "zh-CN": ["文献收录", "研究主题", "筛选与深度", "证据主张", "论文大纲"],
};

const SANKEY_NODE_LABELS = {
  cohortSource: { en: "Curated sources", "zh-TW": "精選文獻", "zh-CN": "精选文献" },
  cohortNote: { en: "Library notes", "zh-TW": "閱讀筆記", "zh-CN": "阅读笔记" },
  catOther: { en: "Other topics", "zh-TW": "其他主題", "zh-CN": "其他主题" },
  catUnclassified: { en: "Unclassified", "zh-TW": "未分類", "zh-CN": "未分类" },
  screenFull: { en: "Included · Full-text", "zh-TW": "納入 · 全文", "zh-CN": "纳入 · 全文" },
  screenAbstract: { en: "Included · Abstract", "zh-TW": "納入 · 僅摘要", "zh-CN": "纳入 · 仅摘要" },
  screenMetadata: { en: "Included · Metadata", "zh-TW": "納入 · 僅書目", "zh-CN": "纳入 · 仅元数据" },
  screenUnknown: { en: "Included · Unspecified", "zh-TW": "納入 · 未知範圍", "zh-CN": "纳入 · 未知范围" },
  screenUnscreened: { en: "Unscreened", "zh-TW": "待篩選", "zh-CN": "待筛选" },
  screenExclude: { en: "Excluded", "zh-TW": "已排除", "zh-CN": "已排除" },
  evCited: { en: "Cited in claims", "zh-TW": "已連結主張", "zh-CN": "已关联主张" },
  evUncited: { en: "Included · Uncited", "zh-TW": "納入未引用", "zh-CN": "纳入未引用" },
  evPending: { en: "Outside evidence", "zh-TW": "未納入證據主張", "zh-CN": "未纳入证据" },
  outMapped: { en: "Mapped to outline", "zh-TW": "已對應大綱", "zh-CN": "已对应大纲" },
  outPending: { en: "Pending outline", "zh-TW": "待對應大綱", "zh-CN": "待对应大纲" },
  outNone: { en: "Not in draft flow", "zh-TW": "未進入寫作流程", "zh-CN": "未进入写作流" },
} satisfies Record<string, Record<Locale, string>>;

/**
 * Pure deterministic layout engine for the 5-stage Research Hub Sankey / Alluvial flow diagram.
 * Stage conservation: sum(stage k) === total active records across all 5 stages.
 */
export function computeResearchSankey({
  allSources,
  screenings,
  claims,
  outlines,
  locale = "en",
}: ComputeResearchSankeyInput): SankeyGraph {
  const active = allSources.filter((s) => s.data.archived !== true);
  const stages = pickLocale(locale, SANKEY_STAGES);

  if (active.length === 0) {
    return {
      stages,
      nodes: [],
      links: [],
      totalCount: 0,
      outlineSectionCount: outlines.length,
    };
  }

  const screeningMap = latestScreeningDecisionMap(screenings);
  const citedSourceIds = new Set<string>();
  for (const claim of claims) {
    for (const sid of claimSourceIds(claim)) citedSourceIds.add(sid);
  }
  const outlinedSourceIds = computeOutlinedSourceIds(active, claims, outlines);

  const catCounts = new Map<string, number>();
  for (const r of active) {
    const k = recordCategoryKey(r) || "__unclassified__";
    catCounts.set(k, (catCounts.get(k) ?? 0) + 1);
  }
  const rankedCats = [...catCounts.entries()].sort((a, b) => {
    if (a[0] === "__unclassified__") return 1;
    if (b[0] === "__unclassified__") return -1;
    return b[1] - a[1] || a[0].localeCompare(b[0]);
  });
  const topCatKeys = new Set(
    rankedCats
      .filter(([k]) => k !== "__unclassified__")
      .slice(0, 4)
      .map(([k]) => k),
  );

  interface NodeMeta {
    id: string;
    stage: number;
    label: string;
    color: string;
    order: number;
    filterCategory?: string;
    filterScope?: ScopeTone;
    filterOrganization?: "included" | "excluded" | "unscreened";
    targetPage?: Page;
  }

  const nodeMeta = new Map<string, NodeMeta>();
  const registerNode = (meta: NodeMeta) => {
    if (!nodeMeta.has(meta.id)) nodeMeta.set(meta.id, meta);
  };

  registerNode({
    id: "cohort-source",
    stage: 0,
    label: pickLocale(locale, SANKEY_NODE_LABELS.cohortSource),
    color: "#0072B2",
    order: 0,
    targetPage: "literature",
  });
  registerNode({
    id: "cohort-note",
    stage: 0,
    label: pickLocale(locale, SANKEY_NODE_LABELS.cohortNote),
    color: "#56B4E9",
    order: 1,
    targetPage: "literature",
  });

  let catColorIdx = 0;
  for (const catKey of topCatKeys) {
    registerNode({
      id: `cat:${catKey}`,
      stage: 1,
      label: localizedCategoryLabel(catKey, locale),
      color: OKABE_ITO_PALETTE[catColorIdx++ % OKABE_ITO_PALETTE.length],
      order: catColorIdx,
      filterCategory: catKey,
    });
  }
  registerNode({
    id: "cat:__other__",
    stage: 1,
    label: pickLocale(locale, SANKEY_NODE_LABELS.catOther),
    color: "#CC79A7",
    order: 90,
    targetPage: "literature",
  });
  registerNode({
    id: "cat:__unclassified__",
    stage: 1,
    label: pickLocale(locale, SANKEY_NODE_LABELS.catUnclassified),
    color: NEUTRAL_SERIES_COLOR,
    order: 99,
    filterCategory: "__unclassified__",
  });

  registerNode({
    id: "screen-full",
    stage: 2,
    label: pickLocale(locale, SANKEY_NODE_LABELS.screenFull),
    color: "#009E73",
    order: 0,
    filterScope: "full",
    filterOrganization: "included",
  });
  registerNode({
    id: "screen-abstract",
    stage: 2,
    label: pickLocale(locale, SANKEY_NODE_LABELS.screenAbstract),
    color: "#56B4E9",
    order: 1,
    filterScope: "abstract",
    filterOrganization: "included",
  });
  registerNode({
    id: "screen-metadata",
    stage: 2,
    label: pickLocale(locale, SANKEY_NODE_LABELS.screenMetadata),
    color: "#0072B2",
    order: 2,
    filterScope: "metadata",
    filterOrganization: "included",
  });
  registerNode({
    id: "screen-unknown",
    stage: 2,
    label: pickLocale(locale, SANKEY_NODE_LABELS.screenUnknown),
    color: "#CC79A7",
    order: 3,
    filterScope: "unknown",
    filterOrganization: "included",
  });
  registerNode({
    id: "screen-unscreened",
    stage: 2,
    label: pickLocale(locale, SANKEY_NODE_LABELS.screenUnscreened),
    color: "#E69F00",
    order: 4,
    filterOrganization: "unscreened",
  });
  registerNode({
    id: "screen-exclude",
    stage: 2,
    label: pickLocale(locale, SANKEY_NODE_LABELS.screenExclude),
    color: "#D55E00",
    order: 5,
    filterOrganization: "excluded",
  });

  registerNode({
    id: "ev-cited",
    stage: 3,
    label: pickLocale(locale, SANKEY_NODE_LABELS.evCited),
    color: "#009E73",
    order: 0,
    targetPage: "evidence",
  });
  registerNode({
    id: "ev-uncited",
    stage: 3,
    label: pickLocale(locale, SANKEY_NODE_LABELS.evUncited),
    color: "#E69F00",
    order: 1,
    targetPage: "evidence",
  });
  registerNode({
    id: "ev-pending",
    stage: 3,
    label: pickLocale(locale, SANKEY_NODE_LABELS.evPending),
    color: NEUTRAL_SERIES_COLOR,
    order: 2,
    targetPage: "literature",
  });

  registerNode({
    id: "out-mapped",
    stage: 4,
    label: pickLocale(locale, SANKEY_NODE_LABELS.outMapped),
    color: "#6366F1",
    order: 0,
    targetPage: "manuscript",
  });
  registerNode({
    id: "out-pending",
    stage: 4,
    label: pickLocale(locale, SANKEY_NODE_LABELS.outPending),
    color: "#56B4E9",
    order: 1,
    targetPage: "manuscript",
  });
  registerNode({
    id: "out-none",
    stage: 4,
    label: pickLocale(locale, SANKEY_NODE_LABELS.outNone),
    color: NEUTRAL_SERIES_COLOR,
    order: 2,
  });

  const nodeCounts = new Map<string, number>();
  const edgeCounts = new Map<string, number>();
  const addFlow = (from: string, to: string) => {
    const key = `${from}-->${to}`;
    edgeCounts.set(key, (edgeCounts.get(key) ?? 0) + 1);
  };

  for (const r of active) {
    const s0 = r.kind === "source" ? "cohort-source" : "cohort-note";
    const rawCat = recordCategoryKey(r);
    const s1 = !rawCat
      ? "cat:__unclassified__"
      : topCatKeys.has(rawCat)
        ? `cat:${rawCat}`
        : "cat:__other__";

    const dec = effectiveDecision(r, screeningMap);
    const tone = recordScopeTone(r);
    const s2 =
      dec === "exclude"
        ? "screen-exclude"
        : dec === "unscreened"
          ? "screen-unscreened"
          : tone === "full"
            ? "screen-full"
            : tone === "abstract"
              ? "screen-abstract"
              : tone === "metadata"
                ? "screen-metadata"
                : "screen-unknown";

    const isCited = citedSourceIds.has(r.id);
    const s3 = isCited ? "ev-cited" : dec === "include" ? "ev-uncited" : "ev-pending";

    const isOutlined = outlinedSourceIds.has(r.id);
    const s4 = isOutlined ? "out-mapped" : s3 === "ev-cited" ? "out-pending" : "out-none";

    for (const nid of [s0, s1, s2, s3, s4]) {
      nodeCounts.set(nid, (nodeCounts.get(nid) ?? 0) + 1);
    }
    addFlow(s0, s1);
    addFlow(s1, s2);
    addFlow(s2, s3);
    addFlow(s3, s4);
  }

  const width = 1120;
  const padX = 28;
  const padRight = 176;
  const padTop = 44;
  const padBottom = 28;
  const nodeWidth = 16;
  const nodeGap = 12;
  const stageCount = 5;
  const xStep = (width - padX - padRight - nodeWidth) / (stageCount - 1);
  const availH = 340 - padTop - padBottom;

  const nodesByStage: SankeyNode[][] = Array.from({ length: stageCount }, () => []);
  const nodesMap = new Map<string, SankeyNode>();

  for (let stage = 0; stage < stageCount; stage++) {
    const activeNodesInStage = [...nodeMeta.values()]
      .filter((m) => m.stage === stage && (nodeCounts.get(m.id) ?? 0) > 0)
      .sort((a, b) => a.order - b.order);

    const totalVal = activeNodesInStage.reduce((acc, m) => acc + (nodeCounts.get(m.id) ?? 0), 0);
    const gapTotal = Math.max(0, activeNodesInStage.length - 1) * nodeGap;
    const minH = 12;
    const rawHeights = activeNodesInStage.map((m) =>
      Math.max(minH, ((nodeCounts.get(m.id) ?? 0) / Math.max(1, totalVal)) * (availH - gapTotal)),
    );
    const sumRaw = rawHeights.reduce((a, b) => a + b, 0);
    const scale = sumRaw > availH - gapTotal ? (availH - gapTotal) / sumRaw : 1;

    let yCursor = padTop;
    const x = padX + stage * xStep;
    activeNodesInStage.forEach((m, idx) => {
      const h = Math.max(8, rawHeights[idx] * scale);
      const count = nodeCounts.get(m.id) ?? 0;
      const node: SankeyNode = {
        id: m.id,
        stage,
        label: m.label,
        count,
        color: m.color,
        x,
        y: yCursor,
        width: nodeWidth,
        height: h,
        filterCategory: m.filterCategory,
        filterScope: m.filterScope,
        filterOrganization: m.filterOrganization,
        targetPage: m.targetPage,
      };
      nodesByStage[stage].push(node);
      nodesMap.set(node.id, node);
      yCursor += h + nodeGap;
    });
  }

  const outOffsets = new Map<string, number>();
  const inOffsets = new Map<string, number>();

  const rawLinks: Array<{ sourceId: string; targetId: string; value: number }> = [];
  for (const [key, value] of edgeCounts.entries()) {
    if (value <= 0) continue;
    const [sourceId, targetId] = key.split("-->");
    rawLinks.push({ sourceId, targetId, value });
  }
  rawLinks.sort((a, b) => {
    const sA = nodesMap.get(a.sourceId);
    const sB = nodesMap.get(b.sourceId);
    const tA = nodesMap.get(a.targetId);
    const tB = nodesMap.get(b.targetId);
    return (
      (sA?.stage ?? 0) - (sB?.stage ?? 0) ||
      (sA?.y ?? 0) - (sB?.y ?? 0) ||
      (tA?.y ?? 0) - (tB?.y ?? 0)
    );
  });

  const links: SankeyLink[] = [];
  for (const item of rawLinks) {
    const src = nodesMap.get(item.sourceId);
    const dst = nodesMap.get(item.targetId);
    if (!src || !dst) continue;
    const hOut = (item.value / Math.max(1, src.count)) * src.height;
    const hIn = (item.value / Math.max(1, dst.count)) * dst.height;

    const sy0 = src.y + (outOffsets.get(src.id) ?? 0);
    const sy1 = sy0 + hOut;
    outOffsets.set(src.id, (outOffsets.get(src.id) ?? 0) + hOut);

    const ty0 = dst.y + (inOffsets.get(dst.id) ?? 0);
    const ty1 = ty0 + hIn;
    inOffsets.set(dst.id, (inOffsets.get(dst.id) ?? 0) + hIn);

    const x0 = src.x + src.width;
    const x1 = dst.x;
    const mx = (x0 + x1) / 2;
    const path = [
      `M ${x0.toFixed(1)},${sy0.toFixed(1)}`,
      `C ${mx.toFixed(1)},${sy0.toFixed(1)} ${mx.toFixed(1)},${ty0.toFixed(1)} ${x1.toFixed(1)},${ty0.toFixed(1)}`,
      `L ${x1.toFixed(1)},${ty1.toFixed(1)}`,
      `C ${mx.toFixed(1)},${ty1.toFixed(1)} ${mx.toFixed(1)},${sy1.toFixed(1)} ${x0.toFixed(1)},${sy1.toFixed(1)}`,
      "Z",
    ].join(" ");

    links.push({
      id: `${src.id}-->${dst.id}`,
      sourceId: src.id,
      targetId: dst.id,
      value: item.value,
      stageFrom: src.stage,
      stageTo: dst.stage,
      color: src.color,
      path,
      sourceLabel: src.label,
      targetLabel: dst.label,
    });
  }

  return {
    stages,
    nodes: nodesByStage.flat(),
    links,
    totalCount: active.length,
    outlineSectionCount: outlines.length,
  };
}

export interface ResearchFlowSankeyProps {
  allSources: ResearchRecord[];
  screenings: ResearchRecord[];
  claims: ResearchRecord[];
  outlines: ResearchRecord[];
  locale?: Locale;
  onSelectCategory?: (category: string) => void;
  onSelectScope?: (scope?: ScopeTone, organization?: "included" | "excluded" | "unscreened") => void;
  onNavigate?: (page: Page) => void;
}

interface SankeyCopy {
  title: string;
  sub: string;
  modeChart: string;
  modeTable: string;
  exportSvg: string;
  exportAria: string;
  empty: string;
  hoverDefault: string;
  colFrom: string;
  colTo: string;
  colCount: string;
  colShare: string;
}

const COPY: Record<Locale, SankeyCopy> = {
  "zh-TW": {
    title: "文獻至論文證據流向圖 (Sankey)",
    sub: "追蹤每篇文獻從收錄、主題分佈、篩選深度、證據主張到論文大綱的完整流向；點選節點即可立即前往篩選。",
    modeChart: "流向圖",
    modeTable: "資料表",
    exportSvg: "匯出 SVG",
    exportAria: "匯出研究證據流向圖 SVG",
    empty: "尚無文獻可繪製流向圖。",
    hoverDefault: "滑鼠移經節點或流向緞帶可檢視佔比，點選節點即可前往篩選。",
    colFrom: "來源階段節點",
    colTo: "目標階段節點",
    colCount: "篇數",
    colShare: "佔總量比例",
  },
  "zh-CN": {
    title: "文献到论文研究流向图 (Sankey)",
    sub: "追踪每篇文献从收录、主题分布、筛选深度、证据主张到论文大纲的完整流向；点击节点即可立即筛选或跳转。",
    modeChart: "流向图",
    modeTable: "数据表",
    exportSvg: "导出 SVG",
    exportAria: "导出研究流向图 SVG",
    empty: "暂无文献可用于绘制研究流向图。",
    hoverDefault: "将鼠标悬停在节点或流向带上可查看数量与占比，点击节点即可跳转或筛选。",
    colFrom: "来源阶段",
    colTo: "目标阶段",
    colCount: "篇数",
    colShare: "占总量比例",
  },
  en: {
    title: "Literature-to-Manuscript Evidence Flow (Sankey)",
    sub: "Traces every paper from cohort intake through topic, screening depth, cited claims, and outline mapping. Click any node to filter or jump.",
    modeChart: "Flow chart",
    modeTable: "Data table",
    exportSvg: "Export SVG",
    exportAria: "Export Research Evidence Sankey SVG",
    empty: "Add sources to visualize the end-to-end evidence flow.",
    hoverDefault: "Hover any node or ribbon for exact counts and share; click a node to jump or filter.",
    colFrom: "Source stage",
    colTo: "Target stage",
    colCount: "Papers",
    colShare: "Share",
  },
};

export function ResearchFlowSankey({
  allSources,
  screenings,
  claims,
  outlines,
  locale = "en",
  onSelectCategory,
  onSelectScope,
  onNavigate,
}: ResearchFlowSankeyProps) {
  const c = pickLocale(locale, COPY);
  const [view, setView] = useState<"chart" | "table">("chart");
  const [hoveredNodeId, setHoveredNodeId] = useState<string | null>(null);
  const [hoveredLinkId, setHoveredLinkId] = useState<string | null>(null);
  const svgRef = useRef<SVGSVGElement | null>(null);

  const graph = useMemo(
    () =>
      computeResearchSankey({
        allSources,
        screenings,
        claims,
        outlines,
        locale,
      }),
    [allSources, screenings, claims, outlines, locale],
  );

  const activeLinkSummary = useMemo(() => {
    if (hoveredLinkId) {
      const link = graph.links.find((l) => l.id === hoveredLinkId);
      if (link && graph.totalCount > 0) {
        const pct = Math.round((link.value / graph.totalCount) * 100);
        return `${link.sourceLabel} → ${link.targetLabel}: ${link.value} (${pct}%)`;
      }
    }
    if (hoveredNodeId) {
      const node = graph.nodes.find((n) => n.id === hoveredNodeId);
      if (node && graph.totalCount > 0) {
        const pct = Math.round((node.count / graph.totalCount) * 100);
        return `${node.label}: ${node.count} / ${graph.totalCount} (${pct}%)`;
      }
    }
    return c.hoverDefault;
  }, [hoveredLinkId, hoveredNodeId, graph, c.hoverDefault]);

  const handleNodeClick = (node: SankeyNode) => {
    if (node.filterCategory && onSelectCategory) {
      onSelectCategory(node.filterCategory);
      return;
    }
    if ((node.filterScope || node.filterOrganization) && onSelectScope) {
      onSelectScope(node.filterScope, node.filterOrganization);
      return;
    }
    if (node.targetPage && onNavigate) {
      onNavigate(node.targetPage);
    }
  };

  if (graph.totalCount === 0) {
    return (
      <div className="sankey-shell">
        <div className="sankey-header">
          <div>
            <h3>{c.title}</h3>
            <p className="sankey-sub">{c.sub}</p>
          </div>
        </div>
        <p className="brick-empty-note">{c.empty}</p>
      </div>
    );
  }

  return (
    <div className="sankey-shell">
      <div className="sankey-header">
        <div>
          <h3>{c.title}</h3>
          <p className="sankey-sub">{c.sub}</p>
        </div>
        <div className="sankey-controls">
          <div className="brick-color-switch" role="group" aria-label={c.title}>
            <button
              type="button"
              className={view === "chart" ? "is-active" : undefined}
              aria-pressed={view === "chart"}
              onClick={() => setView("chart")}
            >
              {c.modeChart}
            </button>
            <button
              type="button"
              className={view === "table" ? "is-active" : undefined}
              aria-pressed={view === "table"}
              onClick={() => setView("table")}
            >
              {c.modeTable}
            </button>
          </div>
          {view === "chart" && (
            <button
              type="button"
              className="button secondary small"
              aria-label={c.exportAria}
              onClick={() =>
                exportSvgElement(svgRef.current, "research-hub-evidence-sankey.svg")
              }
            >
              {c.exportSvg}
            </button>
          )}
        </div>
      </div>

      {view === "chart" ? (
        <>
          <div className="sankey-canvas-wrap">
            <svg
              ref={svgRef}
              className="sankey-svg"
              viewBox="0 0 1120 340"
              role="group"
              aria-label={c.title}
            >
              {graph.stages.map((stageLabel, idx) => {
                const x = 28 + idx * ((1120 - 28 - 176 - 16) / 4);
                return (
                  <text
                    key={stageLabel}
                    x={x}
                    y={24}
                    textAnchor="start"
                    className="sankey-stage-heading"
                  >
                    {stageLabel}
                  </text>
                );
              })}

              <g className="sankey-links">
                {graph.links.map((link) => {
                  const connected =
                    hoveredLinkId === link.id ||
                    (hoveredNodeId !== null &&
                      (link.sourceId === hoveredNodeId || link.targetId === hoveredNodeId));
                  const dimmed =
                    (hoveredLinkId !== null || hoveredNodeId !== null) && !connected;
                  return (
                    <path
                      key={link.id}
                      d={link.path}
                      fill={link.color}
                      className={`sankey-link${connected ? " is-highlighted" : ""}${
                        dimmed ? " is-dimmed" : ""
                      }`}
                      onMouseEnter={() => setHoveredLinkId(link.id)}
                      onMouseLeave={() => setHoveredLinkId(null)}
                    >
                      <title>{`${link.sourceLabel} → ${link.targetLabel}: ${link.value}`}</title>
                    </path>
                  );
                })}
              </g>

              <g className="sankey-nodes">
                {graph.nodes.map((node) => {
                  const isHighlighted =
                    hoveredNodeId === node.id ||
                    (hoveredLinkId !== null &&
                      graph.links.some(
                        (l) =>
                          l.id === hoveredLinkId &&
                          (l.sourceId === node.id || l.targetId === node.id),
                      ));
                  const textX = node.x + node.width + 8;
                  const anchor = "start";
                  const clickable = Boolean(
                    node.filterCategory || node.filterScope || node.filterOrganization || node.targetPage,
                  );
                  return (
                    <g
                      key={node.id}
                      className={`sankey-node${clickable ? " is-clickable" : ""}${
                        isHighlighted ? " is-highlighted" : ""
                      }`}
                      tabIndex={clickable ? 0 : undefined}
                      role={clickable ? "button" : undefined}
                      aria-label={clickable ? `${node.label}: ${node.count}` : undefined}
                      onMouseEnter={() => setHoveredNodeId(node.id)}
                      onMouseLeave={() => setHoveredNodeId(null)}
                      onFocus={() => setHoveredNodeId(node.id)}
                      onBlur={() => setHoveredNodeId(null)}
                      onClick={() => handleNodeClick(node)}
                      onKeyDown={(ev) => {
                        if (clickable && (ev.key === "Enter" || ev.key === " ")) {
                          ev.preventDefault();
                          handleNodeClick(node);
                        }
                      }}
                    >
                      <rect
                        x={node.x}
                        y={node.y}
                        width={node.width}
                        height={node.height}
                        rx="3"
                        fill={node.color}
                      />
                      <text
                        x={textX}
                        y={node.y + node.height / 2 + 4}
                        textAnchor={anchor}
                        className="sankey-node-label"
                      >
                        {`${node.label} (${node.count})`}
                      </text>
                    </g>
                  );
                })}
              </g>
            </svg>
          </div>
          <div className="brick-inspector-footer">
            <span className="brick-hover-hint">{activeLinkSummary}</span>
          </div>
        </>
      ) : (
        <div className="vr-matrix-wrap">
          <table className="vr-matrix-table sankey-data-table">
            <thead>
              <tr>
                <th scope="col">{c.colFrom}</th>
                <th scope="col">{c.colTo}</th>
                <th scope="col">{c.colCount}</th>
                <th scope="col">{c.colShare}</th>
              </tr>
            </thead>
            <tbody>
              {graph.links.map((link) => (
                <tr key={link.id}>
                  <td>{link.sourceLabel}</td>
                  <td>{link.targetLabel}</td>
                  <td>{link.value}</td>
                  <td>{Math.round((link.value / Math.max(1, graph.totalCount)) * 100)}%</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
