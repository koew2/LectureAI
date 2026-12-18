import { button, icon, node } from "./study-tools.js";
import { billingError } from "./billing.js";

const primary = "button primary small";

export function referralCode(search) {
  const values = new URLSearchParams(search).getAll("ref");
  return values.length === 1 && /^[a-zA-Z0-9_-]{32}$/.test(values[0]) ? values[0] : null;
}

function link(label, href, style = "text-link") {
  const a = node("a", label, style);
  a.href = href;
  if (href.startsWith("https://t.me/")) {
    a.target = "_blank";
    a.rel = "noopener noreferrer";
  }
  return a;
}

function intro(heading, text, symbol) {
  const block = node("section", undefined, "extra-intro");
  const content = node("div");
  content.append(node("h2", heading), node("p", text));
  block.append(icon(symbol), content);
  return block;
}

function invitations(page, data, refresh) {
  if (!data.enabled) {
    page.append(node("p", "Приглашения доступны, когда включён баланс минут."));
    return;
  }
  const trial = data.count_trial ? "Сохранённая проба до 5 минут тоже считается." : "Гостевая проба не учитывается.";
  const banner = intro("По " + data.bonus_minutes + " минут каждому",
    "Отправь ссылку одногруппнику. Когда он зарегистрируется по ней, подтвердит почту и успешно обработает первую лекцию, вы оба получите бонус. " + trial, "gift");
  const copy = node("div", undefined, "inline-field");
  const url = node("input");
  url.setAttribute("aria-label", "Персональная ссылка");
  url.readOnly = true;
  url.value = location.origin + "/?ref=" + encodeURIComponent(data.code);
  const status = node("p", "", "notice");
  status.setAttribute("role", "status");
  const action = button("Скопировать ссылку", async () => {
    try {
      await navigator.clipboard.writeText(url.value);
      status.textContent = "Ссылка скопирована.";
    } catch {
      url.select();
      status.textContent = "Ссылка выделена. Скопируй её вручную.";
    }
  }, primary);
  copy.append(url, action);
  banner.append(copy, status);
  page.append(banner);
  if (data.received) {
    const { bonus_minutes, rewarded_at, count_trial } = data.received;
    const message = rewarded_at
      ? "Ты получил бонус за регистрацию по приглашению — " + bonus_minutes + " мин."
      : "Ты здесь по приглашению. Чтобы получить " + bonus_minutes + " мин, обработай первую лекцию" +
        (count_trial ? " или сохрани готовую пробу." : " после регистрации.");
    const note = node("div", message + " ", "extra-note");
    if (!rewarded_at) note.append(link("Загрузить лекцию", "#study/upload"));
    page.append(note);
  }
  const head = node("div", undefined, "extra-row");
  head.append(node("h2", "Мои приглашения"), button("Обновить", refresh, "text-link"));
  const stats = node("dl", undefined, "invite-stats");
  for (const [title, value] of [
    ["Зарегистрировались", data.invited_count],
    ["Получили бонус", data.rewarded_count],
    ["Начислено мне", data.earned_minutes + " мин"],
  ]) {
    const item = node("div");
    item.append(node("dt", title), node("dd", value));
    stats.append(item);
  }
  page.append(head, stats, node("p", "Бонус начисляется один раз за каждого нового участника. Сначала расходуются минуты тарифа, оставшиеся бонусы переходят на следующий месяц."),
    link("Баланс и история операций →", "#study/billing"));
}

function telegram(page, data, execute) {
  const actions = node("div", undefined, "extra-actions");
  const cancel = button(data.linked ? "Отключить Telegram" : "Отменить привязку", () => {
    if (!data.linked || window.confirm("Отключить Telegram? Загруженные лекции сохранятся в кабинете.")) {
      execute("", { method: "DELETE" });
    }
  }, "text-link");
  if (!data.enabled) {
    page.append(intro("Бот сейчас отключён", data.linked
      ? "Привязка сохранена. Все загруженные записи доступны в кабинете."
      : "Пока можно загружать записи через сайт.", "send"));
    actions.append(link("Загрузить лекцию", "#study/upload", primary));
    if (data.linked) actions.append(cancel);
    page.append(actions);
    return;
  }
  const max = data.max_bytes / 1_000_000;
  const limit = max < 1 ? data.max_bytes + " байт" : max.toLocaleString("ru-RU", { maximumFractionDigits: 2 }) + " МБ";
  const name = "@" + data.bot_username;
  const title = data.linked ? "Telegram подключён" + (data.username ? " · @" + data.username : "") :
    "Отправляй лекции в " + name;
  const text = "В личном чате бот принимает голосовые и файлы MP3, WAV, M4A и OGG до " + limit +
    ". Готовые материалы появятся в кабинете. Действуют те же лимиты, что и на сайте.";
  const panel = node("section", undefined, "extra-box");
  page.append(intro(title, text, "send"));
  if (data.linked) {
    panel.append(node("h2", "Как отправить запись"),
      node("p", "Пришли боту аудио и подтверди обработку, если он попросит. Команда /status покажет состояние записи. Когда всё будет готово, бот отправит ссылку на лекцию."));
    actions.append(link("Открыть бота", "https://t.me/" + data.bot_username, primary));
    actions.append(cancel);
  } else {
    const create = button(data.expires_at ? "Создать новую ссылку" : "Подключить Telegram",
      () => execute("/link", { method: "POST" }), data.expires_at ? "text-link" : primary);
    if (!data.expires_at) {
      panel.append(node("h2", "Привяжи свой аккаунт"),
        node("p", "Создай одноразовую ссылку, открой бота и нажми «Старт». Введи здесь код из его сообщения. Не пересылай ссылку и код другим людям."));
      actions.append(create);
    } else {
      const until = new Date(data.expires_at).toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
      panel.append(node("h2", "Подтверди привязку"),
        node("p", "Ссылка и код действуют до " + until + ". Никому их не передавай."));
      if (data.url) {
        panel.append(link("Открыть " + name, data.url, primary), node("p", "Нажми «Старт» в чате и введи код от бота."));
      } else if (!data.awaiting_code) {
        panel.append(node("p", "Если ссылка потерялась, создай новую и нажми «Старт» в чате."));
      }
      const form = node("form", undefined, "inline-field");
      const code = node("input");
      Object.assign(code, { id: "telegram-code", required: true, inputMode: "numeric",
        placeholder: "6 цифр", pattern: "[0-9]{6}", maxLength: 6, autocomplete: "one-time-code" });
      const label = node("label", "Код из Telegram");
      label.htmlFor = code.id;
      const submit = node("button", "Подтвердить", primary);
      submit.type = "submit";
      form.append(code, submit);
      form.addEventListener("submit", (event) => {
        event.preventDefault();
        execute("/confirm", { code: code.value });
      });
      panel.append(label, form);
      actions.append(create, cancel);
    }
  }
  panel.append(actions);
  page.append(panel, link("Загрузить большой файл через сайт →", "#study/upload"));
}

export function showConnections(root, { api, json, route, refreshBalance }) {
  const page = node("div");
  const status = node("p", "Загружаем…", "notice");
  status.setAttribute("role", "status");
  root.replaceChildren(page, status);
  let current = true;
  async function load(suffix = "", options) {
    if (!current || page.inert) return;
    page.inert = true;
    status.classList.remove("error");
    status.textContent = "Загружаем…";
    try {
      const data = await api("/" + route.page + suffix, suffix === "/confirm" ? json(options) : options);
      if (!current) return;
      page.replaceChildren();
      status.textContent = "";
      if (route.page === "referrals") {
        invitations(page, data, () => load());
        void refreshBalance();
      } else telegram(page, data, load);
    } catch (error) {
      if (!current) return;
      if (!page.childElementCount) page.append(button("Повторить", () => load()));
      status.textContent = billingError(error);
      status.classList.add("error");
    } finally { page.inert = false; }
  }
  void load();
  return () => { current = false; };
}
