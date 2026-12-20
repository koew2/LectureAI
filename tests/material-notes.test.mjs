import assert from "node:assert/strict";
import test from "node:test";
import { focusRow, matchRange, noteBlocks, noteSections, styleSelection } from "../app/web/assets/material-notes-format.js";
import { topicMap } from "../app/web/assets/material-notes-map.js";
import { speechChunks } from "../app/web/assets/material-notes-speech.js";
import { clearNotesDrafts } from "../app/web/assets/material-notes.js";

function formatted(text, marker, from = 0, to = text.length) {
  const { start, end, added } = styleSelection(text, from, to, marker);
  return text.slice(0, start) + added + text.slice(end);
}

test("Таблица озвучивается по строкам с названиями столбцов, карта ведёт к тем же строкам", () => {
  const rows = [
    "## Контрольные точки", "", "| Точка | Путь, м | Время, с |", "|:---|:---:|---:|",
    "| Старт | 0 | 0 |", "| **Мост** | ==150== | `30` |", "| Финиш | 300 | 60 |", "Вывод",
  ];
  const blocks = noteBlocks(rows.join("\r\n"));
  assert.deepEqual(blocks.map(row => row.text), [
    "Контрольные точки", "Точка Путь, м Время, с", "Старт 0 0", "Мост 150 30", "Финиш 300 60", "Вывод",
  ]);
  assert.equal(blocks[1].table.heading, true);
  assert.deepEqual(blocks[1].table.align, ["left", "center", "right"]);
  assert.deepEqual(blocks[3].table.cells.map(parts => parts[0].tag), ["strong", "mark", "code"]);
  const chunks = speechChunks(blocks);
  assert.deepEqual(chunks[3], { index: 3, text: "Мост. Путь, м — 150. Время, с — 30" });
  assert.ok(chunks.every(part => !/[|*=`]/.test(part.text)));
  const map = topicMap(blocks, "Тема.pdf");
  assert.deepEqual(map.branches[0].children.map(child => child.index), [2, 3, 4, 5]);
  assert.equal(map.branches[0].children[1].text, chunks[3].text);
});

test("Оборванная, неоднозначная или слишком большая таблица остаётся буквальным текстом целиком", () => {
  const head = "| A | B |\n|---|---|";
  const table = head + "\n| **точка** | 0 |";
  const grid = n => ["X", "---", "Я"].map(value => "|" + (value + "|").repeat(n)).join("\n");
  for (const raw of [
    head, grid(1), grid(11), table.replace("---", "--"), table.replace("---", "- - -"),
    table + "\n|нет второй ячейки|", table + "\n|x|y", table + "\nx|y|", table + "\n| | |",
    table.replace("| A | B |", "| | |"), head + "\n|x\\|y|",
    table.replace(" A ", "я".repeat(257)), table + "\n|A|" + "📚".repeat(4097) + "|",
    head + "\n|x|y|".repeat(101),
  ]) {
    const blocks = noteBlocks(raw);
    assert.ok(blocks.every(block => !block.table && block.runs.every(run => !run.tag)));
    assert.equal(blocks.map(block => block.text).join("\n"), raw);
  }
  assert.equal(noteBlocks(grid(10))[0].table.cells.length, 10);
  assert.equal(noteBlocks(head + "\n|x|y|".repeat(100)).length, 101);
  const unicode = noteBlocks(head.replace(" A ", "📚".repeat(256)) + "\n| |" + "📚".repeat(4096) + "|");
  assert.equal(unicode[1].text, "📚".repeat(4096));
});

test("Многострочная ключевая мысль не дублирует текст и не сдвигает следующую метку", () => {
  const points = ["Первая строка\nеё продолжение", "Вторая мысль\n\nподробности"];
  const tail = points.map(text => "- " + text).join("\n");
  const { body, blocks } = noteSections("# Орбита\n\n" + tail, points);
  assert.deepEqual(body.map(block => block.text), ["Орбита"]);
  assert.deepEqual(blocks.slice(body.length).map(block => block.text), points);
  assert.equal(blocks.findIndex(block => block.text.includes("продолжение")), 1);
  assert.deepEqual(noteSections(("# Орбита\n\n" + tail).replaceAll("\n", "\r\n"), points).blocks, blocks);
  const wrapped = points.map(t => "- " + t.replace(/\s+/g, " ")).join("\n");
  assert.deepEqual(noteSections("# Орбита\n\n" + wrapped, points).blocks, blocks);
  assert.deepEqual(speechChunks(blocks).map(chunk => chunk.index), [0, 1, 2]);
  assert.deepEqual(topicMap(blocks).branches.map(branch => branch.index), [1, 2]);
  const edited = noteSections("# Орбита\n\n" + tail + "\nЗаметка", points);
  assert.equal(edited.body, edited.blocks);
  assert.equal(edited.body.at(-1).text, "Заметка");
});

test("Подсветка фразы охватывает несколько ячеек и не создаёт лишний узел в строке", t => {
  const { document, NodeFilter } = globalThis;
  t.after(() => Object.assign(globalThis, { document, NodeFilter }));
  const marks = [];
  function part(data) {
    return {
      data, length: data.length,
      splitText(index) {
        const tail = part(this.data.slice(index));
        this.data = this.data.slice(0, index);
        return tail;
      },
      replaceWith(mark) { marks.push(mark); },
    };
  }
  globalThis.NodeFilter = { SHOW_TEXT: 4 };
  globalThis.document = {
    createElement(tag) { return { tag, scrollIntoView() {} }; },
    createTreeWalker(cell) {
      const fragments = cell.parts.map(part);
      return { nextNode: () => fragments.shift() };
    },
  };
  const row = {
    localName: "tr", focus() {},
    cells: [["Мо", "ст"], [], ["150"], ["30"]].map(parts => ({ parts, textContent: parts.join("") })),
  };
  assert.equal(focusRow(row, "ост 15"), true);
  assert.deepEqual(marks.map(mark => mark.textContent), ["о", "ст", "15"]);
  assert.ok(marks.every(mark => mark.tag === "mark" && mark.className === "note-hit"));
});

test("Переход к цитате отличает одинаковые фразы и учитывает эмодзи", () => {
  const text = "Земля 📚 Земля";
  assert.deepEqual(matchRange(text, "земля"), { offset: 0, length: 5 });
  assert.deepEqual(matchRange(text, { offset: 0, length: 5 }), { offset: 0, length: 5 });
  assert.deepEqual(matchRange(text, { offset: 9, length: 5 }), { offset: 9, length: 5 });
  assert.deepEqual(matchRange(text, { offset: 6, length: 2 }), { offset: 6, length: 2 });
  for (const [offset, length] of [[6, 1], [7, 2], [1, 0], [1, 999], [-1, 2], [2.5, 1], [1, NaN]]) {
    assert.equal(matchRange(text, { offset, length }), null);
  }
});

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

test("Операторы в формулах и коде не открывают форматирование соседних слов", () => {
  const [line] = noteBlocks("x**2 + y**2 и **итог** при a==b и ==проверке==.");
  assert.equal(line.text, "x**2 + y**2 и итог при a==b и проверке.");
  assert.deepEqual(line.runs.filter(run => run.tag).map(run => run.tag), ["strong", "mark"]);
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
