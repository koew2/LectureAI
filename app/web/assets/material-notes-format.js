// Keep the viewer, voice, search and map on the same small Markdown vocabulary.
// Neither the author's text nor the translator's output is parsed as HTML.
import { node } from "./study-tools.js";

const blockPrefix = /^(#{1,6}|[-*+]|\d+[.)])\s+/;

export function noteBlocks(markdown) {
  const blocks = [];
  for (const raw of markdown.split("\n")) {
    const line = raw.trim();
    if (!line) continue;
    const prefix = line.match(blockPrefix);
    const marker = prefix?.[1] || "";
    const depth = marker.startsWith("#") ? marker.length : 0;
    const list = !marker || depth ? "" : /^\d/.test(marker) ? "ol" : "ul";
    const body = line.slice(prefix?.[0].length || 0);
    const runs = body.split(/(\*\*[^*]+\*\*|==(?:[^=]|=(?!=))+==|`[^`]+`)/g).filter(Boolean).map((part) => {
      if (part.startsWith("**") && part.endsWith("**") && part.length > 4)
        return { tag: "strong", text: part.slice(2, -2) };
      if (part.startsWith("==") && part.endsWith("==") && part.length > 4)
        return { tag: "mark", text: part.slice(2, -2) };
      if (part.startsWith("`") && part.endsWith("`") && part.length > 2)
        return { tag: "code", text: part.slice(1, -1) };
      return { tag: "", text: part };
    });
    blocks.push({ depth, list, runs, raw, text: runs.map((part) => part.text).join("") });
  }
  return blocks;
}

export function renderNotes(host, blocks) {
  const body = document.createDocumentFragment();
  let list;
  const rows = blocks.map(({ depth, list: type, runs }) => {
    if (!type) list = null;
    else if (list?.localName !== type) list = body.appendChild(node(type));
    const tag = depth ? "h" + Math.min(depth + 3, 6) : type ? "li" : "p";
    const row = node(tag);
    row.dir = "auto";
    for (const { tag, text } of runs) row.append(tag ? node(tag, text) : text);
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

// Find a phrase even when it spans several formatted runs. Mark only matched
// text nodes, so adjacent tags and the original source remain intact.
export function focusRow(row, query = "") {
  if (!row) return false;
  const start = query ? row.textContent.toLowerCase().indexOf(query.toLowerCase()) : -1;
  let first;
  if (start >= 0) {
    const walker = document.createTreeWalker(row, NodeFilter.SHOW_TEXT);
    const pieces = [];
    for (let text; (text = walker.nextNode());) pieces.push(text);
    let offset = 0;
    for (const part of pieces) {
      const left = Math.max(start - offset, 0);
      const right = Math.min(start + query.length - offset, part.length);
      offset += part.length;
      if (left >= right) continue;
      const target = part.splitText(left);
      target.splitText(right - left);
      const mark = node("mark", target.data, "note-hit");
      target.replaceWith(mark);
      first ||= mark;
    }
  } else row.classList.add("note-target");
  row.tabIndex = -1;
  row.focus({ preventScroll: true });
  (first || row).scrollIntoView({ block: "center", behavior: "instant" });
  return true;
}
