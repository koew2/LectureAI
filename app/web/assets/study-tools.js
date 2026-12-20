export const pages = {
  home: "Главная", subjects: "Мои предметы", lectures: "Лекции", notes: "Конспекты",
  cards: "Карточки", tests: "Тесты", stats: "Статистика", upload: "Новая лекция",
  billing: "Тариф и баланс", smart: "Умное обучение",
  exams: "Подготовиться к экзамену", referrals: "Пригласи одногруппника", telegram: "Telegram",
};
const uuid = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i;
const listPages = ["lectures", "notes", "cards", "tests", "stats"];

export function studyRoute(hash) {
  const [route, params] = hash.split("?");
  const [root, page, id, tab] = route.split("/");
  if (root !== "#study") return { page: "home" };
  if (page === "smart") {
    const section = ["oral", "plan", "tutor"].includes(id) ? id : "review";
    return section !== "review" && uuid.test(tab) ? { page, section, id: tab } : { page, section };
  }
  if (page === "lecture" && uuid.test(id)) {
    const valid = ["summary", "transcript", "cards", "quiz", "chat"];
    const query = new URLSearchParams(params);
    if (tab === "transcript") {
      const stamp = query.get("t");
      if (/^\d{1,8}(?:\.\d+)?$/.test(stamp)) {
        return { page, id, tab, time: Number(stamp) };
      }
      const offset = query.get("offset");
      const length = query.get("length");
      if (/^\d{1,9}$/.test(offset) && /^[1-9]\d{0,5}$/.test(length)) {
        return { page, id, tab, offset: Number(offset), length: Number(length) };
      }
    }
    return { page, id, tab: valid.includes(tab) ? tab : "summary" };
  }
  if (!Object.hasOwn(pages, page)) return { page: "home" };
  if (page === "exams" && uuid.test(id)) return { page, id };
  const filter = new URLSearchParams(params);
  const subject = filter.get("subject");
  if (listPages.includes(page) || page === "upload") {
    const result = {
      page, subject: subject === "none" || uuid.test(subject) ? subject : "",
      q: (filter.get("q") || "").slice(0, 255),
    };
    const source = filter.get("source");
    if (page === "upload" && ["recorder", "document", "photo"].includes(source)) result.source = source;
    return result;
  }
  return { page };
}

export function privateStudyLink(hash) {
  const path = hash.split("?")[0].split("/");
  return path[0] === "#study" && path[1] === studyRoute(hash).page;
}

export function libraryQuery({ page, subject, q }, offset = 0, limit = 30) {
  const query = new URLSearchParams({ offset, limit });
  if (subject) query.set("subject_id", subject);
  if (q?.trim()) query.set("q", q.trim());
  if (listPages.includes(page) && page !== "lectures") query.set("completed_only", "true");
  return "/lectures?" + query;
}

export function durationLabel(value) {
  const seconds = Math.round(value);
  return [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
    .map((v, i) => v ? v + [" ч", " мин", " с"][i] : "").filter(Boolean).join(" ") || "0 с";
}

export function lectureCount(count) {
  const form = ["лекция", "лекции", "лекций"];
  const end = count % 10;
  const many = (count % 100 >= 11 && count % 100 <= 14) || !end || end >= 5;
  return count + " " + form[many ? 2 : end === 1 ? 0 : 1];
}

export function attemptId(random = crypto) {
  if (random.randomUUID) return random.randomUUID();
  const bytes = random.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join("-");
}

export function node(tag, value, className) {
  const el = document.createElement(tag);
  if (value !== undefined) el.textContent = value;
  if (className) el.className = className;
  return el;
}

export function button(label, action, className = "button outline small") {
  const el = node("button", label, className);
  el.type = "button";
  el.addEventListener("click", action);
  return el;
}

export function icon(name) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  const use = document.createElementNS(ns, "use");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  use.setAttribute("href", "/assets/study-icons.svg#" + name);
  svg.append(use);
  return svg;
}
