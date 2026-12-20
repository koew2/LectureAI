import { button, icon, node, durationLabel, lectureCount, libraryQuery } from "./study-tools.js";
import { createQuiz } from "./quiz.js";

const primary = "button primary small";
const states = { pending: "В очереди", processing: "Готовим", completed: "Готово", failed: "Ошибка" };
const tabs = { plan: "План", summary: "Конспект", terms: "Термины", questions: "Вопросы", quiz: "Тест", cards: "Карточки" };
const examHash = "#study/exams";

export function examDate(value, short = false) {
  return new Date(value + "T00:00:00Z").toLocaleDateString("ru-RU", {
    timeZone: "UTC", day: "numeric", month: short ? "short" : "long", year: short ? undefined : "numeric",
  });
}

function link(title, href, style = "text-link") {
  const a = node("a", title, style);
  a.href = href;
  return a;
}

function list(values, ordered = false) {
  const items = node(ordered ? "ol" : "ul");
  for (const text of values) items.append(node("li", text));
  return items;
}

function problem(error) {
  if (error.status === 403) return "Для новой подборки нужен другой тариф. Проверь условия в разделе «Тариф и баланс».";
  if (error.status === 404) return "Подборка или лекция недоступна. Выбери готовые лекции из одной папки.";
  if (error.status === 409) return "Материалы изменились. Открой подборку заново.";
  if (error.status === 422) return "Проверь дату экзамена и выбранные лекции.";
  return error.message;
}

function setupForm(box, catalog, subjects, { api, json, lectureName }, active) {
  const form = node("form", undefined, "extra-box exam-form");
  const fields = node("div", undefined, "exam-fields");
  const subject = node("select");
  subject.id = "exam-subject";
  const date = node("input");
  Object.assign(date, { id: "exam-date", type: "date", min: catalog.today, required: true });
  const initial = subjects.find((item) => item.lecture_count >= 2);
  for (const item of [...subjects, { name: "Без предмета", id: "none" }]) {
    subject.add(new Option(item.name, item.id));
  }
  subject.value = initial?.id || "none";
  for (const [label, input] of [["Предмет", subject], ["Дата экзамена", date]]) {
    const field = node("label", label);
    field.append(input);
    fields.append(field);
  }
  const header = node("div", undefined, "extra-row");
  const selected = node("span");
  selected.setAttribute("role", "status");
  header.append(node("h3", "Готовые лекции"), selected);
  const items = node("div", undefined, "exam-options");
  const error = node("p", "", "notice error");
  error.setAttribute("role", "alert");
  const actions = node("div", undefined, "extra-actions");
  const submit = node("button", "Создать подборку", primary);
  submit.type = "submit";
  const upload = link("Загрузить лекцию", "#study/upload");
  const more = button("Показать ещё", () => load(true), "text-link");
  actions.append(submit, upload);
  form.append(node("h2", "Новая подборка"), fields, header, items, more, error, actions);
  box.append(form);
  const checked = new Set();
  const shown = new Set();
  let generation = 0;
  let offset = 0;
  function update() {
    selected.textContent = "Выбрано " + checked.size + " · от 2 до " + catalog.max_lectures;
    submit.disabled = checked.size < 2;
    for (const input of items.querySelectorAll("input")) {
      input.disabled = !input.checked && checked.size >= catalog.max_lectures;
    }
  }
  async function load(append = false) {
    const version = ++generation;
    if (!append) {
      offset = 0;
      checked.clear();
      shown.clear();
      error.textContent = "";
      items.replaceChildren(node("p", "Ищем лекции…"));
      upload.href = "#study/upload?subject=" + subject.value;
      update();
    }
    more.hidden = true;
    try {
      const rows = await api(libraryQuery({ page: "notes", subject: subject.value }, offset, 51));
      if (!active() || generation !== version) return;
      if (!append) items.replaceChildren();
      for (const data of rows.slice(0, 50)) {
        offset++;
        if (shown.has(data.id)) continue;
        shown.add(data.id);
        const row = node("label");
        const check = node("input");
        check.type = "checkbox";
        check.value = data.id;
        check.addEventListener("change", () => {
          if (check.checked) checked.add(data.id);
          else checked.delete(data.id);
          update();
        });
        row.append(check, node("span", lectureName(data)), node("small", durationLabel(data.duration)));
        items.append(row);
      }
      more.hidden = rows.length <= 50;
      if (shown.size < 2) items.append(node("p", "Нужны хотя бы две готовые лекции. Загрузи ещё одну или выбери другой предмет."));
      error.textContent = "";
      update();
    } catch (err) {
      if (!active() || generation !== version) return;
      if (!append) items.replaceChildren();
      error.replaceChildren(problem(err) + " ", button("Повторить", () => load(append), "text-link"));
    }
  }
  subject.addEventListener("change", () => load());
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (form.inert || submit.disabled) return;
    form.inert = true;
    submit.textContent = "Сохраняем…";
    error.textContent = "";
    try {
      const value = await api("/exams", json({
        exam_date: date.value, subject_id: subject.value === "none" ? null : subject.value,
        lecture_ids: [...checked],
      }));
      if (active()) location.hash = examHash + "/" + value.id;
    } catch (err) {
      error.textContent = problem(err);
    } finally {
      submit.textContent = "Создать подборку";
      form.inert = false;
    }
  });
  void load();
  return form;
}

function catalogPage(root, data, subjects, options, active) {
  const intro = node("section", undefined, "extra-intro");
  const caption = node("div");
  caption.append(node("h2", "Один план по нескольким лекциям"),
    node("p", "Собери конспект, термины и вопросы по предмету. Пройди тест, чтобы узнать, что повторить в первую очередь."));
  intro.append(icon("calendar"), caption);
  root.append(intro);
  const container = node("div");
  if (data.can_create) {
    const form = setupForm(container, data, subjects, options, active);
    if (data.items.length) {
      form.hidden = true;
      const toggle = button("Новая подборка", () => {
        form.hidden = !form.hidden;
        toggle.textContent = form.hidden ? "Новая подборка" : "Свернуть";
        toggle.setAttribute("aria-expanded", String(!form.hidden));
        if (!form.hidden) form.querySelector("select").focus();
      }, primary);
      toggle.setAttribute("aria-expanded", "false");
      intro.append(toggle);
    }
  } else {
    const plan = data.min_plan === "pro" ? "Pro" : "Student и Pro";
    caption.append(node("p", "Создание подборок доступно на " + plan + "."));
    if (data.plans_enabled) intro.append(link("Смотреть тарифы", "#study/billing", primary));
    else caption.append(node("p", "На этом сервере тарифы пока отключены."));
  }
  const saved = node("div", undefined, "exam-collection");
  root.append(container, saved);
  return (items) => {
    saved.replaceChildren();
    if (!items.length) return;
    saved.append(node("h2", "Мои подборки"));
    for (const exam of items) {
      const row = link("", examHash + "/" + exam.id, "exam-item");
      const content = node("div");
      content.append(node("strong", exam.subject_name),
        node("small", examDate(exam.exam_date) + " · " + lectureCount(exam.lecture_ids.length)));
      row.append(icon("exam"), content, node("span", states[exam.status], "status " + exam.status));
      saved.append(row);
    }
  };
}

function drawPlan(target, materials, select) {
  const review = node("div", undefined, "extra-note");
  review.append(node("h3", "Что повторить"));
  if (materials.review_topics.length) review.append(list(materials.review_topics));
  else review.append(node("p", "Все темы пройдены, в последних ответах нет ошибок."));
  review.append(button(materials.quiz.latest ? "Открыть результат теста" : "Пройти тренировочный тест",
    () => select("quiz"), primary));
  target.replaceChildren(review, node("h3", "План подготовки"));
  if (!materials.plan.length) target.append(node("p", "Дата экзамена прошла. Материалы и результаты сохранены."));
  for (const day of materials.plan) {
    const row = node("div", undefined, "exam-day");
    const date = node("time", examDate(day.date, true));
    date.dateTime = day.date;
    row.append(date, list(day.tasks));
    target.append(row);
  }
}

function practiceCards(target, data, api, json, refresh) {
  let index = 0;
  function draw() {
    const cards = data.materials.cards;
    if (!cards.length) {
      target.replaceChildren(node("p", "В этих лекциях больше нет доступных карточек."));
      return;
    }
    const card = cards[index];
    const front = node("div", undefined, "exam-card");
    const answer = node("p", card.answer);
    answer.hidden = true;
    const reveal = button("Показать ответ", () => {
      reveal.hidden = true;
      answer.hidden = false;
      mark.disabled = false;
    });
    const error = node("p", "", "notice error");
    error.setAttribute("role", "alert");
    const mark = button(card.studied ? "Изучена · отменить" : "Отметить изученной", async () => {
      target.inert = true;
      try {
        const saved = await api("/lectures/" + card.lecture_id + "/cards/" + card.id,
          { ...json({ studied: !card.studied }), method: "PUT" });
        card.studied = saved.studied;
        draw();
        refresh();
      } catch (err) { error.textContent = problem(err); }
      finally { target.inert = false; }
    }, primary);
    mark.disabled = !card.studied;
    front.append(node("span", "Карточка " + (index + 1) + " из " + cards.length +
      " · Изучено " + cards.filter((item) => item.studied).length), node("h3", card.question), reveal, answer);
    const controls = node("div", undefined, "quiz-controls");
    const prev = button("Назад", () => { index--; draw(); });
    const next = button("Дальше", () => { index++; draw(); });
    prev.disabled = index === 0;
    next.disabled = index === cards.length - 1;
    controls.append(prev, mark, next);
    target.replaceChildren(front, controls, error);
  }
  draw();
}

function materialsView(root, exam, { api, json, renderMarkdown }, active, reload) {
  const nav = node("div", undefined, "exam-tabs");
  nav.setAttribute("role", "group");
  nav.setAttribute("aria-label", "Материалы для экзамена");
  const views = {};
  const buttons = {};
  const content = node("div", undefined, "extra-box exam-content");
  root.append(nav, content);
  let refreshNeeded = false;
  function select(key) {
    for (const [id, view] of Object.entries(views)) {
      view.hidden = id !== key;
      buttons[id].setAttribute("aria-pressed", String(id === key));
    }
    if (key === "plan" && refreshNeeded) {
      const plan = views.plan;
      plan.replaceChildren(node("p", "Обновляем план…"));
      api("/exams/" + exam.id).then((value) => {
        if (!active() || plan.hidden) return;
        refreshNeeded = false;
        drawPlan(plan, value.materials, select);
      }).catch((err) => plan.replaceChildren(problem(err), button("Повторить", () => select("plan"))));
    }
  }
  for (const [key, label] of Object.entries(tabs)) {
    buttons[key] = button(label, () => select(key), "exam-tab");
    nav.append(buttons[key]);
    views[key] = node("section", undefined, "exam-" + key);
    views[key].setAttribute("aria-label", label);
    content.append(views[key]);
  }
  const { materials } = exam;
  drawPlan(views.plan, materials, select);
  renderMarkdown(views.summary, materials.structured_markdown);
  const terms = node("dl");
  for (const item of materials.terms) terms.append(node("dt", item.term), node("dd", item.definition));
  views.terms.append(node("h3", "Термины и определения"), terms);
  views.questions.append(node("h3", "Возможные вопросы на экзамене"), list(materials.questions, true));
  practiceCards(views.cards, exam, api, json, () => { refreshNeeded = true; });
  const quiz = createQuiz(api, json, select, reload, () => {}, {
    panel: views.quiz,
    saved: (value) => {
      refreshNeeded = false;
      drawPlan(views.plan, value.materials, select);
    },
  });
  select("plan");
  quiz.show(exam);
  return quiz.clear;
}

export function showExams(root, options) {
  const { api, route } = options;
  const path = "/exams" + (route.id ? "/" + route.id : "");
  let stopped = false;
  let timer;
  let clear;
  const active = () => !stopped;
  const back = link("← Все подборки", examHash);
  const body = node("div");
  const status = node("p", "", "notice");
  status.setAttribute("role", "status");
  root.replaceChildren(...(route.id ? [back] : []), body, status);
  let drawItems;
  function poll() {
    timer = setTimeout(() => load(false), 3500);
  }
  async function load(retry = false) {
    clearTimeout(timer);
    clear?.();
    status.classList.remove("error");
    status.textContent = body.childElementCount ? "" : "Загружаем…";
    if (retry) body.inert = true;
    try {
      const data = await api(path + (retry ? "/retry" : ""), retry ? { method: "POST" } : {});
      if (!active()) return;
      if (!route.id) {
        if (!drawItems) {
          const subjects = data.can_create ? await api("/subjects") : [];
          if (!active()) return;
          drawItems = catalogPage(body, data, subjects, options, active);
        }
        drawItems(data.items);
        if (data.items.some((item) => ["pending", "processing"].includes(item.status))) poll();
        return;
      }
      const top = node("div", undefined, "extra-row exam-heading");
      top.append(node("h2", data.subject_name), node("span", examDate(data.exam_date) + " · " + lectureCount(data.lecture_ids.length)));
      body.replaceChildren(top);
      if (data.status === "completed" && data.materials) {
        clear = materialsView(body, data, options, active, () => load());
      } else if (data.status === "failed") {
        body.append(node("p", data.error_message || "Не удалось подготовить материалы.", "notice error"),
          button("Попробовать ещё раз", () => load(true), primary));
      } else {
        const waiting = node("div", undefined, "extra-box");
        const progress = node("progress");
        progress.setAttribute("aria-label", "Готовность лекций");
        progress.max = data.lecture_ids.length;
        if (data.processed_count) progress.value = data.processed_count;
        waiting.append(node("h3", data.status === "pending" ? "Подборка в очереди" : "Готовим материалы"),
          progress, node("p", "Обработано лекций — " + data.processed_count + " из " + data.lecture_ids.length +
            ". Можешь закрыть страницу и вернуться позже."));
        if (data.error_message) waiting.append(node("p", data.error_message));
        body.append(waiting);
        poll();
      }
    } catch (err) {
      if (!active()) return;
      status.classList.add("error");
      status.replaceChildren(problem(err) + " ", button("Обновить", () => load(), "text-link"));
    } finally {
      body.inert = false;
      if (!status.classList.contains("error")) status.textContent = "";
    }
  }
  void load();
  return () => { stopped = true; clearTimeout(timer); clear?.(); };
}
