import { canExportVtt, clock, exportText, fillLanguages, languageName, limitText } from "./lecture-tools.js";
import { clearPlayer, mountPlayer } from "./player.js?v=1";
import { createCabinet } from "./cabinet.js?v=8";
import { createMaterialUpload } from "./material-upload.js?v=3";
import { mountMoments, mountPhotoSource } from "./material-moments.js";
import { mountNotes, clearNotesDrafts } from "./material-notes.js";
import { focusRow, noteBlocks, noteSections, renderNotes } from "./material-notes-format.js";
import { createQuiz } from "./quiz.js";
import { billingError, createBilling } from "./billing.js?v=8";
import { referralCode } from "./connections.js";
import { privateStudyLink, studyRoute } from "./study-tools.js";
import { readTrials, storeTrials, showOtherTrials, setUploadMode, showFileDuration, showTrialActions } from "./trial-ui.js?v=1";

const byId = (id) => document.getElementById(id);
const apiRoot = "/api/v1";
const states = {
  pending: "В очереди", processing: "Обрабатывается", needs_review: "Проверь язык",
  completed: "Готово", failed: "Ошибка",
};
const errors = {
  400: "Проверь введённые данные или выбранный файл.", 401: "Войди в аккаунт ещё раз.",
  404: "Лекция не найдена.", 409: "Запрос сейчас недоступен.",
  413: "Файл слишком большой.", 415: "Выбери файл MP3, WAV, M4A или OGG.",
  422: "Проверь данные в форме.", 429: "Слишком много запросов. Попробуй чуть позже.",
  503: "Сервис временно недоступен. Попробуй ещё раз.",
};
const tabs = [...document.querySelectorAll("[data-tab]")];
const authDialog = byId("auth-dialog");
const adminDialog = byId("admin-dialog");
const authForm = byId("auth-form");
const verifyForm = byId("verify-form");
const username = byId("username");
const password = byId("password");
const confirmation = byId("password-confirmation");
const emailCode = byId("email-code");
const fileInput = byId("audio-file");
const chatByLecture = new Map();
const motionPreference = matchMedia("(prefers-reduced-motion: no-preference)");
const menuButton = byId("menu-button");
const navigation = byId("navigation");

// The catalogue, examples and fonts can move the native hash target by several
// screens. Keep the requested section in view on arrival, until the visitor acts.
const initialSection = ["#pricing", "#workspace", "#faq"].includes(location.hash)
  ? byId(location.hash.slice(1)) : null;
if (initialSection) {
  const arrivals = new AbortController();
  const { signal } = arrivals;
  const release = () => arrivals.abort();
  const align = () => {
    if (signal.aborted || initialSection.hidden || document.body.classList.contains("signed-in") ||
        location.hash !== "#" + initialSection.id || document.querySelector("dialog[open]")) return;
    initialSection.scrollIntoView({ behavior: "instant" });
  };
  for (const event of ["pointerdown", "wheel", "keydown", "touchstart", "hashchange", "pagehide"]) {
    window.addEventListener(event, release, { passive: true, signal });
  }
  document.addEventListener("landing-layout", align, { signal });
  window.addEventListener("load", align, { once: true, signal });
  document.fonts.ready.then(align);
}

function setMenu(open) {
  if (navigation.classList.contains("is-open") === open) return;
  menuButton.setAttribute("aria-expanded", String(open));
  navigation.classList.toggle("is-open", open);
}

menuButton.addEventListener("click", () => {
  const open = !navigation.classList.contains("is-open");
  setMenu(open);
  if (open) navigation.querySelector("a").focus();
});
document.addEventListener("click", (event) => {
  if (!menuButton.contains(event.target)) setMenu(false);
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && navigation.classList.contains("is-open")) {
    setMenu(false);
    menuButton.focus();
  }
});
document.addEventListener("focusin", (event) => {
  if (!navigation.contains(event.target) && event.target !== menuButton) setMenu(false);
});

if ("IntersectionObserver" in window && motionPreference.matches) {
  const sections = new IntersectionObserver((entries, observer) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      entry.target.classList.add("is-entering");
      observer.unobserve(entry.target);
    }
  });
  for (const section of document.querySelectorAll("main > .section, .site-footer")) {
    sections.observe(section);
  }
}

let registration = false;
let invitation = referralCode(location.search);
byId("invitation-hint").textContent = "Ты регистрируешься по приглашению одногруппника.";
function clearInvitation() {
  invitation = null;
  byId("invitation").hidden = true;
  const url = new URL(location.href);
  if (url.searchParams.has("ref")) {
    url.searchParams.delete("ref");
    history.replaceState(history.state, "", url);
  }
}
byId("ignore-invitation").addEventListener("click", () => {
  clearInvitation();
  notice("auth-notice");
});
let pendingRegistration = null;
let authBusy = false;
let session = null;
let adminWindow = null;
let adminRequestId = null;
let refreshInFlight = null;
let loggingOut = false;
let activeId = null;
let activeLecture = null;
const trials = readTrials();
let guestRevision = 0;
let originalFile = null;
let authIntent = null;
let trialExpiryTimer;
let detailRequest = 0;
let pollTimer;
let preferredTab = "summary";
let cardIndex = 0;
let reader;
let releaseMoments;
function clearMaterials() {
  reader?.destroy();
  reader = null;
  releaseMoments?.();
  releaseMoments = null;
}
const upload = createMaterialUpload({
  api: authorized, options: () => uploadOptions, metered: () => billing.enabled(),
  feedback: (message, failed) => notice("upload-notice", message, failed),
});
const cabinet = createCabinet({
  uploadPage: upload.page,
  api: authorized, json, open: openLecture, lectureName, statusBadge, isTrial, renderMarkdown,
  refreshBalance: () => billing.refresh(),
  clear: () => {
    clearResult();
    showOtherTrials(trials, null, openLecture);
  },
});
const billing = createBilling({ request, api: authorized, json, showAuth, openLecture });
const quiz = createQuiz(authorized, json, (tab) => {
  selectTab(tab);
  byId("tab-" + tab).focus();
}, () => { activeLecture = null; void loadLecture(); }, cabinet.progressSaved);

function notice(id, message = "", isError = false) {
  const el = byId(id);
  el.textContent = message;
  el.hidden = !message;
  el.classList.toggle("error", isError);
}

function goToSection(id) {
  if (location.hash === "#" + id) byId(id).scrollIntoView();
  else location.hash = id;
}

function element(tag, value, className) {
  const node = document.createElement(tag);
  if (value !== undefined) node.textContent = value;
  if (className) node.className = className;
  return node;
}

function json(body) {
  return { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
}

async function request(path, options = {}, token) {
  const headers = new Headers(options.headers);
  if (token) headers.set("Authorization", `Bearer ${token}`);
  let response;
  try {
    response = await fetch(`${apiRoot}${path}`, { ...options, headers, redirect: "error" });
  } catch {
    throw new Error("Не удалось связаться с LectureAI. Проверь подключение.");
  }
  if (!response.ok) {
    const error = new Error(errors[response.status] || "Не удалось выполнить запрос. Попробуй ещё раз.");
    error.status = response.status;
    error.retryAfter = Number(response.headers.get("Retry-After")) || 0;
    if (response.status === 429 && Number.isFinite(error.retryAfter) && error.retryAfter > 0) {
      const delay = error.retryAfter < 60 ? Math.ceil(error.retryAfter) + " с"
        : Math.ceil(error.retryAfter / 60) + " мин";
      error.message = "Слишком много запросов. Повтори через " + delay + ".";
    }
    if (response.headers.get("content-type")?.includes("application/json")) {
      error.detail = (await response.json().catch(() => null))?.detail;
    }
    throw error;
  }
  if (response.status === 204) return null;
  return options.download ? response.blob() : response.json();
}

const browserHeaders = { "X-EduFlow-Browser": "1" };
const browserPost = { method: "POST", headers: browserHeaders };
const sessionEventKey = "lectureai-session-event";
const sessionChannel = typeof BroadcastChannel === "function" ? new BroadcastChannel(sessionEventKey) : null;
let sessionRevision = 0;
let suspendedSession = null;
let logoutPending = false;
let resendAt = 0;
let resendEmail = "";
let resendTimer;

function timedAccess(pair) {
  return { ...pair, expiresAt: Date.now() + pair.expires_in * 1000 };
}

async function renew(current, access) {
  if (session !== current || loggingOut) throw new Error(errors[401]);
  if (current.access_token !== access) return;
  if (!refreshInFlight) {
    const operation = request("/auth/session", browserPost)
      .then((pair) => {
        if (session !== current) return;
        if (!pair || pair.user_id !== current.user_id) {
          setSession(pair ? timedAccess(pair) : null);
          notice("session-notice", pair ? "В другой вкладке сменился аккаунт." : errors[401], true);
          return;
        }
        Object.assign(current, timedAccess(pair));
        updateAdminControls(pair.is_admin);
      })
      .finally(() => { if (refreshInFlight === operation) refreshInFlight = null; });
    refreshInFlight = operation;
  }
  await refreshInFlight;
  if (session !== current || loggingOut) throw new Error(errors[401]);
}

async function authorized(path, options) {
  const current = session;
  if (!current || loggingOut) throw new Error(errors[401]);
  // FastAPI can consume the whole multipart body before it evaluates credentials.
  const upload = options?.body instanceof FormData;
  if (current.expiresAt <= Date.now() + (upload ? 30000 : 5000)) {
    await renew(current, current.access_token);
  }
  const access = current.access_token;
  try {
    return await request(path, options, access);
  } catch (error) {
    if (error.status !== 401) throw error;
    await renew(current, access);
    if (upload) throw new Error("Сеанс обновлён. Подтверди отправку записи ещё раз.");
    return request(path, options, current.access_token);
  }
}

function updateAdminControls(isAdmin) {
  byId("study-admin").hidden = byId("study-docs").hidden = !isAdmin;
  byId("open-admin").hidden = byId("api-docs-footer").hidden = !isAdmin;
  if (!isAdmin) closeAdminWindow();
}

function setSession(value, restoreTrial = true, suspend = false) {
  const resume = isTrial() ? activeId : [...trials.keys()].at(-1);
  sessionRevision++;
  refreshInFlight = null;
  const owner = session?.user_id || suspendedSession?.owner;
  if (suspend && owner) {
    suspendedSession = { owner, hash: location.hash };
  } else {
    if (owner && owner !== value?.user_id) {
      forgetAllTrials();
      clearNotesDrafts(owner);
    }
    if (value && suspendedSession?.owner === value.user_id && !location.hash &&
        suspendedSession.hash.startsWith("#study/")) {
      history.replaceState(null, "", suspendedSession.hash);
    }
    suspendedSession = null;
  }
  session = value;
  if (value) {
    if (location.hash === "#pricing") history.replaceState(null, "", "#study/billing");
    if (location.hash === "#workspace" && !resume) history.replaceState(null, "", "#study/upload");
    clearInvitation();
    document.dispatchEvent(new Event("session-started"));
  }
  updateAdminControls(value?.is_admin);
  setUploadMode(!!value);
  billing.session(value);
  byId("account").textContent = value ? "Выйти" : "Войти";
  byId("header-register").hidden = !!value;
  byId("header-library").hidden = !value;
  byId("menu-account").textContent = value ? "Выйти" : "Создать аккаунт";
  byId("menu-account").hidden = logoutPending;
  clearResult();
  chatByLecture.clear();
  notice("library-notice");
  showFileDuration(null);
  byId("upload-form").reset();
  byId("chat-form").reset();
  updateChatControls();
  notice("upload-notice");
  const resumeTrial = restoreTrial && isTrial(resume) && !logoutPending && location.hash !== "#pricing" &&
    (!value || !location.hash.startsWith("#study/") || location.hash.includes(resume));
  cabinet.session(value, resumeTrial);
  if (resumeTrial) openLecture(resume, null, false);
  else showOtherTrials(trials, activeId, openLecture);
}

function clearResult() {
  clearMaterials();
  billing.lecture(null);
  quiz.clear();
  detailRequest++;
  byId("refresh-lecture").disabled = false;
  notice("card-notice");
  byId("study-card").hidden = true;
  activeId = null;
  activeLecture = null;
  clearPlayer();
  clearTimeout(trialExpiryTimer);
  clearTimeout(pollTimer);
  resetLectureExtras();
  byId("lecture-result").hidden = true;
  byId("lecture-content").hidden = true;
  byId("trial-actions").hidden = true;
  for (const id of ["trial-info", "lecture-title", "summary-content", "key-points", "transcript-content", "card-question", "card-answer", "chat-log"]) {
    byId(id).replaceChildren();
  }
  notice("lecture-notice");
  notice("chat-notice");
  notice("trial-notice");
  notice("export-notice");
}

function authMode(create) {
  registration = create;
  byId("invitation").hidden = !create || !invitation;
  pendingRegistration = null;
  authForm.hidden = false;
  verifyForm.hidden = true;
  verifyForm.reset();
  byId("auth-title").textContent = create ? "Создать аккаунт" : "Войти";
  const destination = studyRoute(location.hash);
  const source = destination.source;
  byId("auth-hint").hidden = create && !authIntent && !source;
  byId("auth-hint").textContent = authIntent === "save"
    ? "После входа проба сохранится в твоей библиотеке."
    : authIntent === "full"
      ? "После входа выбери исходную запись и подтверди полную обработку."
      : "Войди, чтобы сохранить материалы в библиотеке и обрабатывать записи целиком.";
  if (source && !authIntent) {
    byId("auth-hint").textContent = source === "recorder"
      ? "После входа откроется диктофон. Запись начнётся только по нажатию кнопки."
      : "После входа можно будет выбрать файл и сохранить материалы в библиотеке.";
  }
  byId("auth-submit").textContent = create ? "Получить код" : "Войти";
  byId("resume-code").hidden = !create;
  clearTimeout(resendTimer);
  byId("switch-auth").textContent = create ? "Уже есть аккаунт? Войти" : "Создать аккаунт";
  password.autocomplete = create ? "new-password" : "current-password";
  password.minLength = create ? 10 : 1;
  byId("password-hint").hidden = !create;
  byId("confirmation-field").hidden = confirmation.disabled = !create;
  byId("username-field").hidden = username.disabled = !create;
  confirmation.value = "";
  resetPasswordVisibility();
  notice("auth-notice");
  notice("verify-notice");
}

function setPasswordVisibility(input, visible) {
  input.type = visible ? "text" : "password";
  const button = document.querySelector(`[data-password="${input.id}"]`);
  const name = input === password ? "пароль" : "подтверждение пароля";
  button.textContent = visible ? "Скрыть" : "Показать";
  button.setAttribute("aria-label", `${button.textContent} ${name}`);
}

function resetPasswordVisibility() {
  setPasswordVisibility(password, false);
  setPasswordVisibility(confirmation, false);
}

for (const input of [password, confirmation]) {
  document.querySelector(`[data-password="${input.id}"]`).addEventListener("click", () => {
    setPasswordVisibility(input, input.type === "password");
  });
}

function setAuthBusy(busy) {
  authBusy = busy;
  for (const control of authDialog.querySelectorAll("button, input")) {
    control.disabled = busy || (!registration && (control === confirmation || control === username));
  }
  if (pendingRegistration) updateResendTime();
}

function updateResendTime() {
  clearTimeout(resendTimer);
  if (!pendingRegistration) return;
  const button = byId("resend-code");
  const seconds = resendEmail === pendingRegistration.email ? Math.ceil((resendAt - Date.now()) / 1000) : 0;
  button.disabled = authBusy || seconds > 0;
  button.textContent = seconds > 0 ? `Повторная отправка через ${seconds} с` : "Отправить код ещё раз";
  if (seconds > 0) resendTimer = setTimeout(updateResendTime, 1000);
}

function postponeResend(email, seconds = 60) {
  resendEmail = email;
  resendAt = Date.now() + seconds * 1000;
}

function showVerification(email) {
  authForm.hidden = true;
  verifyForm.hidden = false;
  byId("auth-title").textContent = "Подтвердить почту";
  byId("switch-auth").textContent = "Изменить данные регистрации";
  byId("code-destination").textContent = `Введи код из письма для ${email}. Он действует 10 минут с момента отправки.`;
  verifyForm.reset();
  notice("verify-notice");
}

async function login(email, secret) {
  const pair = await request("/auth/login", {
    ...browserPost, body: new URLSearchParams({ username: email, password: secret }),
  });
  const intent = authIntent;
  const saveId = intent === "save" && isTrial() ? activeId : null;
  const selection = intent === "upload" && fileInput.files.length
    ? { file: fileInput.files[0], language: byId("upload-language").value } : null;
  setSession(timedAccess(pair), !saveId && intent !== "billing");
  announceSession("login");
  notice("session-notice");
  authDialog.close();
  if (intent === "billing") return billing.afterLogin();
  if (saveId) {
    await claimTrial(saveId);
    return;
  }
  if (intent === "full" || selection) {
    prepareFullUpload(selection);
    return;
  }
  if (!isTrial()) byId("study-title").focus({ preventScroll: true });
}

function showAuth(create = false, intent = null) {
  if (loggingOut || logoutPending) {
    void finishLogout();
    return;
  }
  authIntent = intent;
  authMode(create);
  authDialog.showModal();
}

// Only state changes are shared. Access tokens stay in memory and the session cookie
// is HttpOnly. A pending sign-out must survive reloading while connectivity is lost.
function announceSession(action) {
  try {
    localStorage.setItem(sessionEventKey, action + ":" + Date.now());
  } catch {
    // BroadcastChannel still synchronizes open tabs when storage is disabled.
  }
  sessionChannel?.postMessage(action);
}

function readPendingLogout() {
  try { return localStorage.getItem(sessionEventKey)?.startsWith("pending:") === true; }
  catch { return logoutPending; }
}

function hideSession(pending) {
  logoutPending = pending;
  forgetAllTrials();
  if (authDialog.open) authDialog.close();
  setSession(null);
  username.value = byId("email").value = "";
  byId("header-register").hidden = pending;
  byId("account").textContent = pending ? "Повторить выход" : "Войти";
  notice("session-notice", pending ? "Личные данные скрыты. Сервер ещё не подтвердил выход." : "", pending);
}

async function finishLogout() {
  if (loggingOut) return;
  loggingOut = true;
  hideSession(true);
  announceSession("pending");
  byId("account").disabled = true;
  const revision = sessionRevision;
  try {
    await request("/auth/logout", browserPost);
    if (revision !== sessionRevision) return;
    hideSession(false);
    announceSession("logout");
  } catch {
    if (revision === sessionRevision) {
      notice("session-notice", "Личные данные скрыты. Сервер не подтвердил выход. Проверь связь и повтори выход.", true);
    }
  } finally {
    loggingOut = false;
    byId("account").disabled = false;
  }
}

function retryLogout() {
  // Every tab receives "online". Let one finish first, then recheck the marker.
  const retry = () => {
    if (readPendingLogout()) return finishLogout();
    if (logoutPending) hideSession(false);
  };
  return navigator.locks ? navigator.locks.request(sessionEventKey, retry) : retry();
}

async function restoreSession() {
  if (readPendingLogout()) return retryLogout();
  const revision = ++sessionRevision;
  try {
    const pair = await request("/auth/session", browserPost);
    if (revision !== sessionRevision || loggingOut) return;
    logoutPending = false;
    if (pair && authDialog.open) authDialog.close();
    const destination = location.hash;
    const privateLink = privateStudyLink(destination);
    setSession(pair ? timedAccess(pair) : null, !privateLink);
    if (!pair && !authDialog.open) {
      if (privateLink) {
        history.replaceState(null, "", location.pathname + location.search + destination);
        showAuth();
      } else if (invitation && !isTrial()) showAuth(true);
    }
    notice("session-notice");
  } catch {
    if (revision === sessionRevision) {
      notice("session-notice", "Не удалось проверить сеанс. Проверь подключение и обнови страницу.", true);
    }
  }
}

function syncSession(action) {
  if (action === "login") {
    // Hide private content immediately. Only a confirmed account change or
    // sign-out may discard unsent notes from the current tab.
    if (session) setSession(null, false, true);
    void restoreSession();
  } else if (action === "pending" && logoutPending) {
    return;
  } else if (action === "pending" || action === "logout") {
    hideSession(action === "pending");
  }
}

if (sessionChannel) {
  sessionChannel.addEventListener("message", (event) => syncSession(event.data));
} else {
  window.addEventListener("storage", (event) => {
    if (event.key === sessionEventKey) syncSession(event.newValue?.split(":")[0]);
  });
}
window.addEventListener("online", () => {
  if (logoutPending) void retryLogout();
  else if (suspendedSession) void restoreSession();
});
window.addEventListener("pageshow", (event) => { if (event.persisted) void restoreSession(); });
queueMicrotask(restoreSession);
window.addEventListener("hashchange", () => {
  if (!session && !authDialog.open && !loggingOut && privateStudyLink(location.hash)) showAuth();
});
byId("account").addEventListener("click", () => {
  if (session || logoutPending) void finishLogout();
  else showAuth();
});
byId("header-register").addEventListener("click", () => showAuth(true));
byId("menu-account").addEventListener("click", () => {
  if (session) void finishLogout();
  else showAuth(true);
});

function closeAdminWindow() {
  adminDialog.close();
  adminDialog.querySelector("iframe")?.remove();
  adminWindow = null;
  adminRequestId = null;
}

window.addEventListener("pagehide", closeAdminWindow);
adminDialog.addEventListener("cancel", closeAdminWindow);
byId("close-admin").addEventListener("click", closeAdminWindow);
byId("open-admin").addEventListener("click", () => {
  if (!session?.is_admin || adminDialog.open) return;
  const frame = element("iframe");
  frame.title = "Журналы LectureAI";
  frame.src = "/admin";
  adminDialog.append(frame);
  adminWindow = frame.contentWindow;
  adminDialog.showModal();
});

window.addEventListener("message", async (event) => {
  if (event.origin !== location.origin || !adminWindow || event.source !== adminWindow) return;
  const { type, requestId, result, level, before, view = "processing" } = event.data || {};
  if (type === "eduflow-admin-close") return closeAdminWindow();
  if (type !== "eduflow-admin-history" || !Number.isSafeInteger(requestId) || requestId < 1) return;
  if (!["processing", "events"].includes(view)) return;
  if (view === "processing" && !["all", "completed", "failed"].includes(result)) return;
  if (view === "events" && !["all", "info", "error"].includes(level)) return;
  if (before != null && (!Number.isSafeInteger(before) || before < 1)) return;
  adminRequestId = requestId;
  const target = adminWindow;
  const current = session;
  try {
    if (!current?.is_admin) throw new Error(errors[401]);
    const query = new URLSearchParams(view === "events" ? { level } : { result });
    if (before != null) query.set("before", before);
    const page = await authorized(`/admin/${view}?${query}`);
    if (session !== current || adminWindow !== target || target.closed || adminRequestId !== requestId) return;
    target.postMessage({ type: "eduflow-admin-page", requestId, view, page }, location.origin);
  } catch (error) {
    if (session !== current || adminWindow !== target || target.closed || adminRequestId !== requestId) return;
    target.postMessage({ type: "eduflow-admin-page", requestId, view, error: error.status || 0 }, location.origin);
  }
});

byId("workspace-login").addEventListener("click", () => showAuth(false, "upload"));
document.addEventListener("start-trial", () => {
  if (session) cabinet.upload();
  else goToSection("workspace");
  fileInput.focus({ preventScroll: true });
});
byId("switch-auth").addEventListener("click", () => {
  authMode(!!pendingRegistration || !registration);
  authDialog.scrollTop = 0;
  (registration ? username : byId("email")).focus();
});
byId("close-auth").addEventListener("click", () => authDialog.close());
authDialog.addEventListener("cancel", (event) => {
  if (authBusy) event.preventDefault();
});
authDialog.addEventListener("close", () => {
  if (!session && privateStudyLink(location.hash)) {
    history.replaceState(null, "", location.pathname + location.search);
  }
  authIntent = null;
  clearTimeout(resendTimer);
  if (!pendingRegistration || session) username.value = "";
  pendingRegistration = null;
  password.value = confirmation.value = emailCode.value = "";
  resetPasswordVisibility();
});
authForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  await submitAuth(false);
});
byId("resume-code").addEventListener("click", () => {
  if (registration && authForm.reportValidity()) void submitAuth(true);
});

async function submitAuth(resume) {
  if (authBusy) return;
  const email = byId("email").value.trim();
  const secret = password.value;
  const creating = registration;
  const displayName = username.value.trim();
  if (creating && !displayName) {
    notice("auth-notice", "Укажи имя пользователя.", true);
    username.focus();
    return;
  }
  if (creating && secret !== confirmation.value) {
    notice("auth-notice", "Пароли не совпадают.", true);
    confirmation.focus();
    return;
  }
  setAuthBusy(true);
  notice("auth-notice", creating ? "Отправляем код…" : "Входим…");
  try {
    if (creating) {
      const details = { email, username: displayName, password: secret, password_confirmation: confirmation.value };
      if (invitation) details.referral_code = invitation;
      if (!resume) {
        await request("/auth/register", json(details));
        postponeResend(email);
      }
      pendingRegistration = details;
      password.value = confirmation.value = "";
      resetPasswordVisibility();
      showVerification(email);
    } else {
      await login(email, secret);
    }
  } catch (error) {
    let message = error.message;
    if (error.status === 401) message = "Проверь почту и пароль.";
    if (error.detail === "Invalid referral code") message = "Приглашение недействительно. Проверь ссылку или выбери «Без приглашения».";
    if (creating && error.status === 409) message = "Аккаунт с этой почтой уже существует. Войди в него.";
    if (creating && error.status === 503) message = "Не удалось отправить письмо. Попробуй ещё раз позже.";
    if (creating && error.status === 429) {
      const seconds = error.retryAfter || 60;
      postponeResend(email, seconds);
      message = `Повтори запрос через ${seconds} с. Если письмо пришло, выбери «У меня уже есть код».`;
    }
    notice("auth-notice", message, true);
  } finally {
    setAuthBusy(false);
    if (pendingRegistration) emailCode.focus();
  }
}

verifyForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (authBusy || !pendingRegistration) return;
  const details = pendingRegistration;
  const code = emailCode.value.trim();
  setAuthBusy(true);
  notice("verify-notice", "Проверяем код…");
  try {
    await request("/auth/register/confirm", json({ ...details, code }));
    authMode(false);
    try {
      await login(details.email, details.password);
    } catch {
      notice("auth-notice", "Почта подтверждена. Теперь можно войти.");
    }
  } catch (error) {
    const message = error.detail === "Invalid referral code" ? "Ссылка не совпадает с приглашением. Вернись к регистрации и запроси новый код."
      : error.status === 400 ? "Код неверный, истёк или исчерпаны попытки. Проверь письмо или запроси новый код." : error.message;
    notice("verify-notice", message, true);
  } finally {
    setAuthBusy(false);
  }
});

byId("resend-code").addEventListener("click", async () => {
  if (authBusy || !pendingRegistration) return;
  setAuthBusy(true);
  notice("verify-notice", "Отправляем код…");
  try {
    await request("/auth/register", json(pendingRegistration));
    postponeResend(pendingRegistration.email);
    emailCode.value = "";
    notice("verify-notice", "Отправили новый код. Используй последнее письмо.");
  } catch (error) {
    if (error.status === 429) postponeResend(pendingRegistration.email, error.retryAfter || 60);
    const message = error.status === 503
      ? "Не удалось отправить новое письмо. Если прежний код ещё действует, введи его."
      : error.message;
    notice("verify-notice", message, true);
  } finally {
    setAuthBusy(false);
    emailCode.focus();
  }
});

let uploadOptions = null;
let retryingId = null;

async function loadOptions() {
  try {
    const options = await request("/lecture-options");
    const select = byId("upload-language");
    const value = select.value === "auto" ? options.default_language : select.value;
    fillLanguages(select, options.languages, value, options.default_language);
    uploadOptions = options;
    byId("upload-limits").textContent = limitText(options);
    byId("format-limits").textContent = limitText(options) + " ";
    byId("ai-disclosure").textContent = options.simulated_ai
      ? "На демо-стенде текст распознаётся локально. Конспект, перевод и ответы показывают работу интерфейса на примерах."
      : options.local_ai
      ? "Конспект, карточки, перевод и ответы создаёт локальный сервис."
      : "Для конспекта, карточек, перевода и ответов фрагменты текста передаются внешнему ИИ.";
    byId("privacy-ai").textContent = options.simulated_ai
      ? "Здесь работает локальный имитатор ИИ. Используй учебные примеры без личных данных."
      : options.local_ai
      ? "Текст обрабатывается локально."
      : "Для конспекта и учебных заданий фрагменты текста передаются внешнему ИИ.";
    if (options.simulated_ai) byId("demo-mode-label").textContent = "Демо-режим. Ответы ИИ и платежи имитируются.";
    if (activeLecture) {
      const picker = byId("retry-language");
      if (picker.options.length) {
        fillLanguages(picker, options.languages, picker.value);
      }
      renderLectureActions(activeLecture);
    }
  } catch {
    byId("upload-limits").textContent = "Не удалось получить ограничения. Проверь подключение.";
  }
}
void loadOptions();
window.addEventListener("online", () => { if (!uploadOptions) void loadOptions(); });

function resetLectureExtras() {
  // Clear everything tied to the previous account, including hidden previews.
  retryingId = null;
  byId("lecture-actions").hidden = true;
  byId("language-picker").open = false;
  byId("retry-language").replaceChildren();
  byId("language-info").textContent = byId("review-sample").textContent = "";
  byId("card-count").textContent = "";
  preferredTab = "summary";
  notice("retry-notice");
}

function isTrial(id = activeId) {
  return trials.has(id);
}

function resultPath(id = activeId) {
  return (isTrial(id) ? "/trials/" : "/lectures/") + id;
}

function requestResult(id, suffix = "", options = {}) {
  const path = resultPath(id) + suffix;
  return isTrial(id)
    ? request(path, { ...options, headers: { ...options.headers, ...browserHeaders } })
    : authorized(path, options);
}

function forgetAllTrials() {
  guestRevision++;
  trials.clear();
  originalFile = null;
  storeTrials(trials);
  showOtherTrials(trials, null, openLecture);
  clearTimeout(trialExpiryTimer);
}

function forgetTrial(id) {
  trials.delete(id);
  storeTrials(trials);
  if (activeId === id) clearTimeout(trialExpiryTimer);
  showOtherTrials(trials, activeId, openLecture);
}

function trialUnavailable(id) {
  forgetTrial(id);
  if (originalFile?.id === id) originalFile = null;
  if (activeId === id) {
    clearResult();
    if (session) cabinet.upload();
  }
  notice("upload-notice", "Проба больше недоступна в этой вкладке. Загрузи запись снова или открой сохранённую лекцию в библиотеке.", true);
}

async function claimTrial(id = activeId) {
  const current = session;
  if (!isTrial(id) || !current) return;
  if (activeId === id) {
    detailRequest++;
    clearTimeout(pollTimer);
    byId("refresh-lecture").disabled = true;
  }
  byId("save-trial").disabled = true;
  notice("trial-notice", "Сохраняем пробу…");
  try {
    await authorized(`/trials/${id}/claim`, browserPost);
    if (session !== current || !isTrial(id)) return;
    forgetTrial(id);
    void cabinet.refresh();
    notice("upload-notice", "Проба сохранена в библиотеке.");
    if (!activeId || id === activeId) {
      openLecture(id, originalFile?.id === id ? originalFile.file.name : null);
      notice("lecture-notice", "Проба сохранена в библиотеке.");
    }
  } catch (error) {
    if (session !== current || !isTrial(id)) return;
    if (error.status === 404) {
      void cabinet.refresh();
      return trialUnavailable(id);
    }
    if (!activeId) openLecture(id);
    const message = error.detail === "Account audio storage quota exceeded"
      ? "Лимит хранения аудио в аккаунте исчерпан." : error.message;
    notice("trial-notice", message, true);
    byId("lecture-result").scrollIntoView();
  } finally {
    byId("save-trial").disabled = false;
    if (id === activeId) byId("refresh-lecture").disabled = false;
  }
}

function prepareFullUpload(selection = null) {
  const selected = selection || (originalFile?.id === activeId ? originalFile : null);
  if (selected) {
    const transfer = new DataTransfer();
    transfer.items.add(selected.file);
    fileInput.files = transfer.files;
    byId("upload-language").value = selected.language;
  } else fileInput.value = "";
  cabinet.upload();
  (selected ? byId("submit-upload") : fileInput).focus({ preventScroll: true });
  const prompt = selected ? "Исходная запись выбрана. " : "Выбери исходную запись. ";
  notice("upload-notice", prompt + (billing.enabled()
    ? "Сначала покажем, сколько минут понадобится для полной лекции. Проба останется отдельно."
    : "Полная лекция появится в библиотеке отдельно."));
}

byId("save-trial").addEventListener("click", () => session ? claimTrial() : showAuth(true, "save"));
byId("login-trial").addEventListener("click", () => showAuth(false, "save"));
byId("full-recording").addEventListener("click", () => session ? prepareFullUpload() : showAuth(false, "full"));

function renderLectureActions(lecture) {
  const review = lecture.status === "needs_review";
  const failed = lecture.status === "failed";
  const busy = retryingId === lecture.id;
  const hasText = !!(lecture.transcription?.clean_text || lecture.review_sample);
  const language = lecture.detected_language || lecture.language;
  const info = byId("language-info");
  info.hidden = !hasText || !language || language === "auto";
  if (!info.hidden) {
    const probability = lecture.language_probability;
    info.textContent = languageName(language) + (probability == null
      ? " · язык записи" : " · уверенность распознавания " + Math.round(probability * 100) + "%");
  }
  byId("lecture-actions").hidden = isProcessing(lecture) || (isTrial(lecture.id) && !lecture.original_duration);
  byId("review-preview").hidden = !review;
  const sample = lecture.review_sample || lecture.transcription?.clean_text || "";
  byId("review-sample").textContent = review ? sample.slice(0, 300) + (sample.length > 300 ? "…" : "") : "";
  byId("confirm-language").hidden = !review;
  const retry = byId("retry-lecture");
  const material = lecture.source_kind && lecture.source_kind !== "audio";
  retry.hidden = !failed && !(material && lecture.status === "completed");
  retry.textContent = lecture.requested_language ? "Повторить распознавание"
    : hasText ? "Создать конспект заново" : "Повторить обработку";
  const picker = byId("language-picker");
  picker.hidden = !!material;
  const select = byId("retry-language");
  const selected = lecture.requested_language || language || "auto";
  if (picker.dataset.lecture !== lecture.id || !picker.open || !select.options.length) {
    fillLanguages(select, uploadOptions?.languages || [], selected);
    picker.open = review;
    picker.dataset.lecture = lecture.id;
  }
  for (const control of byId("lecture-actions").querySelectorAll("button, select")) {
    control.disabled = busy;
  }
}

async function retryLecture(action) {
  const current = session;
  const id = activeId;
  if (!id || (!current && !isTrial(id)) || retryingId === id || !activeLecture || isProcessing(activeLecture)) return;
  retryingId = id;
  renderLectureActions(activeLecture);
  notice("retry-notice", "Передаём задание на обработку…");
  try {
    const queued = await requestResult(id, "/retry", json(action));
    if (current !== session) return;
    if (queued.minutes != null) {
      if (activeId !== id) return void billing.refresh();
      notice("retry-notice");
      return void billing.offer(queued);
    }
    if (action.language && chatByLecture.has(id)) {
      const draft = getChat(id).question;
      chatByLecture.delete(id);
      getChat(id).question = draft;
    }
    if (activeId !== id) {
      void cabinet.refresh();
      return;
    }
    cardIndex = 0;
    byId("language-picker").open = false;
    byId("lecture-actions").hidden = true;
    notice("retry-notice");
    preferredTab = "summary";
    // Keep polling even if the first status request after an accepted retry fails.
    if (activeLecture && isProcessing(queued)) {
      displayLecture({ ...activeLecture, status: queued.status, stalled: false, error_message: null });
    }
    await loadLecture();
  } catch (error) {
    if (current !== session || activeId !== id) return;
    if (error.status === 409 && !/[А-Яа-я]/.test(error.detail)) {
      notice("retry-notice");
      if (error.detail === "Lecture is already queued" && activeLecture) {
        displayLecture({ ...activeLecture, status: "pending", stalled: false, error_message: null });
      }
      await loadLecture();
    } else {
      notice("retry-notice", billingError(error), true);
      if (error.status === 402) void billing.refresh();
    }
  } finally {
    if (current === session && retryingId === id) {
      retryingId = null;
      if (activeId === id && activeLecture) renderLectureActions(activeLecture);
    }
  }
}

byId("retry-lecture").addEventListener("click", () => retryLecture({}));
byId("confirm-language").addEventListener("click", () => retryLecture({ confirm_language: true }));
byId("language-form").addEventListener("submit", (event) => {
  event.preventDefault();
  void retryLecture({ language: byId("retry-language").value });
});

function lectureName(lecture) {
  return lecture.filename || `Лекция ${lecture.id.slice(0, 8)}`;
}

function statusBadge(lecture) {
  return element("span", lecture.stalled ? "Задержка" : states[lecture.status], `status ${lecture.status}`);
}

const dropZone = byId("drop-zone");
dropZone.addEventListener("dragover", (event) => { event.preventDefault(); dropZone.classList.add("is-dragging"); });
dropZone.addEventListener("dragleave", () => dropZone.classList.remove("is-dragging"));
dropZone.addEventListener("drop", (event) => {
  event.preventDefault();
  dropZone.classList.remove("is-dragging");
  if (fileInput.disabled || !event.dataTransfer.files.length) return;
  const selection = new DataTransfer();
  selection.items.add(event.dataTransfer.files[0]);
  fileInput.files = selection.files;
  fileInput.dispatchEvent(new Event("change"));
});
fileInput.addEventListener("change", () => {
  notice("upload-notice");
  if (!session) showFileDuration(fileInput.files[0]);
});
byId("upload-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const current = session;
  const revision = guestRevision;
  const file = upload.file;
  const warning = upload.validate(file);
  if (warning) return notice("upload-notice", warning, true);
  const data = new FormData();
  data.set("language", byId("upload-language").value);
  const subject = byId("upload-subject");
  if (current && subject.value) data.set("subject_id", subject.value);
  data.set("file", file);
  const submit = byId("submit-upload");
  upload.busy(true);
  submit.disabled = fileInput.disabled = byId("upload-language").disabled = true;
  subject.disabled = byId("add-upload-subject").disabled = true;
  notice("upload-notice", upload.material ? "Загружаем материал…" : current && billing.enabled() ? "Загружаем запись и проверяем длительность…" : "Отправляем запись…");
  try {
    const result = current
      ? await upload.send(data)
      : await request("/trials/upload", { ...browserPost, body: data });
    if (session !== current || (!current && guestRevision !== revision)) return;
    fileInput.value = "";
    if (current) {
      notice("upload-notice");
      subject.value = "";
      if (byId("upload-panel").hidden) {
        if (result.minutes != null) void billing.refresh();
        else void cabinet.refresh();
        return;
      }
      if (result.minutes != null) return void billing.offer(result);
    } else {
      trials.set(result.id, Date.now());
      storeTrials(trials);
      originalFile = { id: result.id, file, language: data.get("language") };
      notice("upload-notice", "Запись принята. Проба появится ниже.");
      showFileDuration(null);
    }
    openLecture(result.id, file.name);
  } catch (error) {
    if (session !== current) return;
    const message = {
      409: error.detail === "Account audio storage quota exceeded" && "Лимит хранения аудио в аккаунте исчерпан.",
      429: `Лимит обработок исчерпан. Попробуй через ${Math.ceil((error.retryAfter || 60) / 60)} мин.`,
      507: "На сервере мало места. Попробуй загрузить запись позже.",
    }[error.status];
    notice("upload-notice", message || billingError(error), true);
  } finally {
    submit.disabled = fileInput.disabled = byId("upload-language").disabled = false;
    subject.disabled = byId("add-upload-subject").disabled = false;
    upload.busy(false);
  }
});

function openLecture(id, filename, scroll = true, tab = "summary", time) {
  clearResult();
  activeId = id;
  preferredTab = tab;
  cabinet.lecture(id, tab, time);
  showOtherTrials(trials, id, openLecture);
  cardIndex = 0;
  byId("chat-form").reset();
  byId("question").value = chatByLecture.get(id)?.question || "";
  notice("chat-notice");
  byId("lecture-result").hidden = false;
  byId("lecture-content").hidden = true;
  byId("lecture-title").textContent = filename || lectureName({ id });
  notice("lecture-notice", "Загружаем лекцию…");
  if (session) byId("lecture-title").focus({ preventScroll: true });
  else if (scroll) {
    byId("lecture-result").scrollIntoView();
    byId("lecture-title").focus({ preventScroll: true });
  }
  void loadLecture();
}

function isProcessing(lecture) {
  return lecture?.status === "pending" || lecture?.status === "processing";
}

function displayLecture(data) {
  const previous = activeLecture;
  activeLecture = data;
  cabinet.showLecture(data);
  if (!isTrial(data.id)) billing.lecture(data);
  const prefix = { document: "Документ · ", photo: "Фото · " }[data.source_kind] || "";
  byId("lecture-title").textContent = prefix + lectureName(data);
  notice("lecture-notice", statusText(data), data.status === "failed");
  showTrialActions(data, !!session);
  if (originalFile?.id === data.id) originalFile.language = data.language;
  if (isTrial(data.id) && data.trial_expires_at) {
    clearTimeout(trialExpiryTimer);
    trialExpiryTimer = setTimeout(() => trialUnavailable(data.id), Math.max(0, Date.parse(data.trial_expires_at) - Date.now()));
  }
  renderLectureActions(data);
  const processingChanged = !previous || previous.id !== data.id ||
    previous.status !== data.status || previous.updated_at !== data.updated_at;
  const changed = processingChanged || !!previous.transcription !== !!data.transcription ||
    previous.notes?.version !== data.notes?.version ||
    ["photos", "speech", "translate", "maps"].some(key => previous.features?.[key] !== data.features?.[key]);
  // Edits in another tab and plan changes do not invalidate an in-progress quiz.
  if (processingChanged) quiz.clear();
  if (!data.transcription && !data.summary) {
    clearMaterials();
    byId("lecture-content").hidden = true;
    clearPlayer();
  } else if (changed) renderResults(data);
  else {
    updateCardMark();
    quiz.refreshHistory();
  }
}

async function loadLecture() {
  clearTimeout(pollTimer);
  if (!activeId || (!session && !isTrial())) return;
  if (loggingOut) {
    pollTimer = setTimeout(loadLecture, 3500);
    return;
  }
  const id = activeId;
  const current = session;
  const run = ++detailRequest;
  const refresh = byId("refresh-lecture");
  refresh.disabled = true;
  try {
    const data = await requestResult(id);
    if (session !== current || run !== detailRequest || id !== activeId) return;
    displayLecture(data);
    if (isProcessing(data)) pollTimer = setTimeout(loadLecture, data.stalled ? 15000 : 3500);
  } catch (error) {
    if (session !== current || run !== detailRequest || id !== activeId) return;
    if (error.status === 404 && isTrial(id)) return trialUnavailable(id);
    if (loggingOut) {
      pollTimer = setTimeout(loadLecture, 3500);
      return;
    }
    const temporary = error.status == null || error.status === 429 || error.status >= 500;
    if (temporary && (!activeLecture || isProcessing(activeLecture))) {
      notice("lecture-notice", "Не удалось обновить статус. Повторим проверку автоматически.", true);
      pollTimer = setTimeout(loadLecture, 7000);
    } else {
      notice("lecture-notice", error.message, true);
    }
  } finally {
    if (run === detailRequest) refresh.disabled = false;
  }
}

function statusText(lecture) {
  if (lecture.source_kind && lecture.source_kind !== "audio") {
    if (lecture.status === "failed") {
      const error = lecture.error_message || "";
      if (/^[А-ЯЁ]/.test(error)) return error;
      return lecture.transcription ? "Текст сохранён. Попробуй создать конспект заново." : "Обработка не удалась. Повтори попытку.";
    }
    if (lecture.status === "processing" && !lecture.transcription) {
      return lecture.source_kind === "photo" ? "Распознаём текст на снимке…" : "Читаем документ…";
    }
  }
  if (lecture.processing_step === "payment") return "Материалы готовы. Ждём подтверждения списания за лекцию.";
  if (lecture.stalled) return "Обработка задерживается. Запись сохранена. Мы проверим статус автоматически.";
  if (lecture.status === "pending") return "В очереди. Статус обновляется автоматически.";
  if (lecture.status === "processing") {
    if (lecture.processing_step === "notes") return "Речь распознана. Готовим конспект и карточки…";
    if (lecture.requested_language) return "Распознаём запись заново. Предыдущий текст пока доступен.";
    if (lecture.transcription) return "Текст уже можно скачать. Готовим конспект и карточки…";
    return "Распознаём речь. Статус обновляется автоматически.";
  }
  if (lecture.status === "needs_review") {
    return "Не удалось уверенно определить язык. Проверь текст перед созданием конспекта.";
  }
  if (lecture.status === "failed") {
    const error = lecture.error_message || "";
    if (error.startsWith("Резерв оплаты истёк")) return error;
    if (error.startsWith("Task queue")) return "Очередь недоступна. Запись сохранена, обработку можно запустить снова.";
    if (error === "No speech was detected in the recording") return "В записи не обнаружена речь. Проверь звук и попробуй ещё раз.";
    if (error === "Audio duration exceeds the configured limit or is invalid") return "Длительность записи превышает лимит или её не удалось определить.";
    if (error === "The selected language is unavailable for this speech model") return "Модель не поддерживает выбранный язык. Выбери другой язык записи.";
    if (["Unable to decode the audio file", "File contents do not match a supported audio format"].includes(error)) return "Не удалось прочитать запись. Проверь файл и попробуй ещё раз.";
    if (lecture.transcription && !lecture.requested_language) {
      return "Конспект не готов. Расшифровка сохранена. Её можно скачать или повторить создание конспекта.";
    }
    return "Не удалось обработать запись. Повтори обработку позже или измени язык.";
  }
  return lecture.duration == null || lecture.trial_expires_at || lecture.original_duration > 300
    ? "Готово" : `Готово · ${clock(Math.round(lecture.duration))}`;
}

byId("refresh-lecture").addEventListener("click", loadLecture);

function selectTab(name, remember = true) {
  if (remember) preferredTab = name;
  if (remember) cabinet.tabChanged(name);
  if (name === "quiz" && activeLecture?.status === "completed" && !isTrial()) quiz.show(activeLecture);
  for (const button of tabs) {
    const selected = button.dataset.tab === name;
    button.tabIndex = selected ? 0 : -1;
    button.setAttribute("aria-selected", String(selected));
    byId(`view-${button.dataset.tab}`).hidden = !selected;
  }
  if (name === "chat") alignAnswer();
}

for (const tab of tabs) {
  tab.addEventListener("click", () => selectTab(tab.dataset.tab));
  tab.addEventListener("keydown", (event) => {
    const available = tabs.filter((button) => !button.hidden);
    const index = available.indexOf(tab);
    const size = available.length;
    const keys = { ArrowLeft: (index + size - 1) % size, ArrowRight: (index + 1) % size, Home: 0, End: size - 1 };
    if (!Object.hasOwn(keys, event.key)) return;
    event.preventDefault();
    const next = available[keys[event.key]];
    selectTab(next.dataset.tab);
    next.focus();
  });
}
for (const link of document.querySelectorAll("[data-result-view]")) {
  link.addEventListener("click", (event) => {
    const view = link.dataset.resultView;
    if (!activeLecture?.transcription || byId(`tab-${view}`).hidden) return;
    selectTab(view);
    event.preventDefault();
    goToSection("lecture-result");
    byId(`tab-${view}`).focus({ preventScroll: true });
  });
}

function renderMarkdown(target, source) {
  renderNotes(target, noteBlocks(source));
}

function renderResults(lecture) {
  clearMaterials();
  const audio = !lecture.source_kind || lecture.source_kind === "audio";
  byId("tab-transcript").textContent = audio ? "Расшифровка" : "Текст";
  const summary = lecture.summary;
  const ready = !!summary && lecture.status === "completed";
  const personal = ready && !isTrial(lecture.id);
  const parts = lecture.transcription?.timestamps_json || [];
  const text = lecture.transcription?.clean_text || "";
  const hasText = !!text.trim();
  const visible = {
    summary: !!summary,
    transcript: hasText || parts.length > 0,
    cards: !!summary,
    quiz: personal && (hasText || lecture.quiz_available),
    chat: personal && hasText,
  };
  byId("download-notes-txt").hidden = !ready || !lecture.notes;
  byId("download-anki").hidden = !personal || !summary.flashcards.length;
  const tabList = byId("tab-transcript").parentElement;
  byId("previous-notes").hidden = !summary || ready;
  byId("summary-exports").hidden = !ready;
  tabList.classList.toggle("transcript-only", !summary);
  for (const tab of tabs) tab.hidden = !visible[tab.dataset.tab];
  tabList.dataset.count = tabs.filter(tab => !tab.hidden).length;
  if (summary) {
    if (personal && lecture.notes) {
      const path = "/materials/" + lecture.id;
      const current = session;
      reader = mountNotes({
        root: byId("summary-content"), lecture, userId: session.user_id, features: lecture.features,
        async save(body) {
          const saved = await authorized(path + "/notes", { ...json(body), method: "PUT" });
          if (current === session && activeLecture?.id === lecture.id &&
              activeLecture.notes?.version === body.version) activeLecture.notes = saved;
          return saved;
        },
        translate: async body => (await authorized(path + "/translation", json(body))).text,
      });
    } else if (lecture.notes?.edited) {
      renderNotes(byId("summary-content"), noteBlocks(lecture.notes.text));
    } else {
      const { body } = noteSections(summary.structured_markdown, summary.key_points_json);
      renderNotes(byId("summary-content"), body);
    }
    byId("view-summary").classList.toggle("compact-summary", summary.structured_markdown.length < 750);
    const points = byId("key-points");
    points.hidden = byId("key-points-title").hidden = !summary.key_points_json.length;
    points.replaceChildren(...summary.key_points_json.map((point) => element("li", point)));
    renderCard();
    if (visible.chat) renderChat();
  }
  const segments = parts.map((part) => {
    const row = element("div", undefined, "segment");
    row.append(element("time", clock(part.start)), element("p", part.text));
    return row;
  });
  byId("transcript-content").replaceChildren(...(segments.length ? segments : [element("p", text)]));
  byId("download-transcript").disabled = !hasText;
  byId("download-timestamps").hidden = !parts.length;
  byId("download-vtt").hidden = !canExportVtt(parts);
  const route = studyRoute(location.hash);
  const selected = visible[preferredTab] ? preferredTab : summary ? "summary" : "transcript";
  selectTab(selected, selected === preferredTab || ready);
  byId("lecture-content").hidden = false;
  if (audio && visible.transcript) {
    const showTranscript = () => selectTab("transcript");
    mountPlayer(lecture, apiRoot + resultPath(lecture.id) + "/audio", showTranscript,
      route.id === lecture.id ? route.time : undefined);
    if (ready && lecture.features) releaseMoments = mountMoments({ lecture, api: authorized, json, showTranscript });
  } else {
    clearPlayer();
    if (lecture.source_kind === "photo" && lecture.features?.photos) {
      releaseMoments = mountPhotoSource(lecture.id, authorized);
    }
  }
  if (ready && !parts.length && selected === "transcript" && route.id === lecture.id &&
      route.tab === "transcript" && route.offset != null && route.length != null) {
    // A disclosure for the source photo can precede the recognised text.
    focusRow(byId("transcript-content").querySelector(":scope > p"), route);
    return;
  }
  const query = new URLSearchParams(location.hash.split("?")[1]).get("find")?.trim();
  if (query && ready) {
    if (preferredTab === "summary") reader?.focusMatch(query);
    if (preferredTab === "transcript") {
      const rows = [...byId("transcript-content").querySelectorAll(":scope > p, .segment > p")];
      const hit = rows.find(row => row.textContent.toLowerCase().includes(query.toLowerCase()));
      if (hit) focusRow(hit, query);
      else {
        const offset = text.toLowerCase().indexOf(query.toLowerCase());
        if (offset < 0 || !rows.length) return;
        let index = 0;
        let size = 0;
        while (index < rows.length - 1 && (size += rows[index].textContent.length + 1) <= offset) index++;
        focusRow(rows[index]);
      }
    }
  }
}

function downloadMaterial(blob, suffix) {
  const url = URL.createObjectURL(blob);
  const link = element("a");
  link.href = url;
  link.download = lectureName(activeLecture).replace(/\.[^.]+$/, "") + suffix;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}

byId("download-notes-txt").addEventListener("click", () => {
  if (activeLecture?.notes) downloadMaterial(
    new Blob([activeLecture.notes.text], { type: "text/plain;charset=utf-8" }), " — конспект.txt",
  );
});
byId("download-anki").addEventListener("click", async event => {
  const id = activeId;
  const current = session;
  const button = event.currentTarget;
  button.disabled = true;
  try {
    const blob = await authorized("/materials/" + id + "/anki", { download: true });
    if (session === current && id === activeLecture?.id) {
      downloadMaterial(blob, " — Anki.txt");
      notice("card-notice", "В Anki выбери «Импорт», затем скачанный файл. Первое поле — вопрос, второе — ответ.");
    }
  } catch (error) {
    if (session === current && id === activeLecture?.id) notice("card-notice", billingError(error), true);
  } finally { button.disabled = false; }
});

async function downloadSummary(format) {
  const id = activeId;
  const current = session;
  if (!id || activeLecture?.status !== "completed") return;
  const button = byId("download-" + format);
  button.disabled = true;
  notice("export-notice", "Готовим файл…");
  try {
    const blob = await requestResult(id, "/summary." + format, { download: true });
    if (session !== current || activeId !== id) return;
    const url = URL.createObjectURL(blob);
    const link = element("a");
    link.href = url;
    link.download = lectureName(activeLecture).replace(/\.[^.]+$/, "") + " — конспект." + format;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
    notice("export-notice");
  } catch (error) {
    if (session === current && activeId === id) notice("export-notice", error.message, true);
  } finally { button.disabled = false; }
}
for (const format of ["pdf", "docx"]) {
  byId("download-" + format).addEventListener("click", () => downloadSummary(format));
}

function downloadTranscript(format) {
  const transcript = activeLecture?.transcription;
  if (!transcript) return;
  const text = exportText(transcript, format);
  const type = format === "vtt" ? "text/vtt;charset=utf-8" : "text/plain;charset=utf-8";
  const url = URL.createObjectURL(new Blob([text], { type }));
  const link = element("a");
  link.href = url;
  const suffix = { plain: ".txt", timed: " — таймкоды.txt", vtt: ".vtt" };
  link.download = lectureName(activeLecture).replace(/\.[^.]+$/, "") + suffix[format];
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
byId("download-transcript").addEventListener("click", () => downloadTranscript("plain"));
byId("download-timestamps").addEventListener("click", () => downloadTranscript("timed"));
byId("download-vtt").addEventListener("click", () => downloadTranscript("vtt"));

function renderCard() {
  const cards = activeLecture?.summary?.flashcards || [];
  if (cardIndex >= cards.length) cardIndex = 0;
  const card = cards[cardIndex];
  byId("card-count").textContent = card ? `Карточка ${cardIndex + 1} из ${cards.length}` : "";
  byId("card-question").textContent = card?.question || "Карточки пока отсутствуют.";
  byId("card-answer").textContent = card?.answer || "";
  byId("card-answer").hidden = true;
  const reveal = byId("reveal-card");
  reveal.hidden = !card;
  reveal.textContent = "Показать ответ";
  reveal.setAttribute("aria-expanded", "false");
  byId("previous-card").disabled = cardIndex === 0;
  byId("next-card").disabled = cardIndex + 1 >= cards.length;
  notice("card-notice");
  updateCardMark();
}
byId("reveal-card").addEventListener("click", () => {
  const answer = byId("card-answer");
  answer.hidden = !answer.hidden;
  const reveal = byId("reveal-card");
  reveal.textContent = answer.hidden ? "Показать ответ" : "Скрыть ответ";
  reveal.setAttribute("aria-expanded", String(!answer.hidden));
  updateCardMark();
});
function updateCardMark() {
  const cards = activeLecture?.summary?.flashcards || [];
  const card = cards[cardIndex];
  const mark = byId("study-card");
  mark.hidden = !card || isTrial() || activeLecture?.status !== "completed";
  if (mark.hidden) return;
  mark.disabled = !!card.saving || (!card.studied && byId("card-answer").hidden);
  mark.setAttribute("aria-pressed", String(card.studied));
  mark.textContent = card.studied ? "Изучена · отменить" : "Отметить изученной";
  mark.title = mark.disabled ? "Сначала посмотри ответ" : "";
  byId("card-count").textContent = `Карточка ${cardIndex + 1} из ${cards.length} · Изучено ${cards.filter((item) => item.studied).length}`;
}
byId("study-card").addEventListener("click", async () => {
  const lecture = activeLecture;
  const owner = session;
  const card = lecture?.summary?.flashcards[cardIndex];
  if (!card || card.saving || isTrial() || lecture.status !== "completed") return;
  card.saving = true;
  updateCardMark();
  notice("card-notice");
  try {
    const saved = await authorized(`/lectures/${lecture.id}/cards/${card.id}`,
      { ...json({ studied: !card.studied }), method: "PUT" });
    if (owner !== session) return;
    const activeCard = activeLecture?.summary?.flashcards.find((item) => item.id === saved.id);
    if (activeCard) activeCard.studied = saved.studied;
    cabinet.progressSaved();
  } catch (error) {
    if (owner === session && activeId === lecture.id) notice("card-notice", "Не удалось сохранить отметку. " + error.message, true);
  } finally {
    card.saving = false;
    if (owner === session && activeId === lecture.id) updateCardMark();
  }
});
byId("previous-card").addEventListener("click", () => { cardIndex--; renderCard(); });
byId("next-card").addEventListener("click", () => { cardIndex++; renderCard(); });

function updateChatControls() {
  const chat = chatByLecture.get(activeId);
  const busy = chat?.pending === true;
  byId("chat-starters").hidden = busy || !!byId("question").value.trim();
  byId("question").disabled = byId("chat-submit").disabled = busy;
  notice("chat-notice", busy ? "Тьютор готовит ответ…" : chat?.error, !!chat?.error);
}

function alignAnswer() {
  const log = byId("chat-log");
  const answer = log.lastElementChild;
  if (!answer || !log.clientHeight || !log.dataset.unread) return;
  // Keep the beginning of a long explanation visible. Short answers can
  // share the available height with their question.
  log.scrollTop = log.scrollHeight - Math.max(log.clientHeight, answer.offsetHeight);
  delete log.dataset.unread;
}

function renderChat() {
  const log = byId("chat-log");
  const messages = chatByLecture.get(activeId)?.messages || [];
  log.replaceChildren(...messages.map(({ author, text }) => {
    const bubble = element("div", undefined, `chat-bubble ${author === "Ты" ? "user" : "tutor"}`);
    bubble.append(element("strong", author));
    if (author === "Ты") bubble.append(element("p", text));
    else renderMarkdown(bubble.appendChild(element("div", undefined, "prose")), text);
    return bubble;
  }));
  log.dataset.unread = "true";
  alignAnswer();
  updateChatControls();
}

function getChat(id) {
  if (!chatByLecture.has(id)) chatByLecture.set(id, { messages: [], question: "", pending: false, error: "" });
  return chatByLecture.get(id);
}

// A starter only fills the field. The student chooses when to spend a question.
for (const starter of document.querySelectorAll("#chat-starters button")) {
  starter.addEventListener("click", () => {
    const input = byId("question");
    if (!activeId || !session || input.disabled || input.value.trim()) return;
    input.value = starter.dataset.question;
    input.dispatchEvent(new Event("input"));
    input.focus();
  });
}
byId("question").addEventListener("input", (event) => {
  if (session && activeId) getChat(activeId).question = event.target.value;
  byId("chat-starters").hidden = !!event.target.value.trim() || event.target.disabled;
});

byId("chat-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const current = session;
  const id = activeId;
  if (!id || activeLecture?.status !== "completed") return;
  const input = byId("question");
  const question = input.value.trim();
  if (!question) { notice("chat-notice", "Напиши вопрос по лекции.", true); return; }
  const chat = getChat(id);
  if (chat.pending) return;
  chat.pending = true;
  chat.question = question;
  chat.error = "";
  updateChatControls();
  try {
    const response = await authorized(`/lectures/${id}/chat`, json({ question }));
    if (session !== current || chatByLecture.get(id) !== chat) return;
    chat.messages.push({ author: "Ты", text: question }, { author: "Тьютор", text: response.answer });
    chat.question = "";
    if (id === activeId) input.value = "";
  } catch (error) {
    chat.error = billingError(error);
  } finally {
    chat.pending = false;
    if (session === current) void billing.refresh();
    if (session === current && id === activeId && chatByLecture.get(id) === chat) renderChat();
  }
});
