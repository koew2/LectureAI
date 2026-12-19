import { button, icon, node } from "./study-tools.js";
import { billingError } from "./billing.js";

const path = "/smart/review";
const grades = { again: "Не помню", hard: "Сложно", good: "Помню", easy: "Легко" };
const primary = "button primary small";
const date = new Intl.DateTimeFormat("ru-RU", { dateStyle: "medium", timeStyle: "short" });
const when = (value) => date.format(new Date(value));

export function reviewInterval(minutes) {
  if (minutes < 1440) return minutes + " мин";
  const days = minutes / 1440;
  const word = { one: "день", few: "дня" }[new Intl.PluralRules("ru").select(days)] || "дней";
  return days + " " + word;
}

function link(title, href, style = "text-link") {
  const a = node("a", title, style);
  a.href = href;
  return a;
}

function notice(text = "") {
  const message = node("p", text, "notice");
  message.setAttribute("role", "status");
  return message;
}

function question(card, lectureName, rate) {
  const box = node("section", undefined, "review-card");
  const head = node("div", undefined, "extra-row");
  const title = lectureName({ id: card.lecture_id, filename: card.filename });
  head.append(node("small", card.studied ? "Уже изучено" : card.version ? "Повторение" : "Новая карточка"),
    link(title, "#study/lecture/" + card.lecture_id + "/cards"));
  const answer = node("div", undefined, "review-answer");
  answer.tabIndex = -1;
  answer.hidden = true;
  answer.append(node("strong", "Ответ"), node("p", card.answer));
  const choices = node("div", undefined, "review-choices");
  for (const [value, label] of Object.entries(grades)) {
    const choice = button(label, () => rate(card, value), "button outline review-" + value);
    choice.append(node("small", "через " + reviewInterval(card.intervals[value])));
    choices.append(choice);
  }
  answer.append(node("strong", "Как получилось вспомнить?"), choices,
    node("small", "«Помню» и «Легко» отмечают карточку как изученную. Две другие оценки снимают отметку."));
  const reveal = button("Показать ответ", () => {
    reveal.hidden = true;
    answer.hidden = false;
    answer.focus();
  }, primary);
  box.append(head, node("h3", card.question), reveal, answer);
  return box;
}

function history(rows) {
  const details = node("details", undefined, "review-history");
  details.append(node("summary", "Последние ответы"));
  for (const item of rows) {
    const entry = node("div");
    entry.append(node("small", when(item.answered_at) + " · " + grades[item.rating]),
      node("strong", item.question || "Материалы лекции изменились"),
      node("small", "Повторение назначено на " + when(item.due_at)));
    details.append(entry);
  }
  return details;
}

function drawQueue(root, data, lectureName, load) {
  const { card, due, total, answered_today, later_today, next_at, recent } = data;
  const row = node("div", undefined, "extra-row");
  const title = node("h2", card ? "К повторению сейчас — " + due :
    !total ? "Пока нет карточек" : later_today ? "Пора на перерыв" : "На сегодня всё!");
  title.tabIndex = -1;
  row.append(title, button("Обновить", () => load(), "text-link"));
  root.replaceChildren(row);
  if (total) {
    root.append(node("small", "Ответов сегодня — " + answered_today + " · Позже сегодня — " + later_today));
    const progress = node("progress");
    progress.setAttribute("aria-label", "Повторение на сегодня");
    progress.max = Math.max(1, answered_today + due + later_today);
    progress.value = answered_today;
    root.append(progress);
  }
  if (card) {
    root.append(question(card, lectureName, load));
  } else if (total) {
    if (next_at) root.append(node("p", "Следующая карточка появится " + when(next_at) + "."));
    root.append(link("Открыть все карточки", "#study/cards"));
  } else {
    root.append(node("p", "Когда лекция будет готова, её карточки появятся здесь."),
      link("Загрузить лекцию", "#study/upload", primary));
  }
  if (recent.length) root.append(history(recent));
  return title;
}

function timeZoneSelect(selected) {
  const select = node("select");
  const common = {
    UTC: "Всемирное время (UTC)", "Europe/Kaliningrad": "Калининград", "Europe/Moscow": "Москва",
    "Europe/Samara": "Самара", "Asia/Yekaterinburg": "Екатеринбург", "Asia/Omsk": "Омск",
    "Asia/Novosibirsk": "Новосибирск", "Asia/Krasnoyarsk": "Красноярск", "Asia/Irkutsk": "Иркутск",
    "Asia/Yakutsk": "Якутск", "Asia/Vladivostok": "Владивосток", "Asia/Magadan": "Магадан",
    "Asia/Kamchatka": "Камчатка",
  };
  const others = Intl.supportedValuesOf?.("timeZone") || [];
  for (const zone of new Set([selected, ...Object.keys(common), ...others])) {
    select.add(new Option(common[zone] || zone.replaceAll("_", " "), zone));
  }
  return select;
}

function drawReminder(box, data, localZone, save) {
  const row = node("div", undefined, "extra-row");
  const heading = node("h3", "Напоминания в Telegram");
  heading.prepend(icon("send"));
  row.append(heading);
  box.replaceChildren(row);
  if (data.enabled) {
    row.append(button("Отключить", () => save({ enabled: false, send_time: data.send_time,
      time_zone: data.time_zone }), "text-link"));
  }
  if (!data.allowed) {
    if (!data.configured) box.append(node("p", "Бот сейчас отключён. Повторять карточки можно на сайте."));
    else if (!data.linked) box.append(node("p", "Бот может раз в день присылать число карточек к повторению."),
      link("Подключить Telegram", "#study/telegram"));
    else box.append(node("p", "Бот работает в тестовом режиме. Напоминания для этого чата пока недоступны."));
    return;
  }
  box.append(node("p", data.enabled ? "Включены. Если пора повторить карточки, бот пришлёт их количество." :
    "Бот будет писать раз в день, только если есть карточки к повторению."));
  const form = node("form", undefined, "review-form");
  const at = node("input");
  Object.assign(at, { type: "time", required: true, value: data.send_time });
  const zone = timeZoneSelect(data.time_zone || localZone);
  for (const [label, field] of [["Время", at], ["Часовой пояс", zone]]) {
    const group = node("label", label);
    group.append(field);
    form.append(group);
  }
  const submit = node("button", data.enabled ? "Сохранить" : "Включить напоминания", primary);
  submit.type = "submit";
  form.append(submit);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    save({ enabled: true, send_time: at.value, time_zone: zone.value });
  });
  box.append(form);
}

export function showReview(root, { api, json, lectureName }) {
  const queue = node("section", undefined, "review-queue");
  const reminder = node("section", undefined, "extra-box review-reminder");
  const status = notice("Загружаем карточки…");
  const reminderStatus = notice();
  const localZone = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  const query = "?time_zone=" + encodeURIComponent(localZone);
  root.replaceChildren(status, queue, reminder, reminderStatus);
  let live = true;
  let timer;
  async function load(card, rating) {
    if (!live || queue.inert) return;
    clearTimeout(timer);
    queue.inert = true;
    status.classList.remove("error");
    status.textContent = card ? "Сохраняем ответ…" : "Загружаем карточки…";
    try {
      const data = card
        ? await api(path + "/" + card.id + "/answers" + query, json({ version: card.version, rating }))
        : await api(path + query);
      if (!live) return;
      status.textContent = card ? "Следующее повторение этой карточки через " +
        reviewInterval(card.intervals[rating]) + "." : "";
      const title = drawQueue(queue, data, lectureName, load);
      if (card) {
        queue.inert = false;
        title.focus();
      }
      if (!data.card && data.next_at) {
        const delay = Date.parse(data.next_at) - Date.parse(data.now);
        timer = setTimeout(() => load(), Math.max(1000, Math.min(delay + 500, 86400000)));
      }
    } catch (error) {
      if (!live) return;
      status.textContent = billingError(error) + " ";
      status.classList.add("error");
      const stale = error.status === 404 || error.status === 409;
      status.append(button(stale ? "Обновить очередь" : "Повторить",
        () => stale ? load() : load(card, rating), "text-link"));
    } finally { queue.inert = false; }
  }
  async function preferences(changes) {
    if (!live || reminder.inert) return;
    reminder.inert = true;
    reminderStatus.classList.remove("error");
    reminderStatus.textContent = changes ? "Сохраняем настройки…" : "";
    try {
      const data = await api(path + "/reminder", changes && { ...json(changes), method: "PUT" });
      if (!live) return;
      drawReminder(reminder, data, localZone, preferences);
      reminderStatus.textContent = changes ? (data.enabled ?
        "Настройки сохранены." : "Напоминания отключены.") : "";
    } catch (error) {
      if (!live) return;
      reminderStatus.textContent = billingError(error) + " ";
      reminderStatus.classList.add("error");
      reminderStatus.append(button("Обновить настройки", () => preferences(), "text-link"));
    } finally { reminder.inert = false; }
  }
  void load();
  void preferences();
  return () => { live = false; clearTimeout(timer); };
}
