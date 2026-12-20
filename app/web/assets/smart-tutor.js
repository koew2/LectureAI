import { attemptId, button, icon, lectureCount, libraryQuery, node } from "./study-tools.js";
import { clock } from "./lecture-tools.js";

const path = "/smart/tutor";
const base = "#study/smart/tutor";
const primary = "button primary small";

function link(title, href, style = "text-link") {
  const el = node("a", title, style);
  el.href = href;
  return el;
}

export function sourceURL(source) {
  const route = "#study/lecture/" + source.lecture_id + "/transcript";
  if (source.start != null) return route + "?t=" + source.start;
  if (Number.isSafeInteger(source.offset) && source.offset >= 0 && source.quote?.length) {
    return route + "?offset=" + source.offset + "&length=" + source.quote.length;
  }
  return route;
}

export function tutorTitle(title) {
  const chars = Array.from(title.trim().replace(/\s+/gu, " "));
  if (chars.length <= 64) return chars.join("");
  const preview = chars.slice(0, 64).join("");
  const boundary = preview.lastIndexOf(" ");
  return (boundary >= 42 ? preview.slice(0, boundary) : preview).replace(/[.,·!? ]+$/u, "") + "…";
}

function problem(err) {
  return ({
    402: "Вопросы на сегодня закончились. Лимит обновится в полночь по UTC.",
    403: "Проверь доступ к тьютору в разделе «Тариф и баланс».",
    404: "Здесь нет доступных расшифровок. Проверь выбор лекций.",
    409: "Диалог или материалы изменились. Обнови диалог, чтобы продолжить.",
    503: "Не удалось получить ответ с проверяемыми источниками. Вопрос не списан.",
  })[err.status] || err.message;
}

function status() {
  const p = node("p", "", "notice error");
  p.setAttribute("role", "alert");
  return p;
}

function setup(root, subjects, { api, json, lectureName }, active) {
  const form = node("form", undefined, "extra-box tutor-form");
  const fields = node("div", undefined, "exam-fields");
  const folder = node("select");
  folder.id = "tutor-subject";
  const type = node("select");
  type.id = "tutor-scope";
  type.add(new Option("Весь предмет", "folder"));
  type.add(new Option("Выбрать лекции", "selected"));
  for (const item of [...subjects, { name: "Без предмета", id: "none" }]) {
    folder.add(new Option(item.name, item.id));
  }
  const all = new Option("Все предметы", "");
  folder.add(all);
  const initial = subjects.find(x => x.lecture_count)?.id || "none";
  folder.value = initial;
  for (const [label, input] of [["Материал для ответа", type], ["Предмет", folder]]) {
    const field = node("label", label);
    field.append(input);
    fields.append(field);
  }
  const summary = node("small");
  summary.setAttribute("role", "status");
  const list = node("div", undefined, "exam-options");
  const more = button("Показать ещё", () => load(true), "text-link");
  const error = status();
  const submit = node("button", "Начать диалог", primary);
  submit.type = "submit";
  const actions = node("div", undefined, "extra-actions");
  actions.append(submit, link("Загрузить лекцию", "#study/upload"));
  form.append(node("h2", "Новый диалог"), fields, summary, list, more, error, actions);
  root.append(form);
  const selected = new Set();
  const shown = new Set();
  let generation = 0;
  let thread = attemptId();
  let offset;
  function update() {
    const custom = type.value === "selected";
    all.hidden = !custom;
    if (!custom && !folder.value) folder.value = initial;
    list.hidden = !custom;
    submit.disabled = custom && !selected.size;
    summary.textContent = custom ? "Выбрано " + selected.size + " из 100 возможных. Можно из разных предметов."
      : "В поиск попадут все готовые лекции предмета, в том числе добавленные позже.";
    for (const check of list.querySelectorAll("input")) {
      check.disabled = !check.checked && selected.size >= 100;
    }
  }
  async function load(append = false) {
    const revision = ++generation;
    more.hidden = true;
    error.textContent = "";
    if (!append) {
      offset = 0;
      shown.clear();
      list.replaceChildren(node("p", "Ищем записи…"));
    }
    update();
    if (type.value !== "selected") return;
    try {
      const query = libraryQuery({ page: "notes", subject: folder.value }, offset, 51);
      const rows = await api(query + "&tutor_only=true");
      if (!active() || generation !== revision) return;
      if (!append) list.replaceChildren();
      for (const item of rows.slice(0, 50)) {
        offset++;
        if (shown.has(item.id)) continue;
        shown.add(item.id);
        const row = node("label");
        const check = node("input");
        Object.assign(check, { type: "checkbox", checked: selected.has(item.id), value: item.id });
        check.addEventListener("change", () => {
          if (check.checked) selected.add(item.id);
          else selected.delete(item.id);
          update();
        });
        row.append(check, node("span", lectureName(item)));
        list.append(row);
      }
      more.hidden = rows.length <= 50;
      if (!shown.size) list.append(node("p", "В этом предмете пока нет готовых лекций."));
      update();
    } catch (err) {
      if (!active() || generation !== revision) return;
      if (!append) list.replaceChildren();
      error.replaceChildren(problem(err) + " ", button("Повторить", () => load(append), "text-link"));
    }
  }
  type.addEventListener("change", () => {
    folder.value = type.value === "selected" ? "" : initial;
    void load();
  });
  folder.addEventListener("change", () => load());
  form.addEventListener("change", () => { thread = attemptId(); });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (submit.disabled || form.inert) return;
    form.inert = true;
    error.textContent = "";
    submit.textContent = "Открываем…";
    const source = type.value === "selected" ? { scope: "selected", lecture_ids: [...selected] }
      : folder.value === "none" ? { scope: "unfiled" } : { scope: "subject", subject_id: folder.value };
    try {
      const result = await api(path, json({ id: thread, ...source }));
      if (active()) location.hash = base + "/" + result.id;
    } catch (err) { error.textContent = problem(err); }
    finally {
      submit.textContent = "Начать диалог";
      form.inert = false;
    }
  });
  void load();
}

function library(root, data, subjects, options, active) {
  const intro = node("section", undefined, "extra-intro");
  const message = node("div");
  message.append(node("h2", "Тьютор по лекциям"),
    node("p", "Попроси объяснить тему или дать упражнение. Сверяй ответ с записью по цитатам из своих лекций."));
  intro.append(icon("talk"), message);
  root.append(intro);
  if (data.can_ask) setup(root, subjects, options, active);
  else {
    message.append(node("p", "Новые вопросы доступны на " + (data.min_plan === "pro" ? "Pro." : "Student и Pro.")));
    if (data.plans_enabled) intro.append(link("Смотреть тарифы", "#study/billing", primary));
    else message.append(node("p", "На этом сервере тарифы пока отключены."));
  }
  if (!data.items.length) return;
  const history = node("section", undefined, "exam-collection");
  const rows = node("div");
  const error = status();
  let offset = 0;
  const more = button("Показать ещё", async () => {
    more.disabled = true;
    error.textContent = "";
    try {
      const next = await options.api(path + "?offset=" + offset);
      if (active()) append(next);
    } catch (err) { error.textContent = problem(err); }
    finally { more.disabled = false; }
  });
  const seen = new Set();
  function append(page) {
    for (const item of page.items) {
      offset++;
      if (seen.has(item.id)) continue;
      seen.add(item.id);
      const row = link("", base + "/" + item.id, "exam-item");
      const caption = node("div");
      const date = new Date(item.updated_at).toLocaleString("ru-RU", { dateStyle: "medium", timeStyle: "short" });
      caption.append(node("strong", tutorTitle(item.title)), node("small", date));
      row.append(icon("talk"), caption, node("span", item.version ? "Продолжить" : "Открыть", "text-link"));
      rows.append(row);
    }
    more.hidden = !page.more;
  }
  append(data);
  history.append(node("h2", "Мои диалоги"), rows, more, error);
  root.append(history);
}

function renderTurn(turn, renderMarkdown) {
  const row = node("article", undefined, "tutor-turn");
  const answer = node("div", undefined, "tutor-answer");
  renderMarkdown(answer, turn.answer);
  row.append(node("h3", turn.question), answer);
  if (turn.sources.length) row.append(node("strong", "Проверить по лекции"));
  for (const source of turn.sources) {
    const ref = link("", sourceURL(source), "tutor-source");
    const time = source.start == null ? "Текст" : clock(source.start);
    const caption = node("div");
    caption.append(node("b", source.title), node("span", "«" + source.quote + "»"));
    ref.append(node("span", time), caption);
    row.append(ref);
  }
  if (turn.outdated) row.append(node("small", "Некоторые источники изменились и больше недоступны."));
  return row;
}

function conversation(root, data, { api, json, renderMarkdown, refreshBalance }, active, reload, draft) {
  const heading = node("div", undefined, "extra-row tutor-heading");
  heading.append(node("h2", tutorTitle(data.thread.title)), link("Все диалоги", base));
  const log = node("div", undefined, "tutor-log");
  log.setAttribute("aria-label", "История диалога");
  log.tabIndex = 0;
  const thread = path + "/" + data.thread.id;
  const issue = status();
  let first = data.turns[0]?.position;
  const earlier = button("Ранние сообщения", async () => {
    earlier.disabled = true;
    issue.textContent = "";
    try {
      const page = await api(thread + "?before=" + first);
      if (!active()) return;
      const previous = log.scrollHeight;
      log.prepend(...page.turns.map(t => renderTurn(t, renderMarkdown)));
      log.scrollTop += log.scrollHeight - previous;
      first = page.turns[0]?.position;
      earlier.hidden = !(first > 1);
    } catch (err) { issue.textContent = problem(err); }
    finally { earlier.disabled = false; }
  }, "text-link");
  earlier.hidden = !(first > 1);
  log.append(...data.turns.map(t => renderTurn(t, renderMarkdown)));
  root.append(heading);
  if (data.selection.length) {
    const details = node("details", undefined, "tutor-selection");
    const list = node("ul");
    for (const title of data.selection) list.append(node("li", title));
    details.append(node("summary", "В диалоге " + lectureCount(data.selection.length)), list);
    root.append(details);
  }
  root.append(earlier, log, issue);
  log.hidden = !data.turns.length;
  // When the last answer is longer than the viewport, start at its question.
  log.scrollTop = log.lastElementChild?.offsetTop || 0;
  if (!data.can_ask || !data.available) {
    root.append(node("p", data.can_ask ? "Не все выбранные записи доступны. Начни новый диалог."
      : "Для новых вопросов нужен тариф с доступом к тьютору."));
    if (draft) root.append(node("small", "Неотправленный вопрос"), node("p", draft));
    return;
  }
  const form = node("form", undefined, "extra-box tutor-compose");
  const prompt = node("label", "Вопрос по лекциям");
  prompt.htmlFor = "tutor-question";
  const field = node("textarea");
  Object.assign(field, { id: prompt.htmlFor, required: true, rows: 3, maxLength: 2000, value: draft,
    placeholder: "Что здесь важно понять перед экзаменом?" });
  const submit = node("button", "Спросить", primary);
  submit.type = "submit";
  const controls = node("div", undefined, "extra-row");
  const suggestions = node("div", undefined, "tutor-suggestions");
  for (const [label, text] of [
    ["Объясни проще", "Объясни простыми словами и приведи пример"],
    ["Дай упражнение", "Предложи упражнение по теме и подскажи, как проверить ответ"],
  ]) {
    suggestions.append(button(label, () => {
      const next = (field.value.trim() ? field.value.trim() + "\n" : "") + text + ".";
      if (next.length > field.maxLength) {
        issue.textContent = "Сократи вопрос, чтобы добавить подсказку. Максимум 2000 символов.";
        return;
      }
      field.value = next;
      field.focus();
      field.dispatchEvent(new Event("input"));
    }, "text-link"));
  }
  controls.append(suggestions, submit);
  const progress = node("p", "", "notice");
  progress.setAttribute("role", "status");
  form.append(prompt, field, controls, progress,
    node("small", "ИИ получит фрагменты лекций и последние реплики. Ответ с источниками расходует один вопрос из общего дневного лимита."));
  root.append(form);
  let requestId = attemptId();
  let version = data.thread.version;
  field.addEventListener("input", () => {
    requestId = attemptId();
    issue.textContent = "";
    submit.disabled = !field.value.trim() || field.value.length > field.maxLength;
    submit.textContent = "Спросить";
  });
  submit.disabled = !field.value.trim();
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (form.inert || submit.disabled) return;
    form.inert = true;
    issue.textContent = "";
    progress.textContent = "Ищем фрагменты и проверяем цитаты…";
    try {
      const turn = await api(thread + "/ask", json({ question: field.value.trim(), request_id: requestId, version }));
      if (!active()) return;
      const row = renderTurn(turn, renderMarkdown);
      log.append(row);
      log.hidden = false;
      log.scrollTop = row.offsetTop;
      row.tabIndex = -1;
      form.inert = false;
      row.focus({ preventScroll: true });
      row.scrollIntoView({ block: "nearest" });
      version = turn.position;
      field.value = "";
      submit.disabled = true;
      submit.textContent = "Спросить";
      requestId = attemptId();
      void refreshBalance();
    } catch (err) {
      if (!active()) return;
      issue.textContent = problem(err) + " ";
      if (err.status === 409) {
        issue.append(button("Обновить диалог", () => reload(field.value), "text-link"));
      }
      submit.textContent = "Повторить";
      issue.scrollIntoView({ block: "nearest" });
    } finally {
      form.inert = false;
      progress.textContent = "";
    }
  });
}

export function showTutor(root, options) {
  const { route, api } = options;
  let closed = false;
  const active = () => !closed;
  // Pass the unsent question only through refreshes of this open conversation.
  // A new conversation or a different account starts without that text.
  async function load(draft = "") {
    if (closed) return;
    root.replaceChildren(node("p", "Загружаем диалоги…"));
    try {
      const data = await api(path + (route.id ? "/" + route.id : ""));
      const subjects = !route.id && data.can_ask ? await api("/subjects") : [];
      if (closed) return;
      root.replaceChildren();
      if (route.id) conversation(root, data, options, active, load, draft);
      else library(root, data, subjects, options, active);
    } catch (err) {
      if (closed) return;
      root.replaceChildren(node("p", problem(err), "notice error"),
        button("Повторить", () => load(draft)), " ", link("К диалогам", base));
      if (draft) root.append(node("small", "Неотправленный вопрос"), node("p", draft));
    }
  }
  void load();
  return () => { closed = true; };
}
