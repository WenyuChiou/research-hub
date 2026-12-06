import { type KeyboardEvent, useMemo, useRef, useState } from "react";
import { formatShortCiteKey } from "./citations";
import {
  asChartText,
  effectiveDecision,
  exportSvgElement,
  latestScreeningDecisionMap,
  localizedCategoryLabel,
  NEUTRAL_SERIES_COLOR,
  OKABE_ITO_PALETTE,
  recordAuthorsLabel,
  recordCategoryKey,
  recordNumericYear,
  recordScopeTone,
  scopeDisplayLabel,
  scopeGlyph,
  screeningDisplayLabel,
  screeningGlyph,
} from "./chartHelpers";
import { pickLocale } from "./i18n";
import type { Locale, ResearchRecord } from "./types";

export type BrickColorMode = "category" | "scope" | "screening";

export interface YearBrickItem {
  record: ResearchRecord;
  groupKey: string;
  groupLabel: string;
  color: string;
  glyph: string;
  scopeTone: ReturnType<typeof recordScopeTone>;
  screeningState: ReturnType<typeof effectiveDecision>;
  citeKey: string;
}

export interface YearBrickColumn {
  yearKey: string;
  label: string;
  isUndated: boolean;
  gapBeforeYears: number;
  items: YearBrickItem[];
}

export interface BrickLegendEntry {
  key: string;
  label: string;
  color: string;
  glyph: string;
  count: number;
}

export interface BuiltYearBrickData {
  columns: YearBrickColumn[];
  legend: BrickLegendEntry[];
}

const SCOPE_COLORS: Record<ReturnType<typeof recordScopeTone>, string> = {
  full: "#009E73",
  abstract: "#0072B2",
  metadata: "#E69F00",
  unknown: NEUTRAL_SERIES_COLOR,
};

const SCREENING_COLORS: Record<ReturnType<typeof effectiveDecision>, string> = {
  include: "#009E73",
  unscreened: "#E69F00",
  exclude: "#D55E00",
};

/**
 * Pure deterministic model builder for the Year x Category/Scope/Screening brick stack.
 * Sorts numeric years left-to-right (oldest -> newest), marks >3-year gaps, and separates undated items on the right.
 */
export function buildYearBrickColumns(
  records: ResearchRecord[],
  screenings: ResearchRecord[],
  colorBy: BrickColorMode,
  options: {
    locale?: Locale;
    noYearLabel?: string;
    uncategorizedLabel?: string;
    shortCiteKeyMap?: Map<string, string>;
  } = {},
): BuiltYearBrickData {
  const locale = options.locale ?? "en";
  const noYearLabel =
    options.noYearLabel ??
    pickLocale(locale, { en: "n.d.", "zh-TW": "年份未詳", "zh-CN": "年份未详" });
  const uncategorizedLabel =
    options.uncategorizedLabel ??
    pickLocale(locale, { en: "Unclassified", "zh-TW": "未分類", "zh-CN": "未分类" });
  const screeningMap = latestScreeningDecisionMap(screenings);

  const categoryCounts = new Map<string, number>();
  for (const record of records) {
    const rawCat = recordCategoryKey(record) || "__unclassified__";
    categoryCounts.set(rawCat, (categoryCounts.get(rawCat) ?? 0) + 1);
  }
  const orderedCategories = [...categoryCounts.entries()]
    .sort((a, b) => {
      if (a[0] === "__unclassified__") return 1;
      if (b[0] === "__unclassified__") return -1;
      if (b[1] !== a[1]) return b[1] - a[1];
      return a[0].localeCompare(b[0]);
    })
    .map(([key]) => key);

  const categoryColorMap = new Map<string, string>();
  let paletteIdx = 0;
  for (const catKey of orderedCategories) {
    if (catKey === "__unclassified__") {
      categoryColorMap.set(catKey, NEUTRAL_SERIES_COLOR);
    } else if (paletteIdx < OKABE_ITO_PALETTE.length) {
      categoryColorMap.set(catKey, OKABE_ITO_PALETTE[paletteIdx++]);
    } else {
      categoryColorMap.set(catKey, NEUTRAL_SERIES_COLOR);
    }
  }

  const byYear = new Map<string, YearBrickItem[]>();
  const legendStats = new Map<string, BrickLegendEntry>();

  for (const record of records) {
    const scopeTone = recordScopeTone(record);
    const screeningState = effectiveDecision(record, screeningMap);
    const citeKey = options.shortCiteKeyMap
      ? formatShortCiteKey(record, options.shortCiteKeyMap)
      : asChartText(record.data.year) || record.id.slice(0, 6);

    let groupKey: string;
    let groupLabel: string;
    let color: string;
    let glyph: string;

    if (colorBy === "scope") {
      groupKey = scopeTone;
      groupLabel = scopeDisplayLabel(scopeTone, locale);
      color = SCOPE_COLORS[scopeTone];
      glyph = scopeGlyph(scopeTone);
    } else if (colorBy === "screening") {
      groupKey = screeningState;
      groupLabel = screeningDisplayLabel(screeningState, locale);
      color = SCREENING_COLORS[screeningState];
      glyph = screeningGlyph(screeningState);
    } else {
      const catKey = recordCategoryKey(record) || "__unclassified__";
      groupKey = catKey;
      groupLabel = localizedCategoryLabel(catKey, locale, uncategorizedLabel);
      color = categoryColorMap.get(catKey) ?? NEUTRAL_SERIES_COLOR;
      glyph = scopeGlyph(scopeTone);
    }

    const existingLegend = legendStats.get(groupKey);
    if (existingLegend) {
      existingLegend.count++;
    } else {
      legendStats.set(groupKey, {
        key: groupKey,
        label: groupLabel,
        color,
        glyph: colorBy === "category" ? "■" : glyph,
        count: 1,
      });
    }

    const yr = recordNumericYear(record) ?? "__nd__";
    const item: YearBrickItem = {
      record,
      groupKey,
      groupLabel,
      color,
      glyph,
      scopeTone,
      screeningState,
      citeKey,
    };
    const bucket = byYear.get(yr);
    if (bucket) bucket.push(item);
    else byYear.set(yr, [item]);
  }

  const sortedYearKeys = [...byYear.keys()].sort((a, b) => {
    if (a === "__nd__") return 1;
    if (b === "__nd__") return -1;
    return Number(a) - Number(b);
  });

  const groupRank = (item: YearBrickItem): number => {
    if (colorBy === "scope") {
      return ["full", "abstract", "metadata", "unknown"].indexOf(item.scopeTone);
    }
    if (colorBy === "screening") {
      return ["include", "unscreened", "exclude"].indexOf(item.screeningState);
    }
    return orderedCategories.indexOf(item.groupKey);
  };

  const columns: YearBrickColumn[] = [];
  let prevNumericYear: number | null = null;
  for (const yearKey of sortedYearKeys) {
    const isUndated = yearKey === "__nd__";
    const numYear = isUndated ? null : Number(yearKey);
    let gapBeforeYears = 0;
    if (numYear !== null && prevNumericYear !== null) {
      const delta = numYear - prevNumericYear;
      if (delta > 3) gapBeforeYears = delta - 1;
    }
    if (numYear !== null) prevNumericYear = numYear;

    const items = [...(byYear.get(yearKey) ?? [])].sort((a, b) => {
      const rankDiff = groupRank(a) - groupRank(b);
      if (rankDiff !== 0) return rankDiff;
      return asChartText(a.record.data.title).localeCompare(asChartText(b.record.data.title));
    });

    columns.push({
      yearKey,
      label: isUndated ? noYearLabel : yearKey,
      isUndated,
      gapBeforeYears,
      items,
    });
  }

  const legend = [...legendStats.values()].sort((a, b) => {
    if (colorBy === "scope") {
      const order = ["full", "abstract", "metadata", "unknown"];
      return order.indexOf(a.key) - order.indexOf(b.key);
    }
    if (colorBy === "screening") {
      const order = ["include", "unscreened", "exclude"];
      return order.indexOf(a.key) - order.indexOf(b.key);
    }
    if (a.key === "__unclassified__") return 1;
    if (b.key === "__unclassified__") return -1;
    return b.count - a.count || a.label.localeCompare(b.label);
  });

  return { columns, legend };
}

/**
 * Returns records in visual column-by-column brick order for synchronized j/k stepping.
 */
export function flattenBrickRecords(columns: YearBrickColumn[]): ResearchRecord[] {
  const out: ResearchRecord[] = [];
  for (const col of columns) {
    for (const item of col.items) out.push(item.record);
  }
  return out;
}

export interface YearCategoryBrickChartProps {
  records: ResearchRecord[];
  screenings: ResearchRecord[];
  locale?: Locale;
  title?: string;
  subtitle?: string;
  noYearLabel?: string;
  uncategorizedLabel?: string;
  selectedId?: string | null;
  shortCiteKeyMap?: Map<string, string>;
  colorBy?: BrickColorMode;
  onColorByChange?: (mode: BrickColorMode) => void;
  onSelectRecord: (record: ResearchRecord) => void;
}

interface BrickCopy {
  colorByLabel: string;
  modeCategory: string;
  modeScope: string;
  modeScreening: string;
  exportSvg: string;
  exportAria: string;
  legendAria: string;
  clearFilter: string;
  hoverHint: string;
  empty: string;
  gapLabel: (years: number) => string;
  papersLabel: (n: number) => string;
  defaultTitle: string;
  defaultSubtitle: string;
  noYearFallback: string;
}

const COPY: Record<Locale, BrickCopy> = {
  "zh-TW": {
    colorByLabel: "著色維度",
    modeCategory: "研究主題",
    modeScope: "閱讀深度",
    modeScreening: "篩選狀態",
    exportSvg: "匯出 SVG",
    exportAria: "匯出年份分佈積木圖 SVG",
    legendAria: "圖例篩選",
    clearFilter: "顯示全部",
    hoverHint: "點選或按方向鍵移動，Enter 檢視文獻詳情",
    empty: "尚無符合條件的文獻可供繪製年份積木圖。",
    gapLabel: (years: number) => `間隔 ${years} 年`,
    papersLabel: (n: number) => `${n} 篇`,
    defaultTitle: "文獻發表時間軸",
    defaultSubtitle: "依發表年份堆疊文獻積木；點選任一色塊檢視詳情。",
    noYearFallback: "年份未詳",
  },
  "zh-CN": {
    colorByLabel: "着色维度",
    modeCategory: "研究主题",
    modeScope: "阅读深度",
    modeScreening: "筛选状态",
    exportSvg: "导出 SVG",
    exportAria: "导出年份分布积木图 SVG",
    legendAria: "图例筛选",
    clearFilter: "显示全部",
    hoverHint: "点击或按方向键移动，Enter 查看文献详情",
    empty: "暂无符合条件的文献可用于绘制年份积木图。",
    gapLabel: (years: number) => `间隔 ${years} 年`,
    papersLabel: (n: number) => `${n} 篇`,
    defaultTitle: "文献发表时间轴",
    defaultSubtitle: "按发表年份堆叠文献积木；点击任意色块查看详情。",
    noYearFallback: "年份未详",
  },
  en: {
    colorByLabel: "Color by",
    modeCategory: "Category",
    modeScope: "Reading scope",
    modeScreening: "Screening",
    exportSvg: "Export SVG",
    exportAria: "Export Year x Category Brick Chart as SVG",
    legendAria: "Series legend",
    clearFilter: "Show all",
    hoverHint: "Click or use arrow keys to navigate; Enter opens paper details",
    empty: "No matching sources available for the brick timeline.",
    gapLabel: (years: number) => `${years}y gap`,
    papersLabel: (n: number) => `${n}`,
    defaultTitle: "Publication timeline",
    defaultSubtitle: "Stacked by publication year — click any brick to inspect.",
    noYearFallback: "n.d.",
  },
};

export function YearCategoryBrickChart({
  records,
  screenings,
  locale = "en",
  title,
  subtitle,
  noYearLabel,
  uncategorizedLabel,
  selectedId,
  shortCiteKeyMap,
  colorBy: controlledColorBy,
  onColorByChange,
  onSelectRecord,
}: YearCategoryBrickChartProps) {
  const c = pickLocale(locale, COPY);
  const [internalColorBy, setInternalColorBy] = useState<BrickColorMode>("category");
  const colorBy = controlledColorBy ?? internalColorBy;
  const setColorBy = (next: BrickColorMode) => {
    if (onColorByChange) onColorByChange(next);
    else setInternalColorBy(next);
  };
  const [hoveredGroup, setHoveredGroup] = useState<string | null>(null);
  const [lockedGroup, setLockedGroup] = useState<string | null>(null);
  const [previewRecordId, setPreviewRecordId] = useState<string | null>(null);
  const exportSvgRef = useRef<SVGSVGElement | null>(null);
  const brickRefs = useRef<Map<string, HTMLButtonElement>>(new Map());

  const { columns, legend } = useMemo(
    () =>
      buildYearBrickColumns(records, screenings, colorBy, {
        locale,
        noYearLabel,
        uncategorizedLabel,
        shortCiteKeyMap,
      }),
    [records, screenings, colorBy, locale, noYearLabel, uncategorizedLabel, shortCiteKeyMap],
  );

  const previewItem = useMemo(() => {
    if (!previewRecordId) return null;
    for (const col of columns) {
      const found = col.items.find((it) => it.record.id === previewRecordId);
      if (found) return found;
    }
    return null;
  }, [columns, previewRecordId]);

  const activeHighlight = hoveredGroup ?? lockedGroup;
  const maxHeightCount = useMemo(
    () => Math.max(1, ...columns.map((col) => col.items.length)),
    [columns],
  );

  const handleBrickKeyDown = (
    event: KeyboardEvent<HTMLButtonElement>,
    colIdx: number,
    rowIdx: number,
  ) => {
    let targetCol = colIdx;
    let targetRow = rowIdx;
    if (event.key === "ArrowUp") {
      targetRow = Math.max(0, rowIdx - 1);
    } else if (event.key === "ArrowDown") {
      targetRow = Math.min(columns[colIdx].items.length - 1, rowIdx + 1);
    } else if (event.key === "ArrowLeft") {
      targetCol = Math.max(0, colIdx - 1);
      targetRow = Math.min(rowIdx, columns[targetCol].items.length - 1);
    } else if (event.key === "ArrowRight") {
      targetCol = Math.min(columns.length - 1, colIdx + 1);
      targetRow = Math.min(rowIdx, columns[targetCol].items.length - 1);
    } else {
      return;
    }
    event.preventDefault();
    const nextItem = columns[targetCol]?.items[targetRow];
    if (nextItem) {
      brickRefs.current.get(nextItem.record.id)?.focus();
      setPreviewRecordId(nextItem.record.id);
    }
  };

  const resolvedTitle = title ?? c.defaultTitle;
  const resolvedSubtitle = subtitle ?? c.defaultSubtitle;

  // Offscreen clean SVG mirror for high-fidelity vector export
  const svgColWidth = 58;
  const svgGapWidth = 28;
  const svgBrickH = 18;
  const svgBrickGap = 4;
  const svgPadX = 28;
  const svgPadTop = 44;
  const svgPlotH = Math.max(120, maxHeightCount * (svgBrickH + svgBrickGap) + 12);
  let cursorX = svgPadX;
  const svgPlacedColumns = columns.map((col) => {
    if (col.gapBeforeYears > 0) cursorX += svgGapWidth;
    const x = cursorX;
    cursorX += svgColWidth;
    return { col, x };
  });
  const svgWidth = Math.max(480, cursorX + svgPadX);
  const svgHeight = svgPadTop + svgPlotH + 74;

  return (
    <div className="brick-chart-shell">
      <div className="brick-chart-header">
        <div>
          <h3>{resolvedTitle}</h3>
          <p className="brick-chart-sub">{resolvedSubtitle}</p>
        </div>
        <div className="brick-chart-controls">
          <div className="brick-color-switch" role="group" aria-label={c.colorByLabel}>
            {(
              [
                ["category", c.modeCategory],
                ["scope", c.modeScope],
                ["screening", c.modeScreening],
              ] as const
            ).map(([mode, label]) => (
              <button
                key={mode}
                type="button"
                className={colorBy === mode ? "is-active" : undefined}
                aria-pressed={colorBy === mode}
                onClick={() => {
                  setColorBy(mode);
                  setLockedGroup(null);
                  setHoveredGroup(null);
                }}
              >
                {label}
              </button>
            ))}
          </div>
          {columns.length > 0 && (
            <button
              type="button"
              className="button secondary small"
              aria-label={c.exportAria}
              onClick={() =>
                exportSvgElement(
                  exportSvgRef.current,
                  `research-hub-year-bricks-${colorBy}.svg`,
                  resolvedTitle,
                )
              }
            >
              {c.exportSvg}
            </button>
          )}
        </div>
      </div>

      {legend.length > 0 && (
        <div className="brick-legend" role="group" aria-label={c.legendAria}>
          {legend.map((entry) => {
            const isLocked = lockedGroup === entry.key;
            const isDimmed = activeHighlight !== null && activeHighlight !== entry.key;
            return (
              <button
                key={entry.key}
                type="button"
                className={`brick-legend-pill${isLocked ? " is-active" : ""}${
                  isDimmed ? " is-dimmed" : ""
                }`}
                aria-pressed={isLocked}
                onMouseEnter={() => setHoveredGroup(entry.key)}
                onMouseLeave={() => setHoveredGroup(null)}
                onFocus={() => setHoveredGroup(entry.key)}
                onBlur={() => setHoveredGroup(null)}
                onClick={() =>
                  setLockedGroup((cur) => (cur === entry.key ? null : entry.key))
                }
              >
                <span
                  className="brick-legend-swatch"
                  style={{ backgroundColor: entry.color }}
                  aria-hidden="true"
                />
                <span>{entry.label}</span>
                <span className="brick-legend-count">{entry.count}</span>
              </button>
            );
          })}
          {lockedGroup && (
            <button
              type="button"
              className="brick-legend-reset"
              onClick={() => setLockedGroup(null)}
            >
              {c.clearFilter}
            </button>
          )}
        </div>
      )}

      {columns.length > 0 ? (
        <>
          <div className="brick-columns-scroll">
            <div className="brick-columns-track">
              {columns.map((col, colIdx) => (
                <div key={col.yearKey} className="brick-column-unit">
                  {col.gapBeforeYears > 0 && (
                    <div className="brick-gap-marker" aria-hidden="true">
                      <span className="brick-gap-dots">⋯</span>
                      <span>{c.gapLabel(col.gapBeforeYears)}</span>
                    </div>
                  )}
                  <section
                    className={`brick-year-col${col.isUndated ? " is-undated" : ""}`}
                    aria-label={col.label}
                  >
                    <div className="brick-stack">
                      {col.items.map((item, rowIdx) => {
                        const isSelected = selectedId === item.record.id;
                        const isDimmed =
                          activeHighlight !== null && activeHighlight !== item.groupKey;
                        const paperTitle = asChartText(item.record.data.title);
                        return (
                          <button
                            key={item.record.id}
                            ref={(el) => {
                              if (el) brickRefs.current.set(item.record.id, el);
                              else brickRefs.current.delete(item.record.id);
                            }}
                            type="button"
                            data-source-id={item.record.id}
                            className={`brick-cell${isSelected ? " is-selected" : ""}${
                              isDimmed ? " is-dimmed" : ""
                            }`}
                            style={{
                              borderColor: item.color,
                              backgroundColor: `color-mix(in srgb, ${item.color} 18%, var(--white))`,
                            }}
                            title={`${item.citeKey} · ${paperTitle}`}
                            aria-label={`${item.citeKey} · ${col.label}: ${paperTitle} (${item.groupLabel}, ${scopeDisplayLabel(
                              item.scopeTone,
                              locale,
                            )})`}
                            onKeyDown={(ev) => handleBrickKeyDown(ev, colIdx, rowIdx)}
                            onMouseEnter={() => setPreviewRecordId(item.record.id)}
                            onFocus={() => setPreviewRecordId(item.record.id)}
                            onClick={() => {
                              setPreviewRecordId(item.record.id);
                              onSelectRecord(item.record);
                            }}
                          >
                            <span
                              className="brick-swatch"
                              style={{ backgroundColor: item.color }}
                              aria-hidden="true"
                            />
                            <span className="brick-glyph" aria-hidden="true">
                              {item.glyph}
                            </span>
                            <span className="brick-cite" dir="ltr">
                              {item.citeKey}
                            </span>
                          </button>
                        );
                      })}
                    </div>
                    <div className="brick-axis-foot">
                      <span className="brick-year-label">{col.label}</span>
                      <span className="brick-year-count">{c.papersLabel(col.items.length)}</span>
                    </div>
                  </section>
                </div>
              ))}
            </div>
          </div>

          <div className="brick-inspector-footer">
            {previewItem ? (
              <div className="brick-preview-row">
                <span
                  className="brick-preview-swatch"
                  style={{ backgroundColor: previewItem.color }}
                  aria-hidden="true"
                />
                <span className="brick-preview-key" dir="ltr">
                  {previewItem.citeKey}
                </span>
                <strong className="brick-preview-title">
                  {asChartText(previewItem.record.data.title)}
                </strong>
                <span className="brick-preview-meta">
                  {[
                    recordAuthorsLabel(previewItem.record.data.authors),
                    recordNumericYear(previewItem.record) ??
                      noYearLabel ??
                      c.noYearFallback,
                    previewItem.groupLabel,
                    `${previewItem.glyph} ${scopeDisplayLabel(previewItem.scopeTone, locale)}`,
                    screeningDisplayLabel(previewItem.screeningState, locale),
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </span>
              </div>
            ) : (
              <span className="brick-hover-hint">{c.hoverHint}</span>
            )}
          </div>

          <svg
            ref={exportSvgRef}
            className="sr-svg-export-source"
            width={svgWidth}
            height={svgHeight}
            viewBox={`0 0 ${svgWidth} ${svgHeight}`}
            aria-hidden="true"
          >
            <line
              x1={svgPadX}
              y1={svgPadTop + svgPlotH}
              x2={svgWidth - svgPadX}
              y2={svgPadTop + svgPlotH}
              stroke="var(--line-strong, #cbd5e1)"
              strokeWidth="1.5"
            />
            {svgPlacedColumns.map(({ col, x }) => (
              <g key={col.yearKey}>
                {col.gapBeforeYears > 0 && (
                  <text
                    x={x - svgGapWidth / 2 - 4}
                    y={svgPadTop + svgPlotH - 12}
                    textAnchor="middle"
                    fontSize="12"
                    fill="var(--muted, #64748b)"
                  >
                    ⋯
                  </text>
                )}
                {col.items.map((item, idx) => {
                  const y =
                    svgPadTop +
                    svgPlotH -
                    (col.items.length - idx) * (svgBrickH + svgBrickGap);
                  return (
                    <g key={item.record.id}>
                      <rect
                        x={x}
                        y={y}
                        width={svgColWidth - 6}
                        height={svgBrickH}
                        rx="4"
                        fill={item.color}
                        fillOpacity="0.22"
                        stroke={item.color}
                        strokeWidth="1.4"
                      />
                      <text
                        x={x + 4}
                        y={y + 13}
                        fontSize="12"
                        fontWeight="600"
                        fill="var(--ink, #0f172a)"
                      >
                        {`${item.glyph}${item.citeKey.slice(0, 5)}`}
                      </text>
                    </g>
                  );
                })}
                <text
                  x={x + (svgColWidth - 6) / 2}
                  y={svgPadTop + svgPlotH + 18}
                  textAnchor="middle"
                  fontSize="12"
                  fontWeight="600"
                  fill="var(--ink, #0f172a)"
                >
                  {col.label}
                </text>
                <text
                  x={x + (svgColWidth - 6) / 2}
                  y={svgPadTop + svgPlotH + 34}
                  textAnchor="middle"
                  fontSize="12"
                  fill="var(--muted, #64748b)"
                >
                  {col.items.length}
                </text>
              </g>
            ))}
            {legend.slice(0, 6).map((entry, lidx) => {
              const lx = svgPadX + lidx * Math.max(76, Math.floor((svgWidth - svgPadX * 2) / Math.max(1, Math.min(6, legend.length))));
              const ly = svgPadTop + svgPlotH + 54;
              return (
                <g key={`svg-legend-${entry.key}`}>
                  <rect x={lx} y={ly - 9} width="10" height="10" rx="2" fill={entry.color} />
                  <text x={lx + 14} y={ly} fontSize="12" fill="var(--ink, #0f172a)">
                    {`${entry.label.slice(0, 10)} (${entry.count})`}
                  </text>
                </g>
              );
            })}
          </svg>
        </>
      ) : (
        <p className="brick-empty-note">{c.empty}</p>
      )}
    </div>
  );
}
