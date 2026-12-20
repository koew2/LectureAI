import { button, node } from "./study-tools.js";

// Headings supply the hierarchy. For a short or unstructured summary use the
// lecture's key points, or sentences when viewing a translation without them.
export function topicMap(blocks, filename, points = []) {
  const title = blocks[0]?.depth === 1 ? blocks[0].text : "";
  const root = title || filename?.replace(/\.[^.]+$/, "") || "Тема лекции";
  const rows = blocks.map((block, index) => ({
    ...block, index, text: block.table?.reading || block.text,
  })).slice(title ? 1 : 0);
  const branches = [];
  const depth = rows.reduce((min, row) => row.depth ? Math.min(min, row.depth) : min, Infinity);
  let branch;
  for (const row of rows) {
    if (row.depth === depth) {
      branch = { ...row, children: [] };
      branches.push(branch);
    } else if (branch && !row.table?.heading) {
      const emphasis = row.runs.find((run) => ["mark", "strong"].includes(run.tag));
      const text = emphasis?.text || row.text;
      branch.children.push({ text, index: row.index, priority: row.depth ? 2 : emphasis ? 1 : 0 });
    }
  }
  let shortened = false;
  if (!branches.length) {
    const items = points.length && rows.length < 2
      ? points.map((text, point) => ({ text, point }))
      : rows.length < 2
        ? (rows[0]?.text.split(/(?<=[.!?…])\s+/) || []).map((text) => ({ text, index: rows[0].index }))
        : rows;
    for (const item of items) {
      const pair = /^(.{2,48}?)(?:[.:]\s+|\s+[—–]\s+)(.+)$/u.exec(item.text);
      branches.push({
        ...item, text: pair?.[1] || item.text,
        children: pair ? [{ ...item, text: pair[2] }] : [],
      });
    }
  }
  // Keep the overview readable even with a long list of examples per chapter.
  for (const topic of branches) {
    if (topic.children.length <= 4) continue;
    shortened = true;
    topic.children = topic.children.sort((a, b) => b.priority - a.priority)
      .slice(0, 4).sort((a, b) => a.index - b.index);
  }
  return { root, branches: branches.slice(0, 50), shortened: shortened || branches.length > 50 };
}

function caption(text, limit) {
  const letters = Array.from(text);
  if (letters.length <= limit) return text;
  const cut = letters.slice(0, limit).join("");
  return (cut.lastIndexOf(" ") > limit / 2 ? cut.slice(0, cut.lastIndexOf(" ")) : cut) + "…";
}

export function showTopicMap(host, map, follow) {
  const dialog = node("dialog", undefined, "note-map");
  dialog.setAttribute("aria-label", "Интеллект-карта");
  const header = node("header");
  const tree = node("div", undefined, "note-tree");
  const collapse = button("Только темы", () => {
    const compact = tree.classList.toggle("note-compact");
    collapse.textContent = compact ? "Показать связи" : "Только темы";
  }, "text-link");
  collapse.hidden = !map.branches.some((branch) => branch.children.length);
  const close = button("×", () => dialog.close(), "close");
  close.setAttribute("aria-label", "Закрыть карту");
  header.append(node("h3", "Интеллект-карта"), collapse, close);
  const hint = node("small", (map.shortened ? "Показаны основные темы. " : "") +
    "Выбери тему, чтобы перейти к ней в конспекте.");
  function link(item, kind, limit) {
    const jump = button(caption(item.text, limit), () => {
      dialog.close();
      follow(item);
    }, kind);
    jump.title = item.text;
    jump.dir = "auto";
    return jump;
  }
  tree.append(link({ text: map.root, index: 0 }, "note-root", 68));
  const topics = node("div", undefined, "note-topics");
  for (const topic of map.branches) {
    const branch = node("div", undefined, "note-branch");
    branch.append(link(topic, "note-topic", 70));
    if (topic.children.length) {
      const leaves = node("div", undefined, "note-leaves");
      for (const child of topic.children) leaves.append(link(child, "note-leaf", 106));
      branch.append(leaves);
    }
    topics.append(branch);
  }
  tree.append(topics);
  dialog.append(header, hint, tree);
  host.append(dialog);
  dialog.addEventListener("close", () => dialog.remove(), { once: true });
  dialog.showModal();
}
