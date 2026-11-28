// brief_to_docx.js — convert a research-design-helper design_brief (.md) to a styled Word document (.docx)
//
// Sister script to skills/gap-to-topic/scripts/dossier_to_docx.js — Markdown -> Word converter,
// default stem "design_brief" (Stage 3b design brief artifact).
//
// Prerequisite: npm install -g docx   (or: cd scripts && npm install docx  for local)
//
// Usage:
//   node brief_to_docx.js [stem-or-path] [--no-toc]
//
//   stem-or-path  Stem name ("design_brief") relative to cwd, OR an absolute path
//                 (with or without .md/.docx extension — the script adds them).
//                 Default: "design_brief"
//   --no-toc      Skip the Table of Contents field (avoid empty Word TOC on short docs).

const fs = require("fs");
const path = require("path");
const {
  Document, Packer, Paragraph, TextRun, Table, TableRow, TableCell,
  AlignmentType, LevelFormat, TableOfContents, HeadingLevel, BorderStyle,
  WidthType, ShadingType, PageBreak,
} = require("docx");

// ---- argument parsing ----
const NOTOC = process.argv.includes("--no-toc");
const ARG = process.argv.slice(2).find((a) => !a.startsWith("--")) || "design_brief";
const stem = ARG.replace(/\.(md|docx)$/i, "");

const isAbs = path.isAbsolute(stem) || stem.includes("/") || stem.includes("\\");
const SRC = isAbs ? path.resolve(stem + ".md") : path.resolve(process.cwd(), stem + ".md");
const OUT = isAbs ? path.resolve(stem + ".docx") : path.resolve(process.cwd(), stem + ".docx");

const CONTENT_W = 9360;

if (!fs.existsSync(SRC)) {
  console.error("ERROR: source file not found:", SRC);
  process.exit(1);
}

const rawText = fs.readFileSync(SRC, "utf8").replace(/\r\n/g, "\n");
// Strip leading YAML frontmatter before parsing Markdown blocks.
const bodyText = rawText.replace(/^---\n[\s\S]*?\n---\n?/, "");
const HAS_CJK = /[\u4e00-\u9fff\u3040-\u30ff]/.test(bodyText);
const FONT = (/\.zh|zh-|zh_|-tw|-cn/i.test(stem) || HAS_CJK) ? "Microsoft JhengHei" : "Arial";

// ---- inline markdown -> TextRun[] ----
function parseInline(text, base = {}) {
  const runs = [];
  const re = /(\*\*[^*]+\*\*|`[^`]+`|\[([^\]]+)\]\(([^)]+)\)|\*[^*\n]+\*|(?<=^|[\s(])_[^_\n]+_(?=$|[\s.,;:!?)]))/g;
  let last = 0, m;
  while ((m = re.exec(text))) {
    if (m.index > last) runs.push(new TextRun({ text: text.slice(last, m.index), ...base }));
    const t = m[0];
    if (t.startsWith("**")) {
      runs.push(new TextRun({ text: t.slice(2, -2), bold: true, ...base }));
    } else if (t.startsWith("`")) {
      const codeText = t.slice(1, -1);
      const codeFont = /[\u4e00-\u9fff\u3040-\u30ff]/.test(codeText) ? FONT : "Consolas";
      runs.push(new TextRun({ text: codeText, font: codeFont, size: 19, ...base }));
    } else if (t.startsWith("[")) {
      const label = m[2];
      const url = m[3];
      const combined = label === url ? label : `${label} (${url})`;
      runs.push(new TextRun({ text: combined, underline: {}, color: "1F3B5B", ...base }));
    } else if (t.startsWith("*") || t.startsWith("_")) {
      runs.push(new TextRun({ text: t.slice(1, -1), italics: true, ...base }));
    }
    last = re.lastIndex;
  }
  if (last < text.length) runs.push(new TextRun({ text: text.slice(last), ...base }));
  if (!runs.length) runs.push(new TextRun({ text: "", ...base }));
  return runs;
}

// ---- block parser ----
const lines = bodyText.split("\n");
const blocks = [];
let i = 0;
function lastBlock() { return blocks[blocks.length - 1]; }
while (i < lines.length) {
  const ln = lines[i];
  const t = ln.trim();
  if (t.startsWith("```")) {
    const codeLines = [];
    i++;
    while (i < lines.length && !lines[i].trim().startsWith("```")) {
      codeLines.push(lines[i]);
      i++;
    }
    if (i < lines.length) i++;
    blocks.push({ type: "code", text: codeLines.join("\n") });
    continue;
  }
  if (/^#{1,3}\s/.test(t)) {
    const level = t.match(/^#+/)[0].length;
    blocks.push({ type: "h", level, text: t.replace(/^#+\s/, "") });
    i++; continue;
  }
  if (t === "---") { blocks.push({ type: "hr" }); i++; continue; }
  if (t === "") { blocks.push({ type: "blank" }); i++; continue; }
  if (t.startsWith(">")) {
    const buf = [];
    while (i < lines.length && lines[i].trim().startsWith(">")) {
      buf.push(lines[i].trim().replace(/^>\s?/, "")); i++;
    }
    blocks.push({ type: "note", text: buf.join(" ").replace(/\s+/g, " ").trim() });
    continue;
  }
  if (t.startsWith("|")) {
    const rows = [];
    while (i < lines.length && lines[i].trim().startsWith("|")) {
      const cells = lines[i].trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map(c => c.trim());
      const isSep = cells.length > 0 && cells.every(c => /^:?-+:?$/.test(c));
      if (!isSep) rows.push(cells);
      i++;
    }
    blocks.push({ type: "table", rows });
    continue;
  }
  if (/^[-*]\s/.test(t)) {
    let txt = t.slice(2);
    i++;
    while (i < lines.length && /^\s{2,}\S/.test(lines[i])) { txt += " " + lines[i].trim(); i++; }
    const lb = lastBlock();
    if (lb && lb.type === "list") lb.items.push(txt);
    else blocks.push({ type: "list", items: [txt] });
    continue;
  }
  if (/^\d+\.\s/.test(t)) {
    let txt = t.replace(/^\d+\.\s+/, "");
    i++;
    while (i < lines.length && /^\s{2,}\S/.test(lines[i])) { txt += " " + lines[i].trim(); i++; }
    const lb = lastBlock();
    if (lb && lb.type === "olist") lb.items.push(txt);
    else blocks.push({ type: "olist", items: [txt] });
    continue;
  }
  // normal paragraph (join wrapped lines until blank / marker)
  let txt = t;
  i++;
  while (i < lines.length) {
    const nx = lines[i], nt = nx.trim();
    if (
      nt === "" || nt === "---" || /^#{1,3}\s/.test(nt) ||
      nt.startsWith("|") || nt.startsWith(">") || /^[-*]\s/.test(nt) ||
      /^\d+\.\s/.test(nt) || nt.startsWith("```")
    ) break;
    txt += " " + nt; i++;
  }
  blocks.push({ type: "p", text: txt });
}

// ---- render ----
const border = { style: BorderStyle.SINGLE, size: 1, color: "BFBFBF" };
const borders = {
  top: border, bottom: border, left: border, right: border,
  insideHorizontal: border, insideVertical: border,
};
const colWidths = (n) => {
  if (n === 2) return [2400, 6960];
  if (n === 4) return [1000, 2790, 3570, 2000];
  if (n === 5) return [560, 3960, 560, 1480, 2800];
  const w = Math.floor(CONTENT_W / n); return Array(n).fill(w);
};

function isVerdictScorecardHeader(headers) {
  const joined = headers.join(" ").toLowerCase();
  return /\b(verdict|score|gate)\b/.test(joined) || /裁決|分數|閘門/.test(headers.join(" "));
}

function cellFill(r, cell, verdictShading) {
  if (r === 0) return "1F3B5B"; // header dark blue
  if (!verdictShading) return "FFFFFF";
  const lc = cell.toLowerCase();
  if (/do not pursue/.test(lc)) return "F4DEDE";
  if (/worth pursuing/.test(lc) && /only if/.test(lc)) return "FFF4D6";
  if (/worth pursuing/.test(lc)) return "E2F0DA";
  if (/not assessed/.test(lc)) return "EEEEEE";
  if (/不予推進/.test(cell)) return "F4DEDE";
  if (/值得推進/.test(cell) && /只|須|待決|條件/.test(cell)) return "FFF4D6";
  if (/值得推進/.test(cell)) return "E2F0DA";
  if (/未評估/.test(cell)) return "EEEEEE";
  return "FFFFFF";
}

function mkTable(rows) {
  const n = rows[0].length;
  const cw = colWidths(n);
  const verdictShading = isVerdictScorecardHeader(rows[0]);
  return new Table({
    width: { size: CONTENT_W, type: WidthType.DXA },
    columnWidths: cw,
    rows: rows.map((cells, r) => new TableRow({
      tableHeader: r === 0,
      children: cells.map((cell, c) => new TableCell({
        borders,
        width: { size: cw[c], type: WidthType.DXA },
        shading: { fill: cellFill(r, cell, verdictShading), type: ShadingType.CLEAR },
        margins: { top: 70, bottom: 70, left: 110, right: 110 },
        children: [new Paragraph({
          spacing: { before: 20, after: 20 },
          children: parseInline(cell, r === 0 ? { bold: true, color: "FFFFFF", size: 19 } : { size: 19 }),
        })],
      })),
    })),
  });
}

function pushToc(target) {
  target.push(new Paragraph({ heading: HeadingLevel.HEADING_2, children: [new TextRun("Contents")] }));
  target.push(new TableOfContents("Table of Contents", { hyperlink: true, headingStyleRange: "1-3" }));
  target.push(new Paragraph({ children: [new PageBreak()] }));
}

const children = [];
let tocInserted = false;
for (const b of blocks) {
  if (b.type === "blank" || b.type === "hr") continue;
  if (b.type === "h") {
    const hl = b.level === 1 ? HeadingLevel.HEADING_1 : b.level === 2 ? HeadingLevel.HEADING_2 : HeadingLevel.HEADING_3;
    children.push(new Paragraph({ heading: hl, children: parseInline(b.text) }));
    if (!tocInserted && !NOTOC && b.level === 1) {
      tocInserted = true;
      pushToc(children);
    }
  } else if (b.type === "note") {
    children.push(new Paragraph({
      spacing: { before: 60, after: 120 },
      indent: { left: 360 },
      border: { left: { style: BorderStyle.SINGLE, size: 12, color: "B0B0B0", space: 12 } },
      children: parseInline(b.text, { italics: true, color: "5A5A5A", size: 19 }),
    }));
  } else if (b.type === "code") {
    for (const line of b.text.split("\n")) {
      const lineFont = /[\u4e00-\u9fff\u3040-\u30ff]/.test(line) ? FONT : "Consolas";
      children.push(new Paragraph({
        spacing: { before: 20, after: 20 },
        indent: { left: 360 },
        children: [new TextRun({ text: line || " ", font: lineFont, size: 18 })],
      }));
    }
  } else if (b.type === "p") {
    children.push(new Paragraph({ spacing: { before: 80, after: 80 }, children: parseInline(b.text) }));
  } else if (b.type === "list") {
    for (const it of b.items) {
      children.push(new Paragraph({
        numbering: { reference: "bullets", level: 0 },
        spacing: { before: 40, after: 40 },
        children: parseInline(it),
      }));
    }
  } else if (b.type === "olist") {
    for (const it of b.items) {
      children.push(new Paragraph({
        numbering: { reference: "ordered", level: 0 },
        spacing: { before: 40, after: 40 },
        children: parseInline(it),
      }));
    }
  } else if (b.type === "table") {
    children.push(new Paragraph({ spacing: { before: 80, after: 80 }, children: [] }));
    children.push(mkTable(b.rows));
    children.push(new Paragraph({ spacing: { after: 80 }, children: [] }));
  }
}

const doc = new Document({
  styles: {
    default: { document: { run: { font: FONT, size: 22 } } },
    paragraphStyles: [
      { id: "Heading1", name: "Heading 1", basedOn: "Normal", next: "Normal", quickFormat: true,
        run: { size: 34, bold: true, font: FONT, color: "1F3B5B" },
        paragraph: { spacing: { before: 240, after: 200 }, outlineLevel: 0 } },
      { id: "Heading2", name: "Heading 2", basedOn: "Normal", next: "Normal", quickFormat: true,
        run: { size: 27, bold: true, font: FONT, color: "1F3B5B" },
        paragraph: { spacing: { before: 260, after: 120 }, outlineLevel: 1 } },
      { id: "Heading3", name: "Heading 3", basedOn: "Normal", next: "Normal", quickFormat: true,
        run: { size: 23, bold: true, font: FONT, color: "2E2E2E" },
        paragraph: { spacing: { before: 160, after: 60 }, outlineLevel: 2 } },
    ],
  },
  numbering: {
    config: [
      { reference: "bullets",
        levels: [{ level: 0, format: LevelFormat.BULLET, text: "•", alignment: AlignmentType.LEFT,
          style: { paragraph: { indent: { left: 420, hanging: 280 } } } }] },
      { reference: "ordered",
        levels: [{ level: 0, format: LevelFormat.DECIMAL, text: "%1.", alignment: AlignmentType.LEFT,
          style: { paragraph: { indent: { left: 420, hanging: 280 } } } }] },
    ],
  },
  sections: [{
    properties: {
      page: {
        size: { width: 12240, height: 15840 },
        margin: { top: 1440, right: 1440, bottom: 1440, left: 1440 },
      },
    },
    children,
  }],
});

Packer.toBuffer(doc).then(buf => {
  fs.writeFileSync(OUT, buf);
  console.log("WROTE", OUT, buf.length, "bytes");
}).catch(err => {
  console.error("ERROR generating docx:", err.message);
  process.exit(1);
});
