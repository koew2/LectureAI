// Keep the viewer, voice, search and map on the same small Markdown vocabulary.
// Neither the author's text nor the translator's output is parsed as HTML.
import { node } from "./study-tools.js";

const blockPrefix = /^(#{1,6}|[-*+]|\d+[.)])\s+/;

function inlineRuns(body) {
  return body.split(/((?<![\p{L}\p{N}_)])\*\*[^*]+\*\*|(?<![\p{L}\p{N}_)])==(?:[^=]|=(?!=))+==|`[^`]+`)/gu).map((part, index) => {
    if (index % 2 === 0) return { tag: "", text: part };
    if (part.startsWith("**") && part.endsWith("**") && part.length > 4)
      return { tag: "strong", text: part.slice(2, -2) };
    if (part.startsWith("==") && part.endsWith("==") && part.length > 4)
      return { tag: "mark", text: part.slice(2, -2) };
    if (part.startsWith("`") && part.endsWith("`") && part.length > 2)
      return { tag: "code", text: part.slice(1, -1) };
    return { tag: "", text: part };
  }).filter(run => run.text);
}

function literalBlock(raw) {
  return { depth: 0, list: "", runs: [{ tag: "", text: raw }], raw, text: raw };
}

// One block per visible row keeps search, speech and map targets in sync.
// Never format a valid prefix of a broken or oversized table.
function tableRows(lines) {
  if (lines.length < 3 || lines.length > 102) return null;
  const data = [];
  for (const raw of lines) {
    const line = raw.trim();
    if (!line.startsWith("|") || !line.endsWith("|") || line.includes("\\|")) return null;
    const cells = line.slice(1, -1).split("|", 11).map(value => value.trim());
    if (cells.length < 2 || cells.length > 10 || !cells.some(Boolean) ||
        (data.length && cells.length !== data[0].length)) return null;
    const limit = data.length ? 4096 : 256;
    if (cells.some(value => value.length > limit && Array.from(value).length > limit)) return null;
    data.push(cells);
  }
  if (!data[1].every(value => /^:?-{3,}:?$/.test(value))) return null;
  const align = data[1].map(value => {
    if (!value.endsWith(":")) return "left";
    return value.startsWith(":") ? "center" : "right";
  });
  const rows = [];
  const labels = [];
  for (const [index, values] of data.entries()) {
    if (index === 1) continue;
    const cells = values.map(value => inlineRuns(value));
    const visible = cells.map(runs => runs.map(run => run.text).join(""));
    const heading = index === 0;
    if (heading) labels.push(...visible);
    const reading = visible.map((text, col) => !text || heading || !col || !labels[col]
      ? text : labels[col] + " — " + text).filter(Boolean).join(". ");
    rows.push({
      raw: lines[index], depth: 0, list: "", runs: [], text: visible.filter(Boolean).join(" "),
      table: { heading, align, cells, reading },
    });
  }
  return rows;
}

export function noteBlocks(markdown) {
  const blocks = [];
  const lines = markdown.split(/\r?\n/);
  const pipe = line => line.startsWith("|") || line.endsWith("|");
  for (let index = 0; index < lines.length;) {
    const raw = lines[index++];
    const line = raw.trim();
    if (!line) continue;
    if (pipe(line)) {
      const start = index - 1;
      while (index < lines.length && pipe(lines[index].trim())) index++;
      const group = lines.slice(start, index);
      const table = tableRows(group);
      if (table) blocks.push(...table);
      else for (const text of group) blocks.push(literalBlock(text));
      continue;
    }
    const prefix = line.match(blockPrefix);
    const marker = prefix?.[1] || "";
    const depth = marker.startsWith("#") ? marker.length : 0;
    const list = !marker || depth ? "" : /^\d/.test(marker) ? "ol" : "ul";
    const runs = inlineRuns(line.slice(prefix?.[0].length || 0));
    blocks.push({ depth, list, runs, raw, text: runs.map((part) => part.text).join("") });
  }
  return blocks;
}

// Recovered AI outlines contain the same bullets as the player's key points.
// Split the original string before parsing so a multiline point keeps one cue.
export function noteSections(markdown, points = []) {
  const text = markdown.replace(/\r\n/g, "\n").trimEnd();
  // Source excerpts retain line wraps. The corresponding bullet can be on
  // a single line after normalisation by a model or the document reader.
  const outline = [points, points.map(point => point.trim().replace(/\s+/gu, " "))]
    .map(values => values.map(point => "- " + point).join("\n").replace(/\r\n/g, "\n"))
    .find(value => value && (text === value || text.endsWith("\n" + value)));
  const body = noteBlocks(outline ? text.slice(0, -outline.length) : text);
  if (!outline) return { body, blocks: body };
  const cues = points.map(point => ({ ...literalBlock(point), raw: "- " + point }));
  return { body, blocks: body.concat(cues) };
}

function appendRuns(host, runs) {
  for (const { tag, text } of runs) host.append(tag ? node(tag, text) : text);
}

export function renderNotes(host, blocks) {
  const body = document.createDocumentFragment();
  let list, tableBody;
  const rows = blocks.map(({ depth, list: type, runs, table }) => {
    if (!type) list = null;
    else if (list?.localName !== type) list = body.appendChild(node(type));
    if (table) {
      const row = node("tr");
      if (table.heading) {
        const region = node("div", undefined, "note-table-scroll");
        region.tabIndex = 0;
        region.setAttribute("role", "region");
        region.setAttribute("aria-label", table.reading.length <= 160
          ? "Таблица. " + table.reading : "Таблица конспекта");
        const grid = node("table", undefined, "note-table");
        const head = node("thead");
        head.append(row);
        tableBody = node("tbody");
        grid.append(head, tableBody);
        region.append(grid);
        body.append(region);
      } else tableBody.append(row);
      table.cells.forEach((parts, col) => {
        const cell = node(table.heading ? "th" : "td");
        if (table.heading) cell.setAttribute("scope", "col");
        cell.className = "note-align-" + table.align[col];
        cell.dir = "auto";
        appendRuns(cell, parts);
        row.append(cell);
      });
      return row;
    }
    const tag = depth ? "h" + Math.min(depth + 3, 6) : type ? "li" : "p";
    const row = node(tag);
    row.dir = "auto";
    appendRuns(row, runs);
    return (list || body).appendChild(row);
  });
  host.replaceChildren(body);
  return rows;
}

// Work on the selected lines for block styles and on just the selected words for marks.
export function styleSelection(value, start, end, marker) {
  const inline = marker === "**" || marker === "==";
  if (inline && start === end) {
    const placeholder = "текст";
    const added = marker + placeholder + marker;
    return { start, end, added, from: start + 2, to: start + 2 + placeholder.length };
  }
  if (!inline) {
    start = value.slice(0, start).lastIndexOf("\n") + 1;
    if (end > start && value[end - 1] === "\n") end--;
    const newline = value.indexOf("\n", end);
    end = newline < 0 ? value.length : newline;
  } else {
    const around = value.slice(Math.max(start - 2, 0), start);
    if (["**", "=="].includes(around) && value.slice(end, end + 2) === around) {
      start -= 2;
      end += 2;
    }
  }
  const lines = value.slice(start, end).split("\n");
  const added = lines.map((line, i) => {
    if (lines.length > 1 && !line.trim()) return line;
    const prefix = line.match(blockPrefix)?.[0] || "";
    const body = line.slice(prefix.length);
    if (inline) {
      // The export formats use a single inline style per run, so switch
      // between bold and highlighting without nesting visible delimiters.
      if (/^(?:\*\*[^*]+\*\*|==(?:[^=]|=(?!=))+==)$/.test(body)) {
        const next = body.startsWith(marker) ? "" : marker;
        return prefix + next + body.slice(2, -2) + next;
      }
      return prefix + marker + body + marker;
    }
    if (prefix.trim() === marker || (marker === "1." && /^\d/.test(prefix))) return body;
    return (marker === "1." ? (i + 1) + "." : marker) + " " + body;
  }).join("\n");
  const to = start + added.length;
  return { start, end, added, from: start === end ? to : start, to };
}

// The browser counts UTF-16 code units. A deep link may arrive with an
// invalid range, including a boundary halfway through an emoji.
export function matchRange(text, query) {
  const phrase = typeof query === "string";
  const offset = phrase ? text.toLowerCase().indexOf(query.toLowerCase()) : query.offset;
  const length = query.length;
  if (!Number.isSafeInteger(offset) || !Number.isSafeInteger(length) ||
      offset < 0 || length <= 0 || offset + length > text.length) return null;
  const cutsCharacter = index => index > 0 && text.codePointAt(index - 1) > 0xffff;
  if (cutsCharacter(offset) || cutsCharacter(offset + length)) return null;
  return { offset, length };
}

// Find a phrase or a precise excerpt across several formatted runs. Mark
// only matched text nodes, so the surrounding tags and source stay intact.
export function focusRow(row, query = "") {
  if (!row) return false;
  // Table cells have no separating DOM text node. The server and noteBlocks
  // insert one space between nonempty cells for phrase searches.
  const cells = row.localName === "tr" ? [...row.cells].filter(cell => cell.textContent) : [row];
  const range = query && matchRange(cells.map(cell => cell.textContent).join(" "), query);
  if (!range && typeof query !== "string") return false;
  let first;
  if (range) {
    const { offset: start, length } = range;
    let offset = 0;
    for (const cell of cells) {
      const walker = document.createTreeWalker(cell, NodeFilter.SHOW_TEXT);
      const pieces = [];
      for (let text; (text = walker.nextNode());) pieces.push(text);
      for (const part of pieces) {
        const left = Math.max(start - offset, 0);
        const right = Math.min(start + length - offset, part.length);
        offset += part.length;
        if (left >= right) continue;
        const target = part.splitText(left);
        target.splitText(right - left);
        const mark = node("mark", target.data, "note-hit");
        target.replaceWith(mark);
        first ||= mark;
      }
      offset++;
    }
  } else row.classList.add("note-target");
  row.tabIndex = -1;
  row.focus({ preventScroll: true });
  (first || row).scrollIntoView({ block: "center", behavior: "instant" });
  return true;
}
