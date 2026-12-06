import { resolveReadingScope } from "./citations";
import { pickLocale } from "./i18n";
import type { Locale, ResearchRecord } from "./types";

export type ChartScopeTone = "full" | "abstract" | "metadata" | "unknown";
export type ChartScreeningState = "include" | "exclude" | "unscreened";

/**
 * Colorblind-safe Okabe-Ito / accessible high-contrast categorical palette
 * paired with a neutral slate fallback (dark- and light-surface UI contrast >= 3:1).
 */
export const OKABE_ITO_PALETTE = [
  "#0072B2", // Blue
  "#009E73", // Bluish green
  "#D55E00", // Vermilion
  "#CC79A7", // Reddish purple
  "#56B4E9", // Sky blue
  "#E69F00", // Orange
  "#6366F1", // Indigo
  "#C04A82", // Berry rose
] as const;

export const NEUTRAL_SERIES_COLOR = "#64748B";

export function asChartText(value: unknown): string {
  return typeof value === "string" || typeof value === "number" ? String(value) : "";
}

export function recordCategoryKey(record: ResearchRecord): string {
  return asChartText(record.data.category).trim() || asChartText(record.data.sub_category).trim();
}

export function recordNumericYear(record: ResearchRecord): string | null {
  const digits = asChartText(record.data.year).replace(/[^0-9]/g, "");
  return digits.length >= 4 ? digits.slice(0, 4) : null;
}

export function recordAuthorsLabel(value: unknown): string {
  if (typeof value === "string") return value.trim();
  if (!Array.isArray(value)) return "";
  const names = value
    .map((item) => {
      if (typeof item === "string") return item.trim();
      if (item && typeof item === "object") {
        const obj = item as Record<string, unknown>;
        const direct = asChartText(obj.name).trim();
        if (direct) return direct;
        return [asChartText(obj.family).trim(), asChartText(obj.given).trim()]
          .filter(Boolean)
          .join(", ");
      }
      return "";
    })
    .filter(Boolean);
  if (!names.length) return "";
  return names.length > 2 ? `${names[0]} et al.` : names.join(", ");
}

export function latestScreeningDecisionMap(
  screenings: ResearchRecord[],
): Map<string, ResearchRecord> {
  const latest = new Map<string, ResearchRecord>();
  for (const record of screenings) {
    if (record.kind === "screening" && typeof record.data.source_id === "string") {
      const sourceId = record.data.source_id.trim();
      if (sourceId) latest.set(sourceId, record);
    }
  }
  return latest;
}

export function effectiveDecision(
  record: ResearchRecord,
  screeningMap: Map<string, ResearchRecord>,
): ChartScreeningState {
  const entry = screeningMap.get(record.id)?.data;
  if (
    entry &&
    (entry.decision === "include" || entry.decision === "exclude") &&
    typeof entry.rationale === "string" &&
    entry.rationale.trim()
  ) {
    return entry.decision;
  }
  return "unscreened";
}

export function recordScopeTone(record: ResearchRecord): ChartScopeTone {
  const scope = resolveReadingScope(record.data);
  if (scope === "full-text") return "full";
  if (
    scope === "abstract" ||
    scope === "abstract-only" ||
    scope === "abstract-snippet" ||
    scope === "selected-sections" ||
    scope === "partial-body" ||
    scope === "excerpt"
  ) {
    return "abstract";
  }
  if (
    scope === "metadata" ||
    scope === "metadata-only" ||
    scope === "note-metadata" ||
    scope === "title-only"
  ) {
    return "metadata";
  }
  return "unknown";
}

const CATEGORY_LABELS: Record<string, Record<Locale, string>> = {
  human: { en: "Human", "zh-TW": "人工檢索", "zh-CN": "人工检索" },
  "human-review": { en: "Human review", "zh-TW": "人工審閱", "zh-CN": "人工审阅" },
  llm: { en: "LLM", "zh-TW": "AI 檢索", "zh-CN": "AI 检索" },
};

const SCOPE_LABELS: Record<ChartScopeTone, Record<Locale, string>> = {
  full: { en: "Full-text", "zh-TW": "全文", "zh-CN": "全文" },
  abstract: { en: "Abstract", "zh-TW": "僅摘要", "zh-CN": "仅摘要" },
  metadata: { en: "Metadata", "zh-TW": "僅書目", "zh-CN": "仅元数据" },
  unknown: { en: "Unknown", "zh-TW": "未知範圍", "zh-CN": "未知范围" },
};

const SCREENING_LABELS: Record<ChartScreeningState, Record<Locale, string>> = {
  include: { en: "Included", "zh-TW": "已納入", "zh-CN": "已纳入" },
  exclude: { en: "Excluded", "zh-TW": "已排除", "zh-CN": "已排除" },
  unscreened: { en: "Unscreened", "zh-TW": "待篩選", "zh-CN": "待筛选" },
};

export function localizedCategoryLabel(
  rawKey: string,
  locale: Locale = "en",
  unclassifiedLabel?: string,
): string {
  if (!rawKey || rawKey === "__unclassified__") {
    return (
      unclassifiedLabel ??
      pickLocale(locale, { en: "Unclassified", "zh-TW": "未分類", "zh-CN": "未分类" })
    );
  }
  const localized = Object.hasOwn(CATEGORY_LABELS, rawKey)
    ? CATEGORY_LABELS[rawKey]
    : undefined;
  return localized ? pickLocale(locale, localized) : rawKey;
}

export function scopeDisplayLabel(tone: ChartScopeTone, locale: Locale = "en"): string {
  const entry = Object.hasOwn(SCOPE_LABELS, tone) ? SCOPE_LABELS[tone] : SCOPE_LABELS.unknown;
  return pickLocale(locale, entry);
}

export function scopeGlyph(tone: ChartScopeTone): string {
  if (tone === "full") return "●";
  if (tone === "abstract") return "◐";
  return "○";
}

export function screeningDisplayLabel(
  decision: ChartScreeningState,
  locale: Locale = "en",
): string {
  const entry = Object.hasOwn(SCREENING_LABELS, decision)
    ? SCREENING_LABELS[decision]
    : SCREENING_LABELS.unscreened;
  return pickLocale(locale, entry);
}

export function screeningGlyph(decision: ChartScreeningState): string {
  if (decision === "include") return "✓";
  if (decision === "exclude") return "✕";
  return "○";
}

/**
 * Serializes an SVG element with resolved CSS theme variables inline so exported `.svg`
 * files open cleanly in external editors and browsers without external stylesheets.
 */
export function exportSvgElement(
  svgEl: SVGSVGElement | null,
  filename: string,
  headingText?: string,
): boolean {
  if (!svgEl || typeof XMLSerializer === "undefined" || typeof document === "undefined") {
    return false;
  }
  const clone = svgEl.cloneNode(true) as SVGSVGElement;
  clone.setAttribute("xmlns", "http://www.w3.org/2000/svg");
  if (headingText) {
    const titleEl = document.createElementNS("http://www.w3.org/2000/svg", "text");
    titleEl.setAttribute("x", "28");
    titleEl.setAttribute("y", "26");
    titleEl.setAttribute("font-size", "16");
    titleEl.setAttribute("font-weight", "700");
    titleEl.setAttribute("fill", getComputedStyle(document.documentElement).getPropertyValue("--ink").trim() || "#0f172a");
    titleEl.textContent = headingText;
    clone.insertBefore(titleEl, clone.firstChild);
  }
  const origEls = svgEl.querySelectorAll("*");
  const cloneEls = clone.querySelectorAll("*");
  const offset = cloneEls.length - origEls.length;
  for (let i = 0; i < origEls.length; i++) {
    const orig = origEls[i];
    const target = cloneEls[i + offset];
    if (!target) continue;
    const cs = getComputedStyle(orig);
    const fill = cs.fill;
    const stroke = cs.stroke;
    if (fill && fill !== "none") target.setAttribute("fill", fill);
    else if (fill === "none") target.setAttribute("fill", "none");
    if (cs.fillOpacity && cs.fillOpacity !== "1") target.setAttribute("fill-opacity", cs.fillOpacity);
    if (stroke && stroke !== "none") {
      target.setAttribute("stroke", stroke);
      if (cs.strokeWidth) target.setAttribute("stroke-width", cs.strokeWidth);
      if (cs.strokeOpacity && cs.strokeOpacity !== "1") target.setAttribute("stroke-opacity", cs.strokeOpacity);
      const linejoin = cs.strokeLinejoin;
      if (linejoin && linejoin !== "miter") target.setAttribute("stroke-linejoin", linejoin);
      const paintOrder = cs.getPropertyValue("paint-order").trim();
      if (paintOrder && paintOrder !== "normal") target.setAttribute("paint-order", paintOrder);
    }
    if (orig.tagName.toLowerCase() === "text") {
      if (cs.fontSize) target.setAttribute("font-size", cs.fontSize);
      if (cs.fontWeight) target.setAttribute("font-weight", cs.fontWeight);
      if (cs.fontFamily) target.setAttribute("font-family", cs.fontFamily);
    }
    if (cs.opacity && cs.opacity !== "1") target.setAttribute("opacity", cs.opacity);
  }
  const rootStyle = getComputedStyle(document.documentElement);
  const varsToInline = [
    "--ink",
    "--muted",
    "--paper",
    "--white",
    "--surface-tint",
    "--wash",
    "--line",
    "--line-strong",
    "--teal",
    "--accent-soft",
    "--accent-border",
    "--body-font",
    "--display-font",
    "--mono-font",
  ];
  const resolvedPairs: string[] = [];
  for (const token of varsToInline) {
    const val = rootStyle.getPropertyValue(token).trim();
    if (val) resolvedPairs.push(`${token}: ${val}`);
  }
  const bg = rootStyle.getPropertyValue("--white").trim() || "#ffffff";
  clone.setAttribute(
    "style",
    `${resolvedPairs.join("; ")}; background: ${bg}; font-family: ${
      rootStyle.getPropertyValue("--body-font").trim() || "system-ui, sans-serif"
    };`,
  );
  const xml = new XMLSerializer().serializeToString(clone);
  const payload = `<?xml version="1.0" encoding="UTF-8"?>\n${xml}`;
  const blob = new Blob([payload], { type: "image/svg+xml;charset=utf-8" });
  if (typeof URL === "undefined" || typeof URL.createObjectURL !== "function") {
    return false;
  }
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename.endsWith(".svg") ? filename : `${filename}.svg`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  return true;
}
