import assert from "node:assert/strict";
import test from "node:test";
import { setImmediate } from "node:timers/promises";
import { clearNotesDrafts, mountNotes } from "../app/web/assets/material-notes.js";
import { noteBlocks, renderNotes } from "../app/web/assets/material-notes-format.js";
import { showOral } from "../app/web/assets/smart-oral.js";
import { showPlan } from "../app/web/assets/smart-plan.js";
import { showTutor } from "../app/web/assets/smart-tutor.js";

// Drive the handlers installed by the real views, without a microphone or a server.
function mount(t) {
  const { document, window, Option } = globalThis;
  t.after(() => Object.assign(globalThis, { document, window, Option }));
  globalThis.window = new EventTarget();
  globalThis.Option = class {
    constructor(label, value) { this.textContent = label; this.value = value; }
  };
  globalThis.document = {
    addEventListener() {},
    createElementNS(_, tag) { return this.createElement(tag); },
    createDocumentFragment() { return this.createElement("fragment"); },
    createElement(tag) {
      return {
        tag, children: [], events: {}, classList: { add() {}, remove() {}, toggle() {} },
        add(option) { this.value ??= option.value; this.children.push(option); },
        append(...items) { this.children.push(...items); },
        appendChild(item) { this.children.push(item); return item; },
        prepend(...items) { this.children.unshift(...items); },
        replaceChildren(...items) { this.children = items; },
        setAttribute(name, value) { this[name] = value; },
        addEventListener(name, callback) { this.events[name] = callback; },
        focus() { globalThis.document.activeElement = this; },
        pause() {},
        scrollIntoView() {},
        setSelectionRange() {},
        click() {
          if (this.type !== "checkbox") return this.events.click();
          this.checked = !this.checked;
          return this.events.change();
        },
        find(test) {
          for (const child of this.children) {
            if (!child?.find) continue;
            const result = test(child) ? child : child.find(test);
            if (result) return result;
          }
        },
        querySelector(selector) {
          const tags = selector.split(", ").map(item => item.split(" ").at(-1).split(":")[0]);
          return this.find(item => tags.includes(item.tag) && !item.disabled);
        },
        querySelectorAll(tag) {
          return this.children.flatMap(item => item.children || []).filter(item => item.tag === tag);
        },
      };
    },
  };
  return globalThis.document.createElement("section");
}

const route = { id: "619d170c-72fc-4221-8c47-59b77fb69e27" };

test("Таблица конспекта имеет заголовки столбцов, а вложенный HTML остаётся текстом", t => {
  const root = mount(t);
  const value = '<img src="local.png">';
  const blocks = noteBlocks("| **Точка** | Путь |\n|---|---:|\n| " + value + " | ==150== |\nФиниш");
  const rows = renderNotes(root, blocks);
  const region = root.find(item => item.className === "note-table-scroll");
  assert.equal(region.tabIndex, 0);
  const table = region.querySelector("table");
  const [head, body] = table.children;
  assert.equal(head.tag, "thead");
  assert.equal(body.tag, "tbody");
  assert.equal(head.children[0], rows[0]);
  assert.equal(body.children[0], rows[1]);
  assert.equal(rows[2].tag, "p");
  assert.ok(rows[0].children.every(cell => cell.tag === "th" && cell.scope === "col"));
  assert.equal(rows[0].querySelector("strong").textContent, "Точка");
  assert.equal(rows[1].children[0].tag, "td");
  assert.deepEqual(rows[1].children[0].children, [value]);
  assert.equal(rows[1].children[1].className, "note-align-right");
  assert.equal(rows[1].querySelector("mark").textContent, "150");
});

test("Поиск по многострочным мыслям открывает нужный пункт после таблицы", t => {
  const root = mount(t);
  const { NodeFilter } = globalThis;
  t.after(() => { globalThis.NodeFilter = NodeFilter; });
  globalThis.NodeFilter = { SHOW_TEXT: 4 };
  document.createTreeWalker = () => ({ nextNode: () => null });
  const points = ["Старт\nна нуле", "Остановка\nу моста"];
  const list = document.createElement("ul");
  root.parentElement = { querySelector: selector => selector === "#key-points" ? list : null };
  document.getElementById = id => id === "key-points" ? list : null;
  const text = "# Маршрут\n| A | B |\n|---|---|\n| 1 | 2 |\n\n" + points.map(p => "- " + p).join("\n");
  const reader = mountNotes({
    root, userId: "owner", features: {},
    lecture: { id: route.id, notes: { text, original: text }, summary: { key_points_json: points } },
  });
  assert.equal(root.querySelector("li"), undefined);
  assert.ok(root.querySelector("table"));
  for (const point of points) list.append(Object.assign(document.createElement("li"), { textContent: point }));
  assert.equal(reader.focusMatch("моста"), true);
  assert.equal(document.activeElement, list.children[1]);
  assert.equal(reader.focusMatch("нуле"), true);
  assert.equal(document.activeElement, list.children[0]);
  reader.destroy();
});

test("У тьютора каждая страница выбора ограничена лекциями с доступным текстом", async t => {
  const root = mount(t);
  const pages = [];
  const stop = showTutor(root, {
    route: {}, lectureName: item => item.id,
    async api(path) {
      if (path === "/smart/tutor") return { can_ask: true, items: [] };
      if (path === "/subjects") return [];
      pages.push(new URLSearchParams(path.split("?")[1]));
      return pages.length === 1 ? Array.from({ length: 51 }, (_, i) => ({ id: String(i) })) : [];
    },
  });
  await setImmediate();
  const mode = root.find(item => item.id === "tutor-scope");
  mode.value = "selected";
  mode.events.change();
  await setImmediate();
  await root.find(item => item.textContent === "Показать ещё").click();
  assert.deepEqual(pages.map(page => page.get("offset")), ["0", "50"]);
  for (const page of pages) {
    assert.equal(page.get("completed_only"), "true");
    assert.equal(page.get("tutor_only"), "true");
  }
  stop();
});

test("После 409 тьютор возвращает вопрос в поле, повторный запрос отправляется вручную", async t => {
  const root = mount(t);
  const asks = [];
  let reads = 0;
  const stop = showTutor(root, {
    route, json: body => ({ body }), renderMarkdown() {}, refreshBalance() {},
    async api(path, options) {
      if (!options) {
        reads++;
        if (reads === 2) throw new Error("offline");
        return { thread: { ...route, title: "Тема", version: reads === 1 ? 0 : 1 },
          turns: [], selection: [], available: true, can_ask: true };
      }
      asks.push(options.body);
      if (asks.length === 1) throw Object.assign(new Error("stale"), { status: 409 });
      if (asks.length === 2) throw new Error("offline");
      return { position: 2, question: options.body.question, answer: "Да", sources: [] };
    },
  });
  await setImmediate();
  const send = () => root.querySelector("form").events.submit({ preventDefault() {} });
  const action = text => root.find(item => item.textContent === text);
  const draft = "Сравни две темы\nи приведи пример";
  const field = root.querySelector("textarea");
  field.value = draft;
  field.events.input();
  await send();
  await action("Обновить диалог").click();
  assert.ok(action(draft));
  await action("Повторить").click();
  assert.equal(asks.length, 1);
  assert.equal(root.querySelector("textarea").value, draft);
  assert.equal(action("Спросить").disabled, false);
  await send();
  await send();
  assert.deepEqual(asks.map(item => item.version), [0, 1, 1]);
  assert.equal(asks[1].question, draft);
  assert.deepEqual(asks[1], asks[2]);
  assert.equal(root.querySelector("textarea").value, "");
  stop();
});

test("При блокировке хранилища защита черновика остаётся после ухода из редактора", async t => {
  const root = mount(t);
  const original = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage");
  Object.defineProperty(globalThis, "sessionStorage", {
    configurable: true, get() { throw new Error("blocked"); },
  });
  t.after(() => {
    if (original) Object.defineProperty(globalThis, "sessionStorage", original);
    else Reflect.deleteProperty(globalThis, "sessionStorage");
  });
  const warned = () => {
    const event = new Event("beforeunload", { cancelable: true });
    Object.defineProperty(event, "returnValue", { writable: true });
    globalThis.window.dispatchEvent(event);
    return event.defaultPrevented;
  };
  const open = id => mountNotes({
    root, userId: "owner", features: {},
    lecture: { id, notes: { version: "v1", text: "Тема" }, summary: { key_points_json: [] } },
    save: async body => ({ text: body.text, version: "v2" }),
  });
  const action = text => root.find(item => item.textContent === text);
  assert.equal(warned(), false);
  for (const id of ["one", "two"]) {
    const reader = open(id);
    action("Править").click();
    const field = root.querySelector("textarea");
    field.value = "Правки " + id;
    field.events.input();
    reader.destroy();
    assert.equal(warned(), true);
  }
  const reader = open("one");
  action("Открыть черновик").click();
  assert.equal(root.querySelector("textarea").value, "Правки one");
  await action("Сохранить").click();
  reader.destroy();
  assert.equal(warned(), true);
  clearNotesDrafts("owner");
  assert.equal(warned(), false);
});

test("Изменения плана переживают отметку, потерю связи и обновление устаревшего задания", async t => {
  const root = mount(t);
  const task = { id: "one", title: "Тема", minutes: 5 };
  const plan = {
    timezone: "UTC", goal: "Разобраться", minutes_per_day: 30, exam_date: "2099-12-24",
    schedule: { today: "2099-12-01", remaining_today: 30, lecture_count: 1, unscheduled: 0,
      completed: [], days: [{ date: "2099-12-01", tasks: [task] }] },
  };
  const writes = [];
  let reads = 0;
  const saving = Promise.withResolvers();
  const stop = showPlan(root, {
    route, json: body => ({ body }),
    async api(path, options) {
      if (!options) { reads++; return plan; }
      writes.push(options.body);
      if (!path.includes("/tasks/")) return saving.promise;
      if (writes.length === 1) throw new Error("offline");
      if (writes.length === 2) throw Object.assign(new Error("stale"), { status: 409 });
      return { ...plan, schedule: { ...plan.schedule, days: [],
        completed: [{ ...task, completed_on: "2099-12-01" }] } };
    },
  });
  await setImmediate();
  const find = id => root.find(item => item.id === id);
  const action = text => root.find(item => item.textContent === text);
  const form = root.querySelector("form");
  action("Изменить план").click();
  find("smart-plan-goal").value = "Объяснить";
  find("smart-plan-date").value = "2099-12-12";
  find("smart-plan-minutes").valueAsNumber = 15;
  await find("smart-task-one").click();
  assert.equal(find("smart-task-one").checked, false);
  await action("Повторить").click();
  await action("Обновить").click();
  assert.equal(reads, 2);
  await find("smart-task-one").click();
  assert.equal(find("smart-task-one").checked, true);
  assert.equal(root.querySelector("form"), form);
  assert.equal(form.hidden, false);
  const pending = form.events.submit({ preventDefault() {} });
  assert.deepEqual(writes, [{ done: true }, { done: true }, { done: true },
    { goal: "Объяснить", exam_date: "2099-12-12", minutes_per_day: 15, timezone: "UTC" }]);
  assert.equal(root.children[0].inert, true);
  stop();
  saving.resolve(plan);
  await pending;
  assert.equal(root.querySelector("form"), form);
});

test("Невалидная замена и сбой сети сохраняют ответ, уход освобождает запись один раз", async t => {
  const root = mount(t);
  const revoked = [];
  t.mock.method(URL, "createObjectURL", file => "blob:" + file.name);
  t.mock.method(URL, "revokeObjectURL", url => revoked.push(url));
  const sent = [];
  let reads = 0;
  const pending = Promise.withResolvers();
  const stop = showOral(root, {
    route,
    async api(path, options) {
      if (!options) {
        reads++;
        return { current: true, quota: { limit: null }, max_bytes: 10, max_seconds: 30 };
      }
      assert.equal(path, "/smart/oral/" + route.id + "/answer/1");
      sent.push(options.body.get("file"));
      if (sent.length === 1) throw new Error("offline");
      return pending.promise;
    },
  });
  await setImmediate();
  const input = root.find(item => item.id === "oral-file");
  const choose = file => { input.files = [file]; input.events.change(); };
  const submit = root.find(item => item.textContent === "Отправить ответ");
  const answer = new File(["ответ"], "answer.WAV");
  choose(new File(["one"], "first.webm"));
  choose(answer);
  for (const invalid of [new File([], "empty.mp3"), new File(["a".repeat(11)], "big.wav"),
    new File(["text"], "note.txt")]) {
    choose(invalid);
    assert.equal(root.querySelector("audio").src, "blob:answer.WAV");
    assert.equal(root.find(item => item.className === "oral-listen").hidden, false);
    assert.deepEqual(revoked, ["blob:first.webm"]);
  }
  await submit.click();
  const retry = submit.click();
  await submit.click();
  assert.deepEqual(sent, [answer, answer]);
  globalThis.window.dispatchEvent(new Event("pagehide"));
  stop();
  pending.resolve();
  await retry;
  assert.equal(reads, 1);
  assert.deepEqual(revoked, ["blob:first.webm", "blob:answer.WAV"]);
});

test("Обновление того же билета сохраняет аудио только до следующего вопроса", async t => {
  const root = mount(t);
  const question = { state: "ticket", current: true, quota: { limit: null }, max_bytes: 10, max_seconds: 30 };
  const sent = [];
  let reads = 0;
  const stop = showOral(root, {
    route,
    async api(path, options) {
      if (!options) {
        reads++;
        if (reads === 2) throw new Error("offline");
        if (reads === 4) return { ...question, state: "followup", followup: "Почему?" };
        return question;
      }
      assert.equal(path, "/smart/oral/" + route.id + "/answer/1");
      sent.push(options.body.get("file"));
      if (sent.length === 1) throw Object.assign(new Error("busy"), { status: 409 });
    },
  });
  await setImmediate();
  const action = text => root.find(item => item.textContent === text);
  const preview = () => root.find(item => item.className === "oral-listen");
  const answer = new File(["sample"], "first.ogg");
  const input = root.find(item => item.id === "oral-file");
  input.files = [answer];
  input.events.change();
  await action("Отправить ответ").click();
  await action("Обновить билет").click();
  assert.equal(preview().hidden, false);
  await action("Повторить").click();
  assert.equal(preview().hidden, false);
  await action("Отправить ответ").click();
  assert.equal(preview().hidden, true);
  assert.equal(reads, 4);
  assert.deepEqual(sent, [answer, answer]);
  stop();
});
