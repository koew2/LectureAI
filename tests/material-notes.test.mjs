import assert from "node:assert/strict";
import test from "node:test";
import { noteBlocks, styleSelection } from "../app/web/assets/material-notes-format.js";
import { topicMap } from "../app/web/assets/material-notes-map.js";
import { speechChunks } from "../app/web/assets/material-notes-speech.js";
import { clearNotesDrafts } from "../app/web/assets/material-notes.js";

function formatted(text, marker, from = 0, to = text.length) {
  const { start, end, added } = styleSelection(text, from, to, marker);
  return text.slice(0, start) + added + text.slice(end);
}

test("Оформление применяется к выделенным строкам и снимается повторным нажатием", () => {
  const source = "Первая\nВторая\nТретья";
  assert.equal(formatted(source, "##", 9, 9), "Первая\n## Вторая\nТретья");
  assert.equal(formatted(source, "-", 0, 14), "- Первая\n- Вторая\nТретья");
  const numbered = formatted(source, "1.");
  assert.equal(numbered, "1. Первая\n2. Вторая\n3. Третья");
  assert.equal(formatted(numbered, "1."), source);
  assert.equal(formatted("- Планеты", "#"), "# Планеты");
  assert.equal(formatted("", "-"), "- ");
});

test("Жирный шрифт и маркер сохраняют структуру заголовков и списков", () => {
  const titled = "# Земля\n- Орбита";
  const marked = formatted(titled, "==");
  assert.equal(marked, "# ==Земля==\n- ==Орбита==");
  assert.equal(formatted(marked, "=="), titled);
  assert.equal(formatted("**Земля**", "**", 2, 7), "Земля");
  assert.equal(formatted("**Земля**", "==", 2, 7), "==Земля==");
  assert.equal(formatted("Это Марс", "**", 4, 8), "Это **Марс**");
  assert.deepEqual(noteBlocks("==E = mc²==")[0].runs, [{ tag: "mark", text: "E = mc²" }]);
  assert.deepEqual(noteBlocks(marked).map((b) => [b.depth, b.list, b.runs[0].tag, b.text]), [
    [1, "", "mark", "Земля"], [0, "ul", "mark", "Орбита"],
  ]);
});

test("Текст автора и перевода остаётся данными, HTML не становится разметкой", () => {
  const html = '<img src=x onerror="alert(1)">';
  const blocks = noteBlocks("## Тема\n1) **" + html + "**\n2. ==тезис==\n\n`код` " + html);
  assert.deepEqual(blocks[1].runs, [{ tag: "strong", text: html }]);
  assert.equal(blocks[2].list, "ol");
  assert.deepEqual(blocks[3].runs, [{ tag: "code", text: "код" }, { tag: "", text: " " + html }]);
  assert.equal(noteBlocks("**открытый маркер")[0].text, "**открытый маркер");
});

test("Карта сохраняет ссылки на абзацы, группирует подтемы и учитывает правки", () => {
  const blocks = noteBlocks("# Механика\n## Силы\n- **Вес** тела\n- Тяга\n## Энергия\n### Работа\n- Трение");
  const map = topicMap(blocks, "не использовать.pdf");
  assert.equal(map.root, "Механика");
  assert.deepEqual(map.branches.map(({ text, index }) => [text, index]), [["Силы", 1], ["Энергия", 4]]);
  assert.deepEqual(map.branches.map((b) => b.children.map((c) => c.text)), [["Вес", "Тяга"], ["Работа", "Трение"]]);
  assert.equal(blocks[map.branches[1].children[1].index].text, "Трение");
  const long = topicMap(noteBlocks("# Тема\n## Тезисы\n- 1\n- 2\n- 3\n- 4\n- ==Итог=="));
  assert.equal(long.shortened, true);
  assert.equal(long.branches[0].children.at(-1).text, "Итог");
});

test("У прежних коротких конспектов карта строится из ключевых мыслей или предложений", () => {
  const blocks = noteBlocks("Сохраняем информацию. Вспоминаем её позже.");
  const map = topicMap(blocks, "Память.mp3", ["Хранение. Сохраняем слова", "Извлечение. Называем слова"]);
  assert.equal(map.root, "Память");
  assert.equal(map.branches[0].text, "Хранение");
  assert.equal(map.branches[1].children[0].point, 1);
  assert.equal(topicMap(blocks, null).branches.length, 2);
});

test("Озвучивание не читает маркеры и не теряет длинные строки и эмодзи", () => {
  const long = "🚀".repeat(220) + "Земля";
  const chunks = speechChunks(noteBlocks("# Тема\n- **Сила** и ==масса==\n" + long));
  assert.deepEqual(chunks.slice(0, 2), [{ text: "Тема", index: 0 }, { text: "Сила и масса", index: 1 }]);
  assert.ok(chunks.every((c) => c.text.length <= 160 && !/[\uD800-\uDBFF]$/.test(c.text)));
  assert.equal(chunks.filter((c) => c.index === 2).map((c) => c.text).join(""), long);
  const words = "Раз. " + "два ".repeat(100);
  assert.equal(speechChunks(noteBlocks(words)).map((c) => c.text).join(" "), words.trim());
});

test("При выходе удаляются только черновики завершённого сеанса этого пользователя", () => {
  const previous = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage");
  const storage = {
    "lectureai:notes:owner:A": "Запись",
    "lectureai:notes:owner:B": "Фото",
    "lectureai:notes:owner2:A": "Другой аккаунт",
    other: "Параметр",
    removeItem(key) { delete this[key]; },
  };
  Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: storage });
  try {
    clearNotesDrafts("owner");
    assert.deepEqual(Object.keys(storage), ["lectureai:notes:owner2:A", "other", "removeItem"]);
  } finally {
    if (previous) Object.defineProperty(globalThis, "sessionStorage", previous);
    else delete globalThis.sessionStorage;
  }
});
