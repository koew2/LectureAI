import { attemptId, button, durationLabel, node } from "./study-tools.js";
import { amount, demoLink, openPreview, planNames as titles, previewProduct, renderPlans } from "./pricing.js";

const el = (id) => document.getElementById(id);
const outcomes = {
  pending: "Ожидает подтверждения", authorized: "Сумма зарезервирована",
  capturing: "Подтверждаем списание", canceling: "Снимаем резерв",
  succeeded: "Оплачено", canceled: "Оплата отменена", failed: "Оплата не прошла",
};
const date = new Intl.DateTimeFormat("ru-RU", { dateStyle: "medium", timeStyle: "short" });
const when = (value) => date.format(new Date(value));
const minutes = (value) => value.toLocaleString("ru-RU") + " мин";
const primary = "button primary small";
const billingHash = "#study/billing";

export function billingError(error) {
  if (error.detail === "Not enough minutes") return "Минут не хватает. Выбери тариф или дождись обновления баланса.";
  if (error.detail === "Daily question limit reached") return "На сегодня вопросы закончились. Время обновления лимита указано в разделе «Тариф и баланс».";
  if (typeof error.detail === "string" && /[А-Яа-яЁё]/.test(error.detail)) return error.detail;
  return error.message;
}

export function confirmationLink(value) {
  try {
    const url = new URL(value);
    if (url.protocol === "https:" && !url.username && !url.password && !url.port &&
        /(^|\.)(yookassa|yoomoney)\.ru$/.test(url.hostname)) return url.href;
  } catch { /* No payment redirect until a verified URL is available. */ }
  return null;
}

export function quoteOptions(quote, account) {
  const pending = account.payments.find((item) => item.status === "pending");
  return {
    pending,
    canStart: pending?.quote_id !== quote.id &&
      (account.unlimited || account.minutes_available >= quote.minutes),
    canBuy: !pending && quote.single_available && !account.unlimited,
  };
}

export function operation(item) {
  if (item.product) return [titles[item.product] + " · " + outcomes[item.status], amount(item.price)];
  const heading = {
    reserve: "В резерве на обработку", charge: "Списано из резерва", release: "Возврат минут",
    activate: "Тариф " + titles[item.plan], renew: "Продление " + titles[item.plan],
    referral: "Бонус за приглашение",
  };
  const sign = { charge: "−", release: "+", activate: "+", renew: "+", referral: "+" };
  return [heading[item.kind], (sign[item.kind] || "") + minutes(item.minutes)];
}

function link(text, href, style = "text-link") {
  const a = node("a", text, style);
  a.href = href;
  return a;
}

function entry(label, note, end) {
  const line = node("li", undefined, "billing-entry");
  const left = node("div");
  left.append(node("strong", label), node("small", note));
  line.append(left, end);
  return line;
}

function meter(heading, left, limit, detail) {
  const group = node("div");
  const bar = node("progress");
  bar.setAttribute("aria-label", heading);
  bar.max = limit || 1;
  bar.value = left || 0;
  group.append(node("div", heading), node("strong", left + " из " + limit), bar, node("small", detail));
  return group;
}

function renderBalance(account) {
  const { plan, unlimited, minutes_available: left, minutes_limit: limit } = account;
  const title = titles[plan];
  const until = when(account.period_end);
  const other = unlimited ? "Без ограничений" : minutes(left);
  el("billing-shortcut").textContent = title + " · " + other;
  el("billing-shortcut").hidden = false;
  el("billing-chat").textContent = unlimited ? "Вопросы без ограничений" :
    "Осталось вопросов на сегодня — " + account.questions_available + " из " + account.questions_limit;
  const panel = el("billing-balance");
  panel.replaceChildren(node("h2", title));
  if (unlimited) {
    panel.append(node("p", "Минуты и вопросы остаются безлимитными на любом тарифе."));
    if (plan !== "free") panel.append(node("p", "Функции " + title + " доступны до " + until + "."));
    return;
  }
  const foot = plan === "free" ? "Минуты обновятся " + until + "." :
    "Тариф действует до " + until + ". Затем включится Free. Автопродления нет.";
  panel.append(
    node("p", foot),
    meter("Осталось минут", left, limit,
      "Потрачено " + account.minutes_used + " · в резерве " + account.minutes_reserved),
    meter("Осталось вопросов на сегодня", account.questions_available, account.questions_limit,
      "Лимит обновится " + when(account.questions_reset_at)),
  );
  if (account.bonus_available || account.bonus_reserved || account.bonus_used) {
    panel.append(node("p", "Из остатка " + minutes(account.bonus_available) +
      " бонусных. Сначала расходуются минуты тарифа. Бонусы не сгорают."));
  }
}

function renderHistory({ history, payments }) {
  const items = [...history, ...payments].sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at));
  const list = el("billing-history");
  list.replaceChildren();
  for (const item of items) {
    const [label, value] = operation(item);
    const row = entry(label, when(item.created_at), node("b", value));
    if (item.kind !== "referral" && item.bonus_minutes) {
      row.firstChild.append(node("small", "В том числе бонусных — " + minutes(item.bonus_minutes)));
    }
    if (item.lecture_id) row.firstChild.append(link(item.filename || "К лекции", "#study/lecture/" + item.lecture_id + "/summary"));
    list.append(row);
  }
  if (!items.length) list.append(node("li", "Здесь появятся платежи, резерв и списания минут.", "muted"));
}

export function createBilling({ request, api, json, showAuth, openLecture }) {
  const dialog = el("billing-dialog");
  const body = el("billing-body");
  const notice = el("billing-notice");
  let user;
  let catalog;
  let account;
  let pageRevision = 0;
  let step = 0;
  let currentLecture;
  let selectedPlan;
  let previewPlan;
  let pendingId;
  let poll;
  let loadingPlans;
  let sessionReady = false;

  function choose(plan) {
    if (!user) {
      selectedPlan = plan.id;
      showAuth(plan.id === "free", "billing");
      return;
    }
    const payload = { product: plan.id, price: plan.price, request_id: attemptId() };
    const renew = account.plan === plan.id;
    view(renew ? "Продлить " + titles[plan.id] : "Тариф " + titles[plan.id],
      node("strong", amount(plan.price) + " за месяц"),
      node("p", account.unlimited ? "Дополнительные функции на месяц. Твой безлимит минут и вопросов сохранится."
        : renew ? "Срок продлится на месяц с " + when(account.period_end) +
        ". К остатку сразу добавим " + minutes(plan.minutes) + "." :
        "После оплаты доступны " + minutes(plan.minutes) +
        " на месяц. Вопросов в день — " + plan.questions + "."),
      node("p", "Без автопродления."),
      button("Перейти к оплате", () => purchase(payload), primary),
    );
  }

  function planAction(plan, personal) {
    const { id } = plan;
    if (catalog.demo_url || (!personal && catalog.mode === "demo" && catalog.main_url)) {
      if (id !== "free") return demoLink(catalog, plan);
      return link(personal ? "Загрузить материал" : "Начать с пробы",
        personal ? "#study/upload" : "#workspace", "button outline small");
    }
    if (id === "single") {
      if (personal) return link("Выбрать запись", "#study/upload", primary);
      return button("Войти и загрузить", () => { selectedPlan = id; showAuth(false, "billing"); }, primary);
    }
    if (personal) {
      if (id === "free") return node("small", account.plan === id ? "Твой тариф" : "После окончания подписки");
      if (account.plan !== "free" && account.plan !== id) {
        return node("small", "После " + when(account.period_end));
      }
      if (account.payments.some(p => p.status === "pending")) return node("small", "Ожидаем оплату");
    }
    const current = personal && account.plan === id;
    const label = id === "free" ? "Начать бесплатно" :
      (current ? "Продлить " : "Выбрать ") + titles[id];
    return button(label, () => choose(plan), id === "student" || current ? primary : undefined);
  }

  function plans(target, personal) {
    renderPlans(el(target), catalog, (plan) => planAction(plan, personal), {
      personal, unlimited: personal && !!account?.unlimited,
    });
  }

  function view(title, ...children) {
    step++;
    pendingId = null;
    el("billing-title").textContent = title;
    body.replaceChildren(...children);
    body.inert = false;
    body.removeAttribute("aria-busy");
    notice.textContent = "";
    if (!dialog.open) dialog.showModal();
    dialog.scrollTop = 0;
    el("billing-title").focus({ preventScroll: true });
  }

  // An old response must not reopen a dismissed checkout or enter the next account.
  async function submit(path, options, apply) {
    if (body.inert) return;
    const active = step;
    const owner = user;
    body.inert = true;
    body.setAttribute("aria-busy", "true");
    notice.classList.remove("error");
    notice.textContent = "Обрабатываем запрос…";
    try {
      const result = await api("/billing/" + path, options);
      if (user === owner && step === active && dialog.open) apply(result);
    } catch (error) {
      if (owner !== user || step !== active) return;
      notice.classList.add("error");
      notice.textContent = billingError(error);
    } finally {
      if (step === active) {
        body.inert = false;
        body.removeAttribute("aria-busy");
      }
      if (owner === user) void refresh();
    }
  }

  function purchase(payload) {
    // Reuse the request ID on a retry even when the previous response was lost.
    return submit("payments", json(payload), payment);
  }

  function open(id, filename) {
    dialog.close();
    openLecture(id, filename);
  }

  function payment(item) {
    const { id, status, product, lecture_id: lecture } = item;
    const path = "payments/" + id;
    const summary = node("strong", titles[product] + " · " + amount(item.price));
    if (status === "pending") {
      if (catalog.mode === "demo") {
        const simulate = (outcome) => submit(path + "/simulate", json({ outcome }), payment);
        view("Тестовая оплата", summary,
          node("p", product === "single" ? "Зарезервируем сумму до готовности лекции. При сбое снимем резерв." :
            "После подтверждения сразу начислим минуты."),
          button("Подтвердить оплату", () => simulate("success"), primary),
          button("Отменить оплату", () => simulate("cancel")),
          button("Проверить отказ", () => simulate("failure"), "text-link"),
        );
      } else {
        const url = confirmationLink(item.confirmation_url);
        const action = url ? link("Перейти в ЮKassa", url, primary) :
          node("p", "Ссылка пока недоступна. Проверь статус через минуту.");
        if (url) { action.target = "_blank"; action.rel = "noopener noreferrer"; }
        view("Оплата в ЮKassa", summary, node("p", "Используй только тестовые данные. После оплаты вернись сюда."),
          action, button("Проверить статус", () => submit(path + "/refresh", { method: "POST" }, payment)));
      }
      pendingId = id;
      return;
    }
    if (lecture && ["authorized", "capturing", "succeeded"].includes(status)) return open(lecture);
    const success = status === "succeeded";
    view(outcomes[status], summary,
      node("p", success ? "Тариф активирован. Проверь условия в кабинете." :
        status === "canceling" ? "Освобождаем сумму. Дождись подтверждения." :
          "Списания не было. Можешь вернуться к выбору способа оплаты."),
      button("Тариф и баланс", goToBilling, primary),
    );
  }

  function goToBilling() {
    dialog.close();
    if (location.hash !== billingHash) location.hash = billingHash;
  }

  function quote(offer) {
    const { canStart, canBuy, pending } = quoteOptions(offer, account);
    const text = durationLabel(Math.ceil(offer.duration)) + " аудио" +
      (account.unlimited ? "." : ". Нужно " + minutes(offer.minutes) +
        ", доступно " + minutes(account.minutes_available) + ".");
    view("Обработка лекции", node("strong", offer.filename), node("p", text),
      node("small", "Подтверди до " + when(offer.expires_at) + "."));
    if (canStart) {
      if (!account.unlimited) body.append(node("p",
        "По тарифу — 0 ₽. Округляем вверх до минуты. Спишем резерв за готовый результат, при сбое вернём минуты."));
      body.append(button(account.unlimited ? "Обработать" : "Использовать " + minutes(offer.minutes),
        () => submit("quotes/" + offer.id + "/start", { method: "POST" },
          (result) => open(result.id, offer.filename)), primary));
    } else if (pending?.quote_id !== offer.id) {
      const suitable = catalog.plans.find((p) => p.price > 0 && (account.plan === "free"
        ? p.minutes + (account.bonus_available || 0) >= offer.minutes
        : p.id === account.plan && p.minutes + account.minutes_available >= offer.minutes));
      const option = suitable ? "Подойдёт " + titles[suitable.id] + " за " + amount(suitable.price) + " в месяц."
        : "Проверь доступные тарифы и дату пополнения баланса.";
      body.append(node("p", "Минут не хватает. " + option));
    }
    if (pending?.quote_id === offer.id) body.append(button("Продолжить оплату", () => payment(pending)));
    else if (pending) body.append(node("small", "Ещё одна оплата ждёт подтверждения в разделе «Тариф и баланс»."));
    else if (canBuy) {
      const payload = { product: "single", quote_id: offer.id, request_id: attemptId(), price: catalog.single_price };
      body.append(button("Разово за " + amount(payload.price), () => purchase(payload)),
        node("small", "Без расхода минут тарифа. Сумму спишем только за готовую лекцию."));
    } else if (!account.unlimited) body.append(node("small", "Разовая оплата доступна до " + minutes(catalog.single_max_minutes) + "."));
    body.append(button("Тариф и баланс", goToBilling, "text-link"));
  }

  function renderPending() {
    const list = el("billing-pending");
    list.replaceChildren();
    for (const item of account.payments) {
      if (item.status === "pending") {
        list.append(entry(titles[item.product] + " · " + amount(item.price), outcomes.pending,
          button("Продолжить оплату", () => payment(item), primary)));
      }
    }
    for (const offer of account.quotes) {
      if (account.payments.some((p) => p.quote_id === offer.id && p.status === "pending")) continue;
      list.append(entry(offer.filename, minutes(offer.minutes) + " · до " + when(offer.expires_at),
        button("Выбрать способ", () => quote(offer))));
    }
    el("billing-waiting").hidden = !list.childElementCount;
    el("billing-resume").hidden = !list.childElementCount;
  }

  function renderLecture() {
    const id = currentLecture?.id;
    const label = el("billing-lecture");
    label.textContent = "";
    if (!id || !account) return;
    const item = account.payments.find((p) => p.lecture_id === id);
    const event = account.history.find((row) => row.lecture_id === id);
    if (event && (!item || Date.parse(event.created_at) > Date.parse(item.created_at))) {
      label.textContent = operation(event).join(" · ");
    } else if (item) label.textContent = operation(item).join(" · ");
  }

  async function refresh() {
    if (!catalog) return load();
    if (!user || catalog.mode === "off") return;
    clearTimeout(poll);
    const version = ++pageRevision;
    try {
      const result = await api("/billing/account");
      if (version !== pageRevision) return;
      account = result;
      el("billing-status").textContent = "";
      renderBalance(account);
      renderPending();
      plans("billing-plans", true);
      renderHistory(account);
      renderLecture();
      if (pendingId && dialog.open && !body.inert) {
        const latest = account.payments.find((p) => p.id === pendingId);
        if (latest && latest.status !== "pending") payment(latest);
      }
      if (previewPlan) {
        const plan = catalog.plans.find((p) => p.id === previewPlan);
        previewPlan = null;
        if (plan && location.hash === billingHash && !dialog.open &&
            account.plan === "free" && !account.payments.some((p) => p.status === "pending")) choose(plan);
      }
      const processing = account.payments.some((p) => ["capturing", "canceling"].includes(p.status));
      const waiting = catalog.mode === "yookassa_test" && account.payments.some((p) => p.status === "pending");
      const running = account.minutes_reserved || account.payments.some((p) => p.status === "authorized");
      if (!document.hidden && (processing || waiting || (running && location.hash === billingHash))) {
        poll = setTimeout(refresh, processing ? 5000 : 15000);
      }
      return account;
    } catch (error) {
      if (version === pageRevision) {
        el("billing-status").textContent = "Не удалось обновить баланс. " + billingError(error);
        if (user && !document.hidden && (!error.status || error.status >= 500)) {
          poll = setTimeout(refresh, 15000);
        }
      }
    }
  }

  async function offer(data) {
    const owner = user;
    const active = step;
    const result = await refresh();
    if (user !== owner || active !== step) return;
    if (result) quote(data);
    else view("Запись загружена", node("p", "Не удалось проверить баланс. Обнови страницу тарифов и выбери запись."),
      button("Тариф и баланс", goToBilling, primary));
  }

  function session(value) {
    user = value;
    sessionReady = true;
    account = currentLecture = previewPlan = pendingId = null;
    pageRevision++;
    clearTimeout(poll);
    dialog.close();
    for (const id of ["billing-balance", "billing-history", "billing-pending", "billing-body", "billing-plans",
      "billing-shortcut", "billing-chat", "billing-lecture", "billing-notice", "billing-status"]) el(id).replaceChildren();
    el("billing-shortcut").hidden = el("billing-waiting").hidden = el("billing-resume").hidden = true;
    if (user && catalog && catalog.mode !== "off") el("submit-upload").textContent = "Рассчитать стоимость";
    if (user && catalog?.mode === "off" && !catalog.demo_url && location.hash === billingHash) history.replaceState(null, "", "#study/home");
    if (catalog) showCatalog();
    if (user) void refresh();
  }

  function afterLogin() {
    const id = selectedPlan;
    selectedPlan = null;
    if (["free", "single"].includes(id)) location.hash = "#study/upload";
    else {
      previewPlan = id;
      location.hash = billingHash;
    }
  }

  function lecture(data) {
    const previous = currentLecture;
    currentLecture = data;
    renderLecture();
    if (data && (previous?.id !== data.id || previous?.status !== data.status ||
        previous?.processing_step !== data.processing_step)) void refresh();
  }

  function routePreview() {
    const preview = el("purchase-preview");
    const id = previewProduct(location.hash);
    if (preview.open && preview.dataset.plan !== id) preview.close();
    if (sessionReady && !preview.open && id && catalog?.mode === "demo") {
      preview.dataset.plan = id;
      openPreview(catalog, id, request);
    }
  }

  function showCatalog() {
    const enabled = catalog.mode !== "off";
    const visible = enabled || !!catalog.demo_url;
    for (const id of ["pricing", "pricing-link", "footer-pricing", "billing-link", "billing-page"]) {
      el(id).hidden = !visible;
    }
    const billingTitle = enabled ? "Тариф и баланс" : "Тарифы";
    el("billing-link").querySelector("span").textContent = billingTitle;
    el("billing-shortcut").title = billingTitle;
    el("billing-plans-title").hidden = !enabled;
    if (user && el("workspace").dataset.page === "billing") {
      document.title = billingTitle + " — LectureAI";
      el("study-current").textContent = el("study-title").textContent = billingTitle;
    }
    el("pricing-faq").hidden = !visible;
    el("trial-pricing").hidden = !visible || !!user;
    el("demo-banner").hidden = catalog.mode !== "demo" || !catalog.main_url;
    el("demo-auth").hidden = !catalog.test_mail;
    if (catalog.main_url) el("demo-return").href = catalog.main_url + "/";
    el("billing-reload").hidden = el("history-title").hidden = el("billing-history").hidden = !enabled;
    el("referral-link").hidden = el("billing-invite").hidden = !catalog.referral_bonus_minutes;
    el("pricing-retry").hidden = true;
    if (!visible) {
      if (user && location.hash === billingHash) location.replace("#study/home");
      return;
    }
    if (catalog.referral_bonus_minutes) {
      el("billing-invite").textContent = "Пригласить одногруппника · +" +
        minutes(catalog.referral_bonus_minutes) + " каждому";
      const trial = catalog.referral_count_trial ? " Сохранённая проба тоже считается." : " Проба не учитывается.";
      el("invitation-hint").textContent = "По приглашению вы оба получите по " +
        minutes(catalog.referral_bonus_minutes) + " после подтверждения почты и первой успешно обработанной лекции." + trial;
    }
    const hint = catalog.demo_url
      ? "Это условия демо. На основном сайте оплата пока отключена. Попробуй покупку на отдельном стенде без карты и списаний."
      : catalog.mode === "demo" ? "Демонстрационная оплата. Настоящие деньги не списываются."
      : "Тестовый режим ЮKassa. Используй тестовые данные.";
    for (const note of document.querySelectorAll(".billing-hint")) note.textContent = hint;
    if (!el("pricing-list").childElementCount) plans("pricing-list", false);
    if (user && !enabled) {
      plans("billing-plans", true);
      el("billing-shortcut").textContent = "Сравнить тарифы";
      el("billing-shortcut").hidden = false;
    }
    if (user && enabled && !el("upload-language").hidden) el("submit-upload").textContent = "Рассчитать стоимость";
    document.dispatchEvent(new Event("landing-layout"));
    routePreview();
  }

  function load() {
    if (loadingPlans) return loadingPlans;
    el("pricing-retry").disabled = true;
    const pending = request("/billing/plans")
      .then(result => {
        catalog = result;
        el("billing-status").textContent = "";
        showCatalog();
        return refresh();
      })
      .catch(() => {
        const problem = "Не удалось загрузить тарифы. Проверь подключение и повтори запрос.";
        el("billing-status").textContent = el("pricing-message").textContent = problem;
        for (const id of ["pricing", "pricing-link", "billing-page", "billing-link", "pricing-retry", "billing-reload"]) {
          el(id).hidden = false;
        }
        el("history-title").hidden = true;
        document.dispatchEvent(new Event("landing-layout"));
      })
      .finally(() => {
        loadingPlans = null;
        el("pricing-retry").disabled = false;
      });
    loadingPlans = pending;
    return pending;
  }
  void load();
  el("pricing-retry").addEventListener("click", load);
  el("billing-reload").addEventListener("click", refresh);
  el("billing-close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => { step++; pendingId = null; });
  window.addEventListener("hashchange", () => {
    routePreview();
    if (location.hash !== billingHash) return;
    if (catalog?.mode === "off" && !catalog.demo_url) location.replace("#study/home");
    else void refresh();
  });
  window.addEventListener("online", () => catalog ? refresh() : load());
  document.addEventListener("visibilitychange", () => { if (!document.hidden) void refresh(); });
  return { session, offer, lecture, refresh, afterLogin, enabled: () => !!catalog && catalog.mode !== "off" };
}
