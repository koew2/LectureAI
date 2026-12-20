import { durationLabel, libraryQuery, node, pages, studyRoute } from "./study-tools.js";
import { drawProgress } from "./progress.js";
import { subjectManager } from "./subjects.js";
import { showExams } from "./exams.js";
import { showConnections } from "./connections.js";
import { showSmart, smartHash } from "./smart.js";

const el = (id) => document.getElementById(id);
const titles = {
  home: "Последние лекции", stats: "По лекциям", notes: "Выбери конспект",
  tests: "Тесты по лекциям", cards: "Наборы карточек", lectures: "Все лекции",
};
const materialTabs = { cards: "cards", tests: "quiz" };
const pageSize = 30;
const baseTitle = document.title;

export function createCabinet({ api, json, open, clear, lectureName, statusBadge, isTrial, renderMarkdown, refreshBalance, uploadPage }) {
  const subjects = subjectManager(api, json, refresh);
  const extra = el("study-extra");
  let stopExtra;
  const links = el("study-links");
  const toggle = el("study-toggle");
  const search = el("lecture-search");
  const filter = el("subject-filter");
  const list = el("lecture-list");
  const more = el("more-lectures");
  const empty = el("empty-action");
  const brand = document.querySelector(".site-header .brand");
  let user;
  let route = {};
  let rows = [];
  let progress;
  let revision = 0;
  let pollTimer;
  let searchTimer;
  let offset = 0;
  let back = "#study/lectures";
  let initialSubject = "";

  function cancel() {
    stopExtra?.();
    stopExtra = null;
    extra.hidden = true;
    extra.replaceChildren();
    revision++;
    clearTimeout(pollTimer);
    clearTimeout(searchTimer);
    more.disabled = false;
  }

  function closeMenu() {
    toggle.setAttribute("aria-expanded", "false");
  }

  toggle.addEventListener("click", () => {
    toggle.setAttribute("aria-expanded", String(toggle.getAttribute("aria-expanded") !== "true"));
  });
  document.addEventListener("click", (event) => {
    if (!toggle.contains(event.target)) closeMenu();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && toggle.getAttribute("aria-expanded") === "true") {
      closeMenu();
      toggle.focus();
    }
  });
  el("study-logout").addEventListener("click", () => el("account").click());
  el("study-admin").addEventListener("click", () => el("open-admin").click());

  function session(value, resumeTrial) {
    cancel();
    user = value;
    route = {};
    back = "#study/lectures";
    progress = null;
    rows = [];
    subjects.clear();
    closeMenu();
    document.body.classList.toggle("signed-in", !!user);
    brand.href = user ? "#study/home" : "#top";
    el("workspace").setAttribute("aria-labelledby", user ? "study-current" : "workspace-title");
    document.title = baseTitle;
    for (const id of ["study-stats", "subject-panel", "library-panel", "study-error", "study-menu", "study-heading", "upload-subject-field"]) {
      el(id).hidden = true;
    }
    for (const id of ["lecture-list", "study-title", "study-metrics", "progress-tracks", "library-notice"]) el(id).replaceChildren();
    search.value = "";
    el("upload-panel").hidden = false;
    uploadPage(user?.user_id, false);
    if (!user) {
      if (location.hash.startsWith("#study/")) history.replaceState(null, "", location.pathname + location.search);
      return;
    }
    el("study-menu").hidden = el("study-heading").hidden = el("upload-subject-field").hidden = false;
    if (!resumeTrial) navigate();
  }

  function display(next) {
    cancel();
    closeMenu();
    route = next;
    const { page } = next;
    const home = page === "home";
    const detail = page === "lecture";
    const showList = Object.hasOwn(titles, page);
    const pageName = page === "billing" ? el("billing-link").querySelector("span").textContent
      : pages[page] || "Лекция";
    document.title = pageName + " — LectureAI";
    el("study-title").textContent = home && user.username ? "Привет, " + user.username + "!" : pageName;
    el("back-library").hidden = !detail;
    el("study-title").hidden = detail;
    el("study-current").textContent = pageName;
    for (const link of links.querySelectorAll("a")) {
      const match = link.hash === "#study/" + (detail ? studyRoute(back).page : page);
      if (match) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    }
    el("workspace").dataset.page = page;
    el("study-stats").hidden = true;
    el("subject-panel").hidden = !home && page !== "subjects";
    el("library-panel").hidden = !showList;
    el("upload-panel").hidden = page !== "upload";
    uploadPage(user.user_id, page === "upload", next.source);
    el("library-title").textContent = titles[page] || "";
    el("library-filters").hidden = el("reload-list").hidden = home;
    el("all-lectures").hidden = !home;
    el("review-today").hidden = page !== "cards";
    search.value = next.q || "";
    el("study-error").hidden = empty.hidden = more.hidden = true;
    list.replaceChildren();
    rows = [];
    offset = 0;
    if (showList) setNotice("Загружаем лекции…");
    if (page === "upload") {
      const picker = el("upload-subject");
      initialSubject = next.subject && next.subject !== "none" ? next.subject : "";
      if (initialSubject) picker.value = initialSubject;
      else if (!el("audio-file").files.length) picker.value = "";
    }
    window.scrollTo({ top: 0, behavior: "instant" });
    if (!detail) el("study-title").focus({ preventScroll: true });
    if (["exams", "referrals", "telegram", "smart"].includes(page)) {
      extra.hidden = false;
      const mount = page === "smart" ? showSmart : page === "exams" ? showExams : showConnections;
      stopExtra = mount(extra, { api, json, route, lectureName, renderMarkdown, refreshBalance });
      return;
    }
    void refresh();
  }

  function navigate() {
    if (!user) return;
    const next = studyRoute(location.hash);
    if (next.page === "lecture") {
      open(next.id, null, false, next.tab, next.time);
      return;
    }
    clear();
    subjects.showLecture(null);
    display(next);
  }
  window.addEventListener("hashchange", navigate);

  function lecture(id, tab, time) {
    if (!user) return;
    const saved = history.state?.studyList;
    if (history.state?.owner === user.user_id && typeof saved === "string" &&
        saved.startsWith("#study/") && (Object.hasOwn(titles, studyRoute(saved).page) ||
        studyRoute(saved).page === "smart")) back = saved;
    else if (route.page === "smart") back = smartHash(route);
    else if (Object.hasOwn(titles, route.page)) back = filteredHash();
    else if (route.page === "upload") back = "#study/lectures";
    el("back-library").href = back;
    const from = studyRoute(back).page;
    el("back-library").querySelector("span").textContent = ({
      home: "На главную", notes: "К конспектам", tests: "К тестам", cards: "К карточкам", stats: "К статистике",
      smart: "К обучению",
    })[from] || "К лекциям";
    const target = studyRoute(location.hash);
    let hash = "#study/lecture/" + id + "/" + tab;
    if (time != null) hash += "?t=" + time;
    else if (target.id === id && target.tab === tab && target.offset != null) {
      hash += "?offset=" + target.offset + "&length=" + target.length;
    } else if (location.hash.startsWith(hash + "?find=")) hash = location.hash;
    const state = { studyList: back, owner: user.user_id };
    if (location.hash !== hash) history.pushState(state, "", hash);
    else history.replaceState(state, "", hash);
    subjects.showLecture(null);
    display({ page: "lecture", id, tab });
  }

  function tabChanged(name) {
    if (!user || route.page !== "lecture" || route.tab === name) return;
    route.tab = name;
    history.replaceState(history.state, "", "#study/lecture/" + route.id + "/" + name);
  }

  function showLecture(data) {
    subjects.showLecture(user && !isTrial(data.id) ? data : null);
  }

  function upload() {
    if (!user) return;
    if (location.hash !== "#study/upload") history.pushState(null, "", "#study/upload");
    // A selected trial file is collected by the caller before the result is cleared.
    navigate();
  }

  function setNotice(message = "", error = false) {
    const target = el("library-notice");
    target.hidden = !message;
    target.classList.toggle("error", error);
    target.textContent = message;
  }

  function filteredHash() {
    const params = new URLSearchParams();
    if (route.subject) params.set("subject", route.subject);
    if (route.q) params.set("q", route.q);
    return "#study/" + route.page + (params.size ? "?" + params : "");
  }

  function chooseFilter(delay) {
    cancel();
    route.subject = filter.value;
    route.q = search.value;
    history.replaceState(null, "", filteredHash());
    list.replaceChildren();
    rows = [];
    more.hidden = empty.hidden = true;
    offset = 0;
    setNotice("Ищем лекции…");
    searchTimer = setTimeout(refresh, delay);
  }
  search.addEventListener("input", () => chooseFilter(260));
  filter.addEventListener("change", () => chooseFilter(0));

  function renderRow(lecture, stats) {
    const row = node("li");
    const link = node("a", undefined, "lecture-row");
    const last = stats?.latest_score;
    const tab = route.page === "stats" ? "quiz" : materialTabs[route.page] || "summary";
    link.href = "#study/lecture/" + lecture.id + "/" + tab;
    const title = node("span");
    const date = new Date(lecture.created_at).toLocaleDateString("ru-RU", { day: "numeric", month: "short", year: "numeric" });
    const details = [subjects.name(lecture.subject_id), date];
    if (lecture.source_kind === "photo") details.push("Фото");
    if (lecture.source_kind === "document") details.push("Документ");
    if (lecture.original_duration > 300) details.push("Первые 5 мин");
    else if (lecture.duration) details.push(durationLabel(lecture.duration));
    title.append(node("strong", lectureName(lecture)), node("small", details.join(" · ")));
    link.append(title);
    if (stats && ["cards", "stats", "tests"].includes(route.page)) {
      const labels = [];
      if (route.page !== "tests") labels.push("Карточки " + stats.studied_cards + " из " + stats.total_cards);
      if (route.page !== "cards") labels.push(last == null ? "Пройти тест" : "Тест " + last + "%");
      link.append(node("span", labels.join(" · "), "row-progress"));
    } else link.append(statusBadge(lecture));
    row.append(link);
    if (["home", "lectures"].includes(route.page)) row.append(subjects.moveButton(lecture));
    if (route.q && (lecture.transcript_match || lecture.summary_match)) {
      row.classList.add("found-material");
      for (const [view, snippet] of [["summary", lecture.summary_match], ["transcript", lecture.transcript_match]]) {
        if (!snippet) continue;
        const hit = node("a", undefined, "material-match");
        const query = route.q.trim();
        hit.href = "#study/lecture/" + lecture.id + "/" + view + "?find=" + encodeURIComponent(query);
        const label = view === "summary" ? "Конспект" : lecture.source_kind === "audio" ? "Расшифровка" : "Источник";
        hit.append(node("strong", label));
        const start = snippet.toLowerCase().indexOf(query.toLowerCase());
        if (start < 0) hit.append(snippet);
        else hit.append(snippet.slice(0, start), node("mark", snippet.slice(start, start + query.length)), snippet.slice(start + query.length));
        row.append(hit);
      }
    }
    return row;
  }

  function renderList(append, hasMore) {
    const home = route.page === "home";
    const details = new Map(progress.lectures.map((entry) => [entry.lecture_id, entry]));
    if (!append) list.replaceChildren();
    for (const row of rows.slice(list.childElementCount)) list.append(renderRow(row, details.get(row.id)));
    more.hidden = home || !hasMore;
    const noMatches = route.q || route.subject;
    empty.hidden = !!rows.length || home || (route.page === "stats" && !progress.total_lectures);
    const returnToLectures = !noMatches && progress.total_lectures && route.page !== "lectures";
    empty.textContent = route.q ? "Сбросить поиск" : returnToLectures ? "Открыть лекции" : "Загрузить лекцию";
    empty.href = route.q ? "#study/" + route.page : returnToLectures ? "#study/lectures"
      : "#study/upload" + (route.subject ? "?subject=" + route.subject : "");
    const message = route.q ? "По этому запросу лекций нет."
      : route.subject && route.page === "lectures" ? "В этой папке пока нет лекций."
      : home || route.page === "lectures" ? "Здесь появятся загруженные лекции."
      : "Здесь появятся материалы обработанных лекций.";
    setNotice(rows.length ? "" : message);
  }

  async function refresh(append = false) {
    if (!user || stopExtra) return;
    clearTimeout(pollTimer);
    const version = ++revision;
    const { page } = route;
    const showList = Object.hasOwn(titles, page);
    const home = page === "home";
    const start = append ? offset : 0;
    const count = home ? 4 : append ? pageSize : Math.max(pageSize, offset);
    const loadRows = async () => {
      const items = [];
      // One lookahead item keeps the last page from offering an empty next page.
      const target = home ? count : count + 1;
      while (items.length < target) {
        const size = Math.min(100, target - items.length);
        const batch = await api(libraryQuery(route, start + items.length, size));
        if (version !== revision) return [];
        items.push(...batch);
        if (batch.length < size) break;
      }
      return items;
    };
    el("study-error").hidden = true;
    more.disabled = true;
    try {
      const [data, stats, items] = await Promise.all([
        api("/subjects"), showList || page === "subjects" ? api("/progress") : null,
        showList ? loadRows() : [],
      ]);
      if (version !== revision) return;
      progress = stats;
      subjects.draw(data, stats, route);
      if (page === "upload" && initialSubject) {
        el("upload-subject").value = initialSubject;
        initialSubject = "";
      }
      if (!showList) return;
      const batch = items.slice(0, count);
      const seen = new Set(rows.map(({ id }) => id));
      rows = append ? rows.concat(batch.filter((item) => !seen.has(item.id))) : batch;
      offset = start + batch.length;
      if (home || page === "stats") {
        drawProgress(stats, home);
        el("study-stats").hidden = false;
      }
      renderList(append, items.length > count);
    } catch (error) {
      if (version !== revision) return;
      el("study-error").hidden = false;
      el("study-error").querySelector("span").textContent = error.message;
      if (showList) setNotice();
    } finally {
      if (version === revision) {
        more.disabled = false;
        if (showList && (progress?.processing_lectures || rows.some((item) => ["processing", "pending"].includes(item.status)))) {
          pollTimer = setTimeout(refresh, 8000);
        }
      }
    }
  }
  el("reload-list").addEventListener("click", () => refresh());
  el("upload-subject").addEventListener("change", () => { initialSubject = ""; });
  el("study-reload").addEventListener("click", () => refresh());
  more.addEventListener("click", () => refresh(true));
  document.addEventListener("visibilitychange", () => {
    if (user && !document.hidden && route.page !== "lecture") void refresh();
  });
  function progressSaved() {
    if (user && Object.hasOwn(titles, route.page)) void refresh();
  }
  return { session, lecture, tabChanged, showLecture, upload, refresh, progressSaved };
}
