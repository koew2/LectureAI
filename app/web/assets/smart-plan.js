import { button, icon, lectureCount, node } from "./study-tools.js";
import { examDate } from "./exams.js";

const endpoint = "/smart/plan";
const catalogHash = "#study/smart/plan";
const primary = "button primary small";

export function planToday(timeZone, now = new Date()) {
  const parts = new Intl.DateTimeFormat("en", {
    timeZone, year: "numeric", month: "2-digit", day: "2-digit",
  }).formatToParts(now);
  return ["year", "month", "day"].map(type => parts.find(part => part.type === type).value).join("-");
}

export function planSourceKey(source) {
  if (source.exam_id) return "exam:" + source.exam_id;
  return source.subject_id ? "subject:" + source.subject_id : "unfiled";
}

export function planMaterial(task) {
  if (!task.lecture_id) return null;
  const tab = ({ cards: "cards", quiz: "quiz", mistake: "quiz" })[task.kind] || "summary";
  const label = ({ cards: "Карточки", quiz: "Тест", mistake: "Разбор теста" })[task.kind] || "Конспект";
  return { href: "#study/lecture/" + task.lecture_id + "/" + tab, label };
}

function link(text, href, style = "text-link") {
  const anchor = node("a", text, style);
  anchor.href = href;
  return anchor;
}

function accessMessage(root, detail) {
  const hint = node("section", undefined, "extra-intro");
  const title = detail?.min_plan === "student" ? "Student и Pro" : "Pro";
  const text = node("div");
  text.append(node("h2", "Персональный план доступен на " + title),
    node("p", "Распредели подготовку по дням с учётом своих результатов и свободного времени."));
  hint.append(icon("calendar"), text);
  if (detail?.plans_enabled) hint.append(link("Смотреть тарифы", "#study/billing", primary));
  else text.append(node("p", "На этом сервере тарифы пока отключены."));
  root.replaceChildren(hint);
}

function issue(error) {
  if (error.status === 404) return "Этот план или его материалы недоступны.";
  if (error.status === 409) return "Задания изменились или время на сегодня закончилось. Обнови план.";
  if (error.status === 422) return "Проверь цель, дату экзамена и число минут в день.";
  return error.message;
}

function planForm(plan, sources, save) {
  const form = node("form", undefined, "extra-box study-plan-form");
  const fields = node("div", undefined, "exam-fields");
  const timezone = plan?.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  const today = planToday(timezone);
  const date = node("input");
  Object.assign(date, {
    type: "date", min: today, id: "smart-plan-date", required: true,
    value: plan?.exam_date >= today ? plan.exam_date : "",
  });
  const minutes = node("input");
  Object.assign(minutes, {
    id: "smart-plan-minutes", type: "number", min: 5, max: 1440, step: 1,
    inputMode: "numeric", required: true, value: plan?.minutes_per_day ?? 30,
  });
  const goal = node("input");
  Object.assign(goal, {
    id: "smart-plan-goal", type: "text", required: true, maxLength: 180, value: plan?.goal || "",
    placeholder: "Например, объяснить законы Кеплера",
  });
  goal.addEventListener("input", () => goal.setCustomValidity(""));
  const source = node("select");
  source.id = "smart-plan-source";
  const message = node("p", "", "notice error");
  message.setAttribute("role", "alert");
  const submitText = plan ? "Сохранить изменения" : "Составить план";
  const submit = node("button", submitText, primary);
  submit.type = "submit";
  const field = (label, input) => {
    const box = node("label", label);
    box.append(input);
    return box;
  };
  form.append(node("h2", plan ? "Изменить план" : "План подготовки к экзамену"),
    node("p", plan ? "Выполненные задания останутся в истории." :
      "Сначала разберём ошибки, затем повторим темы из твоих лекций. На одно задание отведём пять минут."));
  if (!plan) {
    for (const item of sources) {
      const title = item.exam_id ? "Подборка «" + item.name + "», " + examDate(item.exam_date) : item.name;
      source.add(new Option(title + " · " + lectureCount(item.lecture_count), planSourceKey(item)));
    }
    let suggested = "";
    function choose() {
      const choice = sources[source.selectedIndex];
      if (!date.value || date.value === suggested) {
        suggested = choice.exam_date >= today ? choice.exam_date : "";
        date.value = suggested;
      }
    }
    source.addEventListener("change", choose);
    choose();
    form.append(field("Предмет или подборка", source));
  }
  fields.append(field("Дата экзамена", date), field("Минут в день", minutes));
  const actions = node("div", undefined, "extra-actions");
  actions.append(submit);
  form.append(field("Цель", goal), fields, node("small", "Часовой пояс — " + timezone + "."),
    message, actions);
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (form.inert) return;
    if (!goal.value.trim()) {
      goal.setCustomValidity("Напиши, к чему готовишься.");
      goal.reportValidity();
      return;
    }
    const data = {
      goal: goal.value.trim(), exam_date: date.value, minutes_per_day: minutes.valueAsNumber, timezone,
    };
    if (!plan) {
      const selected = sources[source.selectedIndex];
      data.subject_id = selected.subject_id;
      data.exam_id = selected.exam_id;
    }
    form.inert = true;
    submit.textContent = "Сохраняем…";
    message.textContent = "";
    try {
      await save(data);
    } catch (error) {
      message.textContent = error.status === 409 ? "Нет готовых лекций. Выбери другой предмет." : issue(error);
    } finally {
      form.inert = false;
      submit.textContent = submitText;
    }
  });
  return form;
}

function toggleForm(form, title) {
  form.hidden = true;
  const control = button(title, () => {
    form.hidden = !form.hidden;
    control.textContent = form.hidden ? title : "Свернуть";
    control.setAttribute("aria-expanded", String(!form.hidden));
    if (!form.hidden) form.querySelector("select, input").focus();
  });
  control.setAttribute("aria-expanded", "false");
  return control;
}

function catalog(root, { sources, items }, create) {
  const heading = node("div", undefined, "extra-row");
  if (items.length) heading.append(node("h2", "Мои планы"));
  root.replaceChildren(heading);
  if (sources.length) {
    const form = planForm(null, sources, create);
    if (items.length) heading.append(toggleForm(form, "Новый план"));
    root.append(form);
  } else {
    const empty = node("section", undefined, "extra-intro");
    const intro = node("div");
    intro.append(node("h2", "Начни с лекции"),
      node("p", "Когда конспект будет готов, составим план по твоим материалам."));
    empty.append(icon("calendar"), intro, link("Загрузить лекцию", "#study/upload", primary));
    root.append(empty);
  }
  for (const plan of items) {
    const item = link("", catalogHash + "/" + plan.id, "exam-item");
    const title = node("div");
    title.append(node("strong", plan.goal), node("small", plan.source_name + " · " +
      plan.minutes_per_day + " мин в день"));
    item.append(icon("calendar"), title, node("span", examDate(plan.exam_date)));
    root.append(item);
  }
}

function taskRow(task, remaining, updateTasks) {
  const done = Boolean(task.completed_on);
  const row = node("div", undefined, "study-plan-task");
  const label = node("label");
  const check = node("input");
  Object.assign(check, {
    type: "checkbox", checked: done, id: "smart-task-" + task.id,
    disabled: !done && task.minutes > remaining,
  });
  const status = node("span", "", "sr-only");
  status.setAttribute("role", "status");
  const error = node("div", "", "notice error");
  error.setAttribute("role", "alert");
  async function change(refresh = false) {
    status.textContent = refresh ? "Обновляем задания…" : "Сохраняем отметку…";
    error.replaceChildren();
    try {
      if (refresh) await updateTasks();
      else await updateTasks(task.id, check.checked);
    } catch (err) {
      check.checked = done;
      status.textContent = "";
      error.textContent = issue(err);
      if (refresh || err.status === 409) error.append(" ", button("Обновить", () => change(true), "text-link"));
      else error.append(" ", button("Повторить", () => check.click(), "text-link"));
    }
  }
  check.addEventListener("change", () => change());
  label.append(check, node("span", task.title), status);
  row.append(label);
  const target = planMaterial(task);
  if (target) row.append(link(target.label, target.href));
  row.append(error);
  return row;
}

function scheduleView(body, plan, updateTasks) {
  const { schedule: s } = plan;
  const exam = plan.exam_date === s.today;
  const past = plan.exam_date < s.today;
  const header = node("section", undefined, "extra-note study-plan-goal");
  const course = plan.exam_id ? link(plan.source_name, "#study/exams/" + plan.exam_id) :
    node("strong", plan.source_name);
  const caption = node("div", undefined, "extra-row");
  caption.append(course, node("span", "Экзамен " + examDate(plan.exam_date)));
  const total = s.completed.length + s.days.reduce((n, d) => n + d.tasks.length, 0) + s.unscheduled;
  const progress = node("progress");
  progress.value = s.completed.length;
  progress.max = total || 1;
  progress.setAttribute("aria-label", "Выполнено заданий");
  const stats = node("div", undefined, "extra-row");
  stats.append(node("span", past ? "Выполнено заданий — " + s.completed.length :
    "Выполнено " + s.completed.length + " из " + total), node("span", plan.minutes_per_day + " мин в день"));
  header.append(caption, node("h2", plan.goal));
  if (!past && total) header.append(progress);
  header.append(stats);
  body.replaceChildren(header);
  if (past) body.append(node("p", "Дата экзамена прошла. Для пересдачи укажи новую дату."));
  else if (!s.lecture_count) body.append(node("p", "В этом плане пока нет доступных конспектов."));
  else if (exam) body.append(node("p", "Экзамен сегодня. Только короткое повторение до десяти минут."));
  else if (s.mistakes) body.append(node("p", "Сначала поработай над ошибками в последних ответах. После пересдачи план обновится."));
  if (s.unscheduled && !exam) body.append(node("p", "На все задания не хватает ещё " +
    (s.unscheduled * 5) + " мин. Можно увеличить время в день или перенести дату экзамена.", "study-plan-shortfall"));
  if (!past && s.lecture_count && !s.days.length && !s.unscheduled) {
    body.append(node("p", "Все задания выполнены. Удачи на экзамене!"));
  } else if (s.days.length && s.days[0].date !== s.today) {
    body.append(node("p", "На сегодня всё. Следующее занятие — " + examDate(s.days[0].date, true) + "."));
  }
  const timeline = node("div", undefined, "study-plan-timeline");
  for (const day of s.days) {
    const section = node("section", undefined, "study-plan-day");
    const date = node("time", day.date === s.today ? "Сегодня" : examDate(day.date, true));
    date.dateTime = day.date;
    if (day.date === s.today) date.setAttribute("aria-current", "date");
    date.append(node("small", day.tasks.reduce((n, t) => n + t.minutes, 0) + " мин"));
    const list = node("div");
    for (const task of day.tasks) list.append(taskRow(task, s.remaining_today, updateTasks));
    section.append(date, list);
    timeline.append(section);
  }
  body.append(timeline);
  if (s.completed.length) {
    const history = node("details", undefined, "study-plan-history");
    history.append(node("summary", "Выполненные задания (" + s.completed.length + ")"));
    history.open = !s.days.length;
    let previous;
    for (const task of s.completed) {
      if (task.completed_on !== previous) {
        previous = task.completed_on;
        history.append(node("h3", examDate(task.completed_on)));
      }
      history.append(taskRow(task, s.remaining_today, updateTasks));
    }
    body.append(history);
  }
}

export function showPlan(root, { api, json, route }) {
  let stopped = false;
  const path = endpoint + (route.id ? "/" + route.id : "");
  const body = node("div", undefined, "study-plan");
  const schedule = node("div");
  const status = node("p", "", "sr-only");
  status.setAttribute("role", "status");
  root.replaceChildren(body, status);
  async function send(url, data, method) {
    try {
      return await api(url, { ...json(data), method });
    } catch (err) {
      if (!stopped && err.status === 403) accessMessage(body, err.detail);
      throw err;
    }
  }
  async function create(data) {
    const plan = await send(path, data, "POST");
    if (!stopped) location.hash = catalogHash + "/" + plan.id;
  }
  function showDetails(plan) {
    const top = node("div", undefined, "extra-row");
    const form = planForm(plan, [], save);
    const past = plan.exam_date < plan.schedule.today;
    top.append(link("← Мои планы", catalogHash), toggleForm(form, past ? "Новая дата" : "Изменить план"));
    body.replaceChildren(top, form, schedule);
    scheduleView(schedule, plan, updateTasks);
  }
  async function save(data) {
    if (stopped || body.inert) return;
    body.inert = true;
    try {
      const plan = await send(path, data, "PUT");
      if (stopped) return;
      showDetails(plan);
    } finally { body.inert = false; }
    status.textContent = "План обновлён.";
    body.querySelector("button").focus();
  }
  async function updateTasks(id, done) {
    if (stopped || body.inert) return;
    const keepOpen = body.querySelector("details")?.open;
    body.inert = true;
    try {
      const plan = id ? await send(path + "/tasks/" + id, { done }, "PUT") : await api(path);
      if (stopped) return;
      // Changing or reloading a task must not replace the student's unfinished form.
      scheduleView(schedule, plan, updateTasks);
      status.textContent = !id ? "Задания обновлены." : done ? "Задание выполнено." : "Отметка снята.";
      const history = body.querySelector("details");
      if (history && keepOpen) history.open = true;
    } finally {
      body.inert = false;
    }
    const next = body.querySelector(".study-plan-timeline input:enabled, summary") || body.querySelector("button");
    next?.focus({ preventScroll: true });
  }
  async function load() {
    body.replaceChildren(node("p", "Загружаем план…"));
    try {
      const data = await api(path);
      if (stopped) return;
      if (route.id) showDetails(data);
      else catalog(body, data, create);
    } catch (err) {
      if (stopped) return;
      if (err.status === 403) accessMessage(body, err.detail);
      else {
        body.replaceChildren(node("p", issue(err), "notice error"), button("Повторить", load));
        if (route.id) body.append(" ", link("Мои планы", catalogHash));
      }
    }
  }
  void load();
  return () => { stopped = true; };
}
