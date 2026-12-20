import { button, durationLabel, node } from "./study-tools.js";

export const planNames = { free: "Free", student: "Student", pro: "Pro", single: "Одна лекция" };
export const amount = (price) => price.toLocaleString("ru-RU") + " ₽";
const minutes = (value) => value.toLocaleString("ru-RU") + " мин";

// Each audio file is billed as a whole. Renewing the same plan early credits
// its minutes immediately. A different paid plan cannot be stacked with it.
export function estimateMonth(catalog, count, duration) {
  if (!Number.isSafeInteger(count) || count < 1 || count > 100 ||
      !Number.isSafeInteger(duration) || duration < 1 ||
      duration * 60 > (catalog.max_audio_seconds ?? 86400)) return null;
  let best = null;
  for (const plan of catalog.plans) {
    const paid = plan.id !== "free" && plan.minutes > 0;
    const limit = paid ? Math.ceil(count * duration / plan.minutes) : 1;
    for (let packs = 1; packs <= limit; packs++) {
      if (best && packs * plan.price > best.cost) break;
      const singles = Math.max(0, count - Math.floor(packs * plan.minutes / duration));
      if (singles && duration > catalog.single_max_minutes) continue;
      const cost = packs * plan.price + singles * catalog.single_price;
      if (!best || cost < best.cost || (cost === best.cost && singles < best.singles)) {
        best = { plan: plan.id, cost, singles, packs };
      }
    }
  }
  return best;
}

export function previewProduct(hash) {
  const match = /^#demo\/(student|pro|single)$/.exec(hash);
  return match?.[1] || null;
}

function plural(value, one, few, many) {
  const n = value % 100;
  const last = value % 10;
  if (n >= 11 && n <= 14) return many;
  if (last === 1) return one;
  return last >= 2 && last <= 4 ? few : many;
}

function planFeatures(plan, unlimited) {
  const features = [
    unlimited ? "Безлимитные аудиозаписи и вопросы" : durationLabel(plan.minutes * 60) + " аудио в месяц",
  ];
  if (!unlimited) {
    features.push(plan.questions + " " + plural(plan.questions, "вопрос", "вопроса", "вопросов") + " в день");
  }
  if (plan.documents_limit != null) {
    features.push(plan.documents_limit + " " + plural(plan.documents_limit, "документ", "документа", "документов") + " в месяц");
  } else {
    features.push("Документы без месячного лимита");
  }
  if (plan.photos) features.push("Фото доски и распознавание текста");
  if (plan.translate && plan.maps) features.push("Перевод и карты тем");
  if (plan.course_tutor) features.push("ИИ-тьютор по всему предмету");
  if (plan.oral_limit === null) features.push("Устные экзамены без лимита");
  else if (plan.oral_limit) {
    const n = plan.oral_limit;
    features.push(n + " " + plural(n, "устный экзамен", "устных экзамена", "устных экзаменов") +
      (plan.id === "free" ? " за всё время" : " в месяц"));
  }
  if (plan.exams) features.push("Подготовка по нескольким лекциям");
  if (plan.personal_plan) features.push("Персональный план занятий");
  if (plan.speech) features.push("Озвучивание конспектов");
  if (plan.priority) features.push("Приоритетная обработка");
  return features;
}

function selectField(text, choices, selected, suffix) {
  const label = node("label", text);
  const select = node("select");
  for (const value of choices) {
    select.add(new Option(value + suffix, String(value), false, selected === value));
  }
  label.append(select);
  return label;
}

function calculator(catalog, list) {
  const panel = node("div", undefined, "plan-estimate");
  const count = selectField("Лекций в месяц", Array.from({ length: 40 }, (_, i) => i + 1), 8, "");
  const max = Math.floor(catalog.max_audio_seconds / 60);
  const durations = [5, 10, 15, 20, 30, 45, 60, 75, 90, 120, 150, 180, 240].filter(n => n <= max);
  if (!durations.length && max > 0) durations.push(max);
  const length = selectField("Длительность", durations, Math.min(90, durations.at(-1)), " мин");
  const result = node("output");
  result.setAttribute("aria-live", "polite");
  panel.append(count, length, result);
  function update() {
    const n = Number(count.querySelector("select").value);
    const duration = Number(length.querySelector("select").value);
    const best = estimateMonth(catalog, n, duration);
    const name = best?.plan === "free" && best.singles ? "single" : best?.plan;
    for (const card of list.querySelectorAll("[data-product]")) {
      const fit = card.dataset.product === name;
      card.classList.toggle("fits-schedule", fit);
      const action = card.querySelector(".button");
      action?.classList.toggle("primary", fit);
      action?.classList.toggle("outline", !fit);
    }
    const total = durationLabel(n * duration * 60);
    if (!best) {
      result.textContent = "Для такой записи нет подходящего варианта.";
      return;
    }
    let choice = planNames[best.plan];
    const notes = [];
    if (best.packs > 1) {
      choice += " × " + best.packs;
      notes.push("При оплате " + best.packs + " мес. вперёд все минуты начислятся сразу.");
      const alternative = catalog.plans.filter(p => p.minutes >= n * duration)
        .sort((a, b) => a.price - b.price)[0];
      if (alternative) notes.push("Одним пакетом — " + planNames[alternative.id] + " за " + amount(alternative.price) + ".");
    }
    if (best.singles) {
      const single = best.singles === 1 ? "Разово" : "Разово × " + best.singles;
      if (best.plan === "free") {
        choice = single;
        if (best.singles < n) notes.push("Включено в Free — " + (n - best.singles) + " из " + n + " лекций.");
      } else {
        choice += " + " + single.toLowerCase();
      }
    }
    result.replaceChildren(node("span", total + " аудио в месяц"), node("strong", choice + " · " + amount(best.cost)));
    if (notes.length) result.append(node("small", notes.join(" ")));
  }
  panel.addEventListener("change", update);
  update();
  return panel;
}

export function renderPlans(root, catalog, action, { personal = false, unlimited = false } = {}) {
  const grid = node("div", undefined, "price-grid");
  const list = node("div", undefined, "price-choices");
  const intro = {
    free: "Попробовать на своих лекциях",
    student: "Для учёбы в течение семестра",
    pro: "Для подготовки к экзаменам",
  };
  for (const plan of catalog.plans) {
    const panel = node("article", undefined, "price-choice");
    panel.dataset.product = plan.id;
    const price = node("div", amount(plan.price), "price-total");
    price.append(node("span", " / месяц"));
    const features = node("ul");
    for (const text of planFeatures(plan, unlimited)) features.append(node("li", text));
    panel.append(node("h3", planNames[plan.id]), node("p", intro[plan.id]), price, action(plan), features);
    grid.append(panel);
  }
  list.append(grid);
  if (!unlimited) {
    const single = node("article", undefined, "price-single");
    single.dataset.product = "single";
    const copy = node("div");
    copy.append(node("h3", "Одна лекция за " + amount(catalog.single_price)),
      node("p", "До " + minutes(catalog.single_max_minutes) + " без подписки. Списание после готовности."));
    single.append(copy, action({ id: "single", price: catalog.single_price }));
    list.append(single);
  }
  const included = node("p", "На всех тарифах есть конспекты, карточки с повторением, тесты и экспорт в PDF, Word и Anki.", "price-included");
  root.replaceChildren(included, list);
  if (!personal && catalog.max_audio_seconds >= 60) {
    const title = node("h3", "Сколько будет стоить обработка аудио?");
    title.className = "estimate-title";
    root.insertBefore(title, list);
    root.insertBefore(calculator(catalog, list), list);
  }
}

export function demoLink(catalog, product) {
  const link = node("a", product.id === "single" ? "Попробовать разовую оплату" : "Попробовать " + planNames[product.id],
    "button small " + (product.id === "student" ? "primary" : "outline"));
  link.href = (catalog.demo_url ? catalog.demo_url + "/" : "") + "#demo/" + product.id;
  link.rel = "noreferrer";
  return link;
}

// This rehearsal only exists on the sandbox origin. It consumes no account
// balance and never calls the authenticated checkout or a payment provider.
export function openPreview(catalog, product, request) {
  if (catalog.mode !== "demo") return;
  const plan = product === "single" ? { id: product, price: catalog.single_price }
    : catalog.plans.find(item => item.id === product);
  if (!plan || !["student", "pro", "single"].includes(product)) return;
  const dialog = document.getElementById("purchase-preview");
  const body = document.getElementById("preview-body");
  const title = document.getElementById("purchase-title");
  const result = document.getElementById("preview-message");
  const close = document.getElementById("preview-close");
  const back = document.getElementById("preview-home");
  const label = planNames[product] + " · " + amount(plan.price);
  const control = new AbortController();
  back.hidden = !catalog.main_url;
  if (catalog.main_url) back.href = catalog.main_url + "/#pricing";

  function offer() {
    title.textContent = label;
    result.textContent = "";
    result.classList.remove("error");
    const description = product === "single"
      ? "Покажем оплату одной уже обработанной записи. Для своей лекции можно выбрать запись до " + minutes(catalog.single_max_minutes) + "."
      : "В месячный пакет входят " + minutes(plan.minutes) + " аудио. Вопросов в день — " + plan.questions + ". Автопродления нет.";
    body.replaceChildren(node("p", description),
      button("Подтвердить в демо", () => simulate("success"), "button primary"),
      button("Отменить покупку", () => simulate("cancel")),
      button("Проверить отказ оплаты", () => simulate("failure"), "text-link"));
    title.focus({ preventScroll: true });
  }
  async function simulate(outcome) {
    if (body.inert) return;
    body.inert = true;
    body.setAttribute("aria-busy", "true");
    result.classList.remove("error");
    result.textContent = "Проверяем результат…";
    try {
      const receipt = await request("/billing/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-EduFlow-Browser": "1" },
        body: JSON.stringify({ product, price: plan.price, outcome }),
        signal: control.signal,
      });
      if (control.signal.aborted) return;
      const success = receipt.status === "succeeded";
      const canceled = receipt.status === "canceled";
      title.textContent = success ? "Пробная покупка прошла" : canceled ? "Покупка отменена" : "Оплата отклонена";
      const detail = product === "single" ? "Так оплачивается одна готовая лекция. В библиотеке ничего не изменилось." :
        "В тариф входят " + minutes(receipt.minutes) + " аудио и до " + receipt.questions + " вопросов в день.";
      const tryUpload = success && catalog.main_url;
      const next = tryUpload ? node("a", "Попробовать свою запись", "button primary")
        : button(success ? "Сравнить тарифы" : "Попробовать снова", success ? () => dialog.close() : offer, "button primary");
      if (tryUpload) {
        next.href = catalog.main_url + "/#workspace";
        next.rel = "noreferrer";
      }
      body.replaceChildren(node("strong", label), node("p", success ? detail :
        "Деньги и минуты остались на месте. Можно повторить попытку."), next);
      if (tryUpload) body.append(button("Сравнить тарифы", () => dialog.close(), "text-link"));
      result.textContent = "";
      title.focus({ preventScroll: true });
    } catch (error) {
      if (control.signal.aborted) return;
      result.classList.add("error");
      result.textContent = error.status === 409 ? "Цена изменилась. Обнови страницу тарифов." : error.message;
    } finally {
      if (!control.signal.aborted) {
        body.inert = false;
        body.removeAttribute("aria-busy");
      }
    }
  }
  body.inert = false;
  body.removeAttribute("aria-busy");
  dialog.showModal();
  offer();
  close.onclick = () => dialog.close();
  dialog.addEventListener("close", () => {
    control.abort();
    if (previewProduct(location.hash) === product) {
      location.replace(document.body.classList.contains("signed-in") ? "#study/billing" : "#pricing");
    }
  }, { once: true });
}
