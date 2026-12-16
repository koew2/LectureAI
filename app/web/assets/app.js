import { canExportVtt, clock, exportText, fillLanguages, languageName, limitText } from "./lecture-tools.js";

const byId = (id) => document.getElementById(id);
const apiRoot = "/api/v1";
const pageSize = 30;
const states = {
  pending: "В очереди", processing: "Обрабатывается", needs_review: "Проверь язык",
  completed: "Готово", failed: "Ошибка",
};
const errors = {
  400: "Проверь введённые данные или выбранный файл.", 401: "Войди в аккаунт ещё раз.",
  404: "Лекция не найдена.", 409: "Запрос сейчас недоступен.",
  413: "Файл слишком большой.", 415: "Выбери файл MP3, WAV или M4A.",
  422: "Проверь данные в форме.", 429: "Слишком много запросов. Попробуй чуть позже.",
  503: "Сервис временно недоступен. Попробуй ещё раз.",
};
const tabs = [...document.querySelectorAll("[data-tab]")];
const authDialog = byId("auth-dialog");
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
let pendingRegistration = null;
let authBusy = false;
let session = null;
let adminWindow = null;
let adminRequestId = null;
let refreshInFlight = null;
let loggingOut = false;
let lectures = [];
let libraryRequest = 0;
let libraryOffset = 0;
let hasMore = false;
let activeId = null;
let activeLecture = null;
let detailRequest = 0;
let pollTimer;
let preferredTab = "summary";
let cardIndex = 0;

function notice(id, message = "", isError = false) {
  const el = byId(id);
  el.textContent = message;
  el.hidden = !message;
  el.classList.toggle("error", isError);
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
    if (response.headers.get("content-type")?.includes("application/json")) {
      error.detail = (await response.json().catch(() => null))?.detail;
    }
    throw error;
  }
  return response.status === 204 ? null : response.json();
}

const browserHeaders = { "X-EduFlow-Browser": "1" };
const browserPost = { method: "POST", headers: browserHeaders };
const sessionEventKey = "lectureai-session-event";
const sessionChannel = typeof BroadcastChannel === "function" ? new BroadcastChannel(sessionEventKey) : null;
let sessionRevision = 0;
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
  byId("open-admin").hidden = byId("api-docs-footer").hidden = !isAdmin;
  if (!isAdmin) closeAdminWindow();
}

function setSession(value) {
  sessionRevision++;
  refreshInFlight = null;
  session = value;
  updateAdminControls(value?.is_admin);
  byId("guest-panel").hidden = !!value;
  byId("study-panel").hidden = !value;
  byId("account").textContent = value ? "Выйти" : "Войти";
  byId("header-register").hidden = !!value;
  byId("header-library").hidden = !value;
  byId("menu-account").textContent = value ? "Выйти" : "Создать аккаунт";
  byId("menu-account").hidden = logoutPending;
  lectures = [];
  libraryOffset = 0;
  hasMore = false;
  activeId = null;
  activeLecture = null;
  clearTimeout(pollTimer);
  chatByLecture.clear();
  resetLectureExtras();
  byId("lecture-result").hidden = true;
  byId("lecture-content").hidden = true;
  for (const id of ["lecture-title", "summary-content", "key-points", "transcript-content", "card-question", "card-answer", "chat-log"]) {
    byId(id).replaceChildren();
  }
  notice("lecture-notice");
  notice("chat-notice");
  notice("library-notice");
  byId("upload-form").reset();
  byId("chat-form").reset();
  updateChatControls();
  notice("upload-notice");
  renderLibrary();
  if (value) void loadLibrary();
}

function authMode(create) {
  registration = create;
  pendingRegistration = null;
  authForm.hidden = false;
  verifyForm.hidden = true;
  verifyForm.reset();
  byId("auth-title").textContent = create ? "Создать аккаунт" : "Войти";
  byId("auth-hint").hidden = create;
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
  setSession(timedAccess(pair));
  announceSession("login");
  notice("session-notice");
  authDialog.close();
  location.hash = "workspace";
  fileInput.focus({ preventScroll: true });
}

function showAuth(create = false) {
  if (loggingOut || logoutPending) {
    void finishLogout();
    return;
  }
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
    setSession(pair ? timedAccess(pair) : null);
    notice("session-notice");
  } catch {
    if (revision === sessionRevision) {
      notice("session-notice", "Не удалось проверить сеанс. Проверь подключение и обнови страницу.", true);
    }
  }
}

function syncSession(action) {
  if (action === "login") {
    hideSession(false);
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
window.addEventListener("online", () => { if (logoutPending) void retryLogout(); });
window.addEventListener("pageshow", (event) => { if (event.persisted) void restoreSession(); });
queueMicrotask(restoreSession);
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
  adminWindow?.close();
  adminWindow = null;
  adminRequestId = null;
}

window.addEventListener("pagehide", closeAdminWindow);
byId("open-admin").addEventListener("click", () => {
  if (!session?.is_admin) return;
  if (adminWindow && !adminWindow.closed) {
    adminWindow.focus();
    return;
  }
  adminWindow = window.open("/admin", "eduflow-admin", "popup,width=1100,height=760");
  if (!adminWindow) {
    byId("workspace").scrollIntoView();
    notice("library-notice", "Разреши всплывающее окно для LectureAI и нажми кнопку ещё раз.", true);
  }
});

window.addEventListener("message", async (event) => {
  if (event.origin !== location.origin || !adminWindow || event.source !== adminWindow) return;
  const { type, requestId, result, level, before, view = "processing" } = event.data || {};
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

byId("workspace-login").addEventListener("click", () => showAuth());
byId("start-lecture").addEventListener("click", (event) => {
  if (session || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  showAuth();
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
    const message = error.status === 400 ? "Код неверный, истёк или исчерпаны попытки. Проверь письмо или запроси новый код." : error.message;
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
    byId("ai-disclosure").textContent = options.local_ai
      ? "Конспект, карточки и ответы создаёт ИИ."
      : "Для конспекта, карточек и ответов на вопросы фрагменты расшифровки передаются внешнему ИИ.";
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

function renderLectureActions(lecture) {
  const review = lecture.status === "needs_review";
  const failed = lecture.status === "failed";
  const busy = retryingId === lecture.id;
  const hasText = !!lecture.transcription?.clean_text;
  const language = lecture.detected_language || lecture.language;
  const info = byId("language-info");
  info.hidden = !hasText || !language || language === "auto";
  if (!info.hidden) {
    const probability = lecture.language_probability;
    info.textContent = languageName(language) + (probability == null
      ? " · язык записи" : " · уверенность распознавания " + Math.round(probability * 100) + "%");
  }
  byId("lecture-actions").hidden = isProcessing(lecture);
  byId("review-preview").hidden = !review;
  const sample = lecture.transcription?.clean_text || "";
  byId("review-sample").textContent = review ? sample.slice(0, 300) + (sample.length > 300 ? "…" : "") : "";
  byId("confirm-language").hidden = !review;
  const retry = byId("retry-lecture");
  retry.hidden = !failed;
  retry.textContent = lecture.requested_language ? "Повторить распознавание"
    : hasText ? "Создать конспект заново" : "Повторить обработку";
  const picker = byId("language-picker");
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
  if (!id || !current || retryingId === id || !activeLecture || isProcessing(activeLecture)) return;
  retryingId = id;
  renderLectureActions(activeLecture);
  notice("retry-notice", "Передаём задание на обработку…");
  try {
    await authorized("/lectures/" + id + "/retry", json(action));
    if (current !== session) return;
    if (action.language && chatByLecture.has(id)) {
      const draft = getChat(id).question;
      chatByLecture.delete(id);
      getChat(id).question = draft;
    }
    void loadLibrary();
    if (activeId !== id) return;
    cardIndex = 0;
    byId("language-picker").open = false;
    byId("lecture-actions").hidden = true;
    notice("retry-notice");
    preferredTab = "summary";
    await loadLecture();
  } catch (error) {
    if (current !== session || activeId !== id) return;
    if (error.status === 409) { notice("retry-notice"); await loadLecture(); }
    else notice("retry-notice", error.message, true);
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

function renderLibrary() {
  const list = byId("lecture-list");
  list.replaceChildren();
  for (const lecture of lectures) {
    const row = element("button", undefined, "lecture-row");
    row.type = "button";
    if (lecture.id === activeId) row.setAttribute("aria-current", "true");
    const title = element("span");
    title.append(element("strong", lectureName(lecture)), element("small", new Date(lecture.created_at).toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short" })));
    row.append(title, element("span", lecture.stalled ? "Задержка" : states[lecture.status], `status ${lecture.status}`));
    row.addEventListener("click", () => openLecture(lecture.id));
    const item = element("li");
    item.append(row);
    list.append(item);
  }
  byId("more-lectures").hidden = !hasMore;
}

async function loadLibrary(append = false) {
  const current = session;
  const run = ++libraryRequest;
  const controls = [byId("reload-list"), byId("more-lectures")];
  controls.forEach((control) => { control.disabled = true; });
  notice("library-notice", "Загружаем список…");
  try {
    const offset = append ? libraryOffset : 0;
    const items = await authorized(`/lectures?offset=${offset}&limit=${pageSize}`);
    if (session !== current || run !== libraryRequest) return;
    lectures = append ? lectures.concat(items.filter((item) => !lectures.some(({ id }) => id === item.id))) : items;
    libraryOffset = offset + items.length;
    hasMore = items.length === pageSize;
    renderLibrary();
    notice("library-notice", lectures.length ? "" : "Здесь появятся загруженные лекции.");
  } catch (error) {
    if (session === current && run === libraryRequest) notice("library-notice", error.message, true);
  } finally {
    if (run === libraryRequest) controls.forEach((control) => { control.disabled = false; });
  }
}

byId("reload-list").addEventListener("click", () => loadLibrary());
byId("more-lectures").addEventListener("click", () => loadLibrary(true));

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
  notice("upload-notice");
});
fileInput.addEventListener("change", () => notice("upload-notice"));
byId("upload-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const current = session;
  const file = fileInput.files[0];
  if (!file || !/\.(mp3|wav|m4a)$/i.test(file.name) || !file.size) {
    notice("upload-notice", "Выбери непустой файл MP3, WAV или M4A.", true);
    return;
  }
  if (uploadOptions && file.size > uploadOptions.max_upload_bytes) {
    notice("upload-notice", "Запись слишком большая. " + limitText(uploadOptions), true);
    return;
  }
  const data = new FormData();
  data.set("language", byId("upload-language").value);
  data.set("file", file);
  const submit = event.currentTarget.querySelector('button[type="submit"]');
  submit.disabled = fileInput.disabled = byId("upload-language").disabled = true;
  notice("upload-notice", "Отправляем запись…");
  try {
    const result = await authorized("/lectures/upload", { method: "POST", body: data });
    if (session !== current) return;
    fileInput.value = "";
    notice("upload-notice", "Запись добавлена в библиотеку. О результате обработки сообщим по почте.");
    void loadLibrary();
    openLecture(result.id, file.name);
  } catch (error) {
    if (session !== current) return;
    const message = {
      409: "Лимит хранения аудио в аккаунте исчерпан.",
      507: "На сервере мало места. Попробуй загрузить запись позже.",
    }[error.status];
    notice("upload-notice", message || error.message, true);
  } finally {
    submit.disabled = fileInput.disabled = byId("upload-language").disabled = false;
  }
});

function openLecture(id, filename) {
  activeId = id;
  activeLecture = null;
  byId("lecture-actions").hidden = true;
  byId("language-picker").open = false;
  notice("retry-notice");
  cardIndex = 0;
  byId("chat-form").reset();
  byId("question").value = chatByLecture.get(id)?.question || "";
  notice("chat-notice");
  byId("lecture-result").hidden = false;
  byId("lecture-content").hidden = true;
  byId("lecture-title").textContent = filename || lectureName(lectures.find((item) => item.id === id) || { id });
  notice("lecture-notice", "Загружаем лекцию…");
  renderLibrary();
  byId("lecture-result").scrollIntoView();
  byId("lecture-title").focus({ preventScroll: true });
  void loadLecture();
}

function isProcessing(lecture) {
  return lecture?.status === "pending" || lecture?.status === "processing";
}

async function loadLecture() {
  clearTimeout(pollTimer);
  if (!activeId || !session) return;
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
    const data = await authorized(`/lectures/${id}`);
    if (session !== current || run !== detailRequest) return;
    const previous = activeLecture;
    activeLecture = data;
    lectures = lectures.map((item) => item.id === id ? data : item);
    renderLibrary();
    byId("lecture-title").textContent = lectureName(data);
    notice("lecture-notice", statusText(data), data.status === "failed");
    renderLectureActions(data);
    const changed = !previous || previous.status !== data.status || previous.updated_at !== data.updated_at;
    if (!data.transcription) byId("lecture-content").hidden = true;
    else if (changed || !previous?.transcription) renderResults(data);
    if (isProcessing(data)) pollTimer = setTimeout(loadLecture, data.stalled ? 15000 : 3500);
  } catch (error) {
    if (session !== current || run !== detailRequest) return;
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
  if (lecture.stalled) return "Обработка задерживается. Запись сохранена. Мы проверим статус автоматически.";
  if (lecture.status === "pending") return "В очереди. Статус обновляется автоматически.";
  if (lecture.status === "processing") {
    if (lecture.requested_language) return "Распознаём запись заново. Предыдущий текст пока доступен.";
    if (lecture.transcription) return "Текст уже можно скачать. Готовим конспект и карточки…";
    return "Распознаём речь. Статус обновляется автоматически.";
  }
  if (lecture.status === "needs_review") {
    return "Не удалось уверенно определить язык. Проверь текст перед созданием конспекта.";
  }
  if (lecture.status === "failed") {
    const error = lecture.error_message || "";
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
  return lecture.duration == null ? "Готово" : `Готово · ${clock(lecture.duration)}`;
}

byId("refresh-lecture").addEventListener("click", loadLecture);

function selectTab(name, remember = true) {
  if (remember) preferredTab = name;
  for (const button of tabs) {
    const selected = button.dataset.tab === name;
    button.tabIndex = selected ? 0 : -1;
    button.setAttribute("aria-selected", String(selected));
    byId(`view-${button.dataset.tab}`).hidden = !selected;
  }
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
    location.hash = "lecture-result";
    byId(`tab-${view}`).focus({ preventScroll: true });
  });
}

function renderMarkdown(target, source) {
  target.replaceChildren();
  let list = null;
  for (const line of source.split("\n")) {
    const heading = /^(#{1,6})\s+(.+)$/.exec(line.trim());
    const bullet = /^[-*+]\s+(.+)$/.exec(line.trim());
    const numbered = /^\d+[.)]\s+(.+)$/.exec(line.trim());
    const text = (heading?.[2] || bullet?.[1] || numbered?.[1] || line).trim();
    if (bullet || numbered) {
      const tag = bullet ? "UL" : "OL";
      if (list?.tagName !== tag) {
        list = element(tag.toLowerCase());
        target.append(list);
      }
      addFormattedText(list.appendChild(element("li")), text);
    } else {
      list = null;
      if (text) addFormattedText(target.appendChild(element(heading ? `h${Math.min(6, heading[1].length + 3)}` : "p")), text);
    }
  }
}

function addFormattedText(node, text) {
  for (const part of text.split(/(\*\*[^*]+\*\*|`[^`]+`)/g)) {
    if (part.startsWith("**") && part.endsWith("**") && part.length > 4) node.append(element("strong", part.slice(2, -2)));
    else if (part.startsWith("`") && part.endsWith("`") && part.length > 2) node.append(element("code", part.slice(1, -1)));
    else node.append(document.createTextNode(part));
  }
}

function renderResults(lecture) {
  const summary = lecture.summary;
  const ready = !!summary && lecture.status === "completed";
  const transcript = lecture.transcription;
  const tabList = byId("tab-transcript").parentElement;
  byId("previous-notes").hidden = !summary || ready;
  tabList.classList.toggle("transcript-only", !summary);
  for (const tab of tabs) {
    tab.hidden = tab.dataset.tab === "chat" ? !ready : !summary && tab.dataset.tab !== "transcript";
  }
  if (summary) {
    renderMarkdown(byId("summary-content"), summary.structured_markdown);
    byId("key-points").replaceChildren(...summary.key_points_json.map((point) => element("li", point)));
    renderCard();
    if (ready) renderChat();
  }
  const parts = transcript.timestamps_json || [];
  const segments = parts.map((part) => {
    const row = element("div", undefined, "segment");
    row.append(element("time", clock(part.start)), element("p", part.text));
    return row;
  });
  byId("transcript-content").replaceChildren(...(segments.length ? segments : [element("p", transcript.clean_text)]));
  byId("download-transcript").disabled = !transcript.clean_text;
  byId("download-timestamps").hidden = !parts.length;
  byId("download-vtt").hidden = !canExportVtt(parts);
  const available = !byId(`tab-${preferredTab}`).hidden;
  selectTab(available ? preferredTab : "transcript", available);
  byId("lecture-content").hidden = false;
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
}
byId("reveal-card").addEventListener("click", () => {
  const answer = byId("card-answer");
  answer.hidden = !answer.hidden;
  const reveal = byId("reveal-card");
  reveal.textContent = answer.hidden ? "Показать ответ" : "Скрыть ответ";
  reveal.setAttribute("aria-expanded", String(!answer.hidden));
});
byId("previous-card").addEventListener("click", () => { cardIndex--; renderCard(); });
byId("next-card").addEventListener("click", () => { cardIndex++; renderCard(); });

function updateChatControls() {
  const chat = chatByLecture.get(activeId);
  const busy = chat?.pending === true;
  byId("question").disabled = byId("chat-submit").disabled = busy;
  notice("chat-notice", busy ? "Тьютор готовит ответ…" : chat?.error, !!chat?.error);
}

function renderChat() {
  const log = byId("chat-log");
  const messages = chatByLecture.get(activeId)?.messages || [];
  log.replaceChildren(...messages.map(({ author, text }) => {
    const bubble = element("div", undefined, `chat-bubble ${author === "Ты" ? "user" : "tutor"}`);
    bubble.append(element("strong", author), element("p", text));
    return bubble;
  }));
  log.scrollTop = log.scrollHeight;
  updateChatControls();
}

function getChat(id) {
  if (!chatByLecture.has(id)) chatByLecture.set(id, { messages: [], question: "", pending: false, error: "" });
  return chatByLecture.get(id);
}

byId("question").addEventListener("input", (event) => {
  if (session && activeId) getChat(activeId).question = event.target.value;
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
    chat.error = error.message;
  } finally {
    chat.pending = false;
    if (session === current && id === activeId && chatByLecture.get(id) === chat) renderChat();
  }
});
