/**
 * Small GitHub-flavored subset used by the Users Guide.
 *
 * The guide source is markdown (same idea as the QualSched guide). This parser
 * stays in-repo, like the changelog renderer, so the page does not take a
 * markdown dependency. It handles the constructs the guide actually uses:
 * ATX headings, paragraphs, nested lists, pipe tables, blockquotes, horizontal
 * rules, and inline bold / italic / code / links.
 *
 * Heading ids follow the usual slug rules so the contents links in the
 * markdown (`[Signing in](#signing-in)`) resolve.
 */

const INLINE_RE = /\*\*([^*]+)\*\*|\*([^*]+)\*|`([^`]+)`|\[([^\]]+)\]\(([^)]+)\)/g;

/** Plain-text slug for a heading. Punctuation is dropped; spaces become hyphens. */
export function slugify(raw) {
  const plain = String(raw)
    .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")
    .replace(/[*_`]/g, "");
  const base = plain
    .toLowerCase()
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "")
    .replace(/[^\p{L}\p{N}\s-]/gu, "")
    .trim()
    .replace(/\s+/g, "-")
    .replace(/-+/g, "-");
  return base || "section";
}

/** Inline spans: strings are text; objects are strong, em, code, or link. */
export function parseInline(text) {
  const out = [];
  const re = new INLINE_RE.constructor(INLINE_RE.source, "g");
  let last = 0;
  let m;
  while ((m = re.exec(text)) !== null) {
    if (m.index > last) out.push({ type: "text", text: text.slice(last, m.index) });
    if (m[1] !== undefined) out.push({ type: "strong", children: parseInline(m[1]) });
    else if (m[2] !== undefined) out.push({ type: "em", children: parseInline(m[2]) });
    else if (m[3] !== undefined) out.push({ type: "code", text: m[3] });
    else out.push({ type: "link", href: m[5], children: parseInline(m[4]) });
    last = re.lastIndex;
  }
  if (last < text.length) out.push({ type: "text", text: text.slice(last) });
  if (out.length === 0) out.push({ type: "text", text: "" });
  return out;
}

function matchList(line) {
  const m = /^(\s*)(?:[-*]|\d+\.)\s+(.+)$/.exec(line);
  if (!m) return null;
  return {
    indent: m[1].length,
    ordered: /^\s*\d+\./.test(line),
    text: m[2],
  };
}

function parseList(lines, start, minIndent) {
  const items = [];
  let i = start;
  let ordered = null;
  while (i < lines.length) {
    const raw = lines[i];
    if (!raw.trim()) break;
    const item = matchList(raw);
    if (!item || item.indent < minIndent) break;
    if (item.indent > minIndent) {
      if (!items.length) break;
      const child = parseList(lines, i, item.indent);
      items[items.length - 1].children = child.block;
      i = child.next;
      continue;
    }
    if (ordered === null) ordered = item.ordered;
    // Indented wrap-continuations stay on this item. A nested marker does not.
    const chunks = [item.text];
    i++;
    while (i < lines.length && /^\s+\S/.test(lines[i]) && !matchList(lines[i])) {
      chunks.push(lines[i].trim());
      i++;
    }
    items.push({ inlines: parseInline(chunks.join(" ")), children: null });
  }
  return {
    block: { type: "list", ordered: !!ordered, items },
    next: i,
  };
}

function splitRow(line) {
  let s = line.trim();
  if (s.startsWith("|")) s = s.slice(1);
  if (s.endsWith("|")) s = s.slice(0, -1);
  return s.split("|").map((cell) => parseInline(cell.trim()));
}

function isSeparator(line) {
  return /^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(line.trim());
}

function parseTable(tableLines) {
  const rows = tableLines.filter((line) => !isSeparator(line)).map(splitRow);
  const headers = rows[0] || [];
  return { type: "table", headers, rows: rows.slice(1) };
}

function isStructural(line) {
  const t = line.trim();
  return (
    /^#{1,4}\s+/.test(t) ||
    /^---+$/.test(t) ||
    matchList(line) !== null ||
    t.startsWith("|") ||
    t.startsWith(">")
  );
}

/**
 * Parse guide markdown into blocks:
 * heading, paragraph, list, table, blockquote, hr.
 * Heading `id`s are unique (`section`, then `section-1`, …).
 */
export function parseGuide(markdown) {
  const lines = String(markdown).replace(/^\uFEFF/, "").replace(/\r\n/g, "\n").split("\n");
  const blocks = [];
  const seen = new Map();
  let i = 0;

  const takeId = (raw) => {
    const base = slugify(raw);
    const n = seen.get(base) || 0;
    seen.set(base, n + 1);
    return n === 0 ? base : `${base}-${n}`;
  };

  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i++;
      continue;
    }

    const heading = /^(#{1,4})\s+(.+)$/.exec(line.trim());
    if (heading) {
      blocks.push({
        type: "heading",
        level: heading[1].length,
        id: takeId(heading[2]),
        inlines: parseInline(heading[2].trim()),
      });
      i++;
      continue;
    }

    if (/^---+$/.test(line.trim())) {
      blocks.push({ type: "hr" });
      i++;
      continue;
    }

    if (line.trim().startsWith("|")) {
      const tableLines = [];
      while (i < lines.length && lines[i].trim().startsWith("|")) {
        tableLines.push(lines[i]);
        i++;
      }
      blocks.push(parseTable(tableLines));
      continue;
    }

    if (line.trim().startsWith(">")) {
      const parts = [];
      while (i < lines.length && lines[i].trim().startsWith(">")) {
        parts.push(lines[i].trim().replace(/^>\s?/, ""));
        i++;
      }
      blocks.push({ type: "blockquote", inlines: parseInline(parts.join(" ")) });
      continue;
    }

    if (matchList(line)) {
      const parsed = parseList(lines, i, matchList(line).indent);
      blocks.push(parsed.block);
      i = parsed.next;
      continue;
    }

    const para = [line.trim()];
    i++;
    while (i < lines.length && lines[i].trim() && !isStructural(lines[i])) {
      para.push(lines[i].trim());
      i++;
    }
    blocks.push({ type: "paragraph", inlines: parseInline(para.join(" ")) });
  }

  return blocks;
}

/** Every heading id, in document order. */
export function headingIds(blocks) {
  return blocks.filter((b) => b.type === "heading").map((b) => b.id);
}
