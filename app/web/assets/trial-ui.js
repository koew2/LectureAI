import { clock } from "./lecture-tools.js";

const key = "lectureai-trial";
const byId = (id) => document.getElementById(id);
const limit = 300;

// The id alone gives no access. Keep the token in the HttpOnly cookie and the file in memory.
export function readTrials() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(key) || "[]");
    return new Map(saved.filter(([id, date]) =>
      /^[0-9a-f-]{36}$/.test(id) && Number.isFinite(date) && Date.now() - date < 86400000));
  } catch { return new Map(); }
}

export function storeTrials(trials) {
  try {
    if (trials.size) sessionStorage.setItem(key, JSON.stringify([...trials]));
    else sessionStorage.removeItem(key);
  } catch { /* The current page still works without storage. */ }
}

export function showOtherTrials(trials, activeId, open) {
  const panel = byId("pending-trial");
  const list = byId("other-trials");
  list.replaceChildren();
  for (const [id, timestamp] of trials) {
    if (activeId === id) continue;
    const link = document.createElement("button");
    link.type = "button";
    link.className = "button outline small";
    link.textContent = "Проба в " + new Date(timestamp).toLocaleTimeString("ru-RU");
    link.addEventListener("click", () => open(id));
    list.append(link);
  }
  panel.hidden = !list.childElementCount;
}

export function setUploadMode(signedIn) {
  byId("guest-panel").hidden = signedIn;
  byId("library-panel").hidden = !signedIn;
  byId("workspace-title").textContent = signedIn ? "Мои лекции" : "Попробуй на своей записи";
  byId("start-lecture").querySelector("span").textContent = signedIn ? "Загрузить лекцию" : "Попробовать бесплатно";
  byId("audio-formats").querySelector("span").textContent = signedIn
    ? "MP3, WAV, M4A или OGG" : "Первые 5 минут без регистрации и карты";
  byId("submit-upload").textContent = signedIn ? "Начать обработку" : "Обработать бесплатно";
  byId("preview-range").hidden = true;
}

export function previewText(duration, clip = Math.min(duration, limit)) {
  const total = clock(Math.round(duration));
  return duration > limit
    ? "Первые " + clock(Math.round(clip)) + " из " + total
    : "Вся запись · " + total;
}

let probe;
export function showFileDuration(file) {
  if (probe) probe();
  byId("preview-range").hidden = true;
  if (!file) return;
  const audio = new Audio();
  const url = URL.createObjectURL(file);
  probe = () => {
    audio.onloadedmetadata = audio.onerror = null;
    audio.removeAttribute("src");
    URL.revokeObjectURL(url);
    probe = null;
  };
  audio.preload = "metadata";
  audio.onloadedmetadata = () => {
    const duration = audio.duration;
    if (Number.isFinite(duration) && duration > 0) {
      byId("preview-caption").textContent = previewText(duration);
      byId("preview-bar").max = duration;
      byId("preview-bar").value = Math.min(duration, limit);
      byId("preview-range").hidden = false;
    }
    probe();
  };
  audio.onerror = probe;
  audio.src = url;
}

export function showTrialActions(lecture, signedIn) {
  const temporary = !!lecture.trial_expires_at;
  const long = lecture.original_duration > limit;
  const ready = lecture.status === "completed";
  const canSave = temporary && ready;
  byId("trial-actions").hidden = !temporary && !long;
  byId("save-trial").hidden = !canSave;
  byId("save-trial").textContent = signedIn ? "Сохранить в библиотеке" : "Зарегистрироваться и сохранить";
  byId("login-trial").hidden = signedIn || !canSave;
  byId("full-recording").hidden = !long || !ready;
  const copy = [];
  if (lecture.original_duration) copy.push(previewText(lecture.original_duration, lecture.duration) + ".");
  if (temporary) {
    const until = new Date(lecture.trial_expires_at).toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short" });
    copy.push("Проба доступна до " + until + ".");
    if (ready && !signedIn && !long) copy.push("Войди, чтобы сохранить результат в библиотеке.");
  }
  if (long && ready) copy.push(signedIn ? "Полную запись можно обработать отдельно." : "После входа можно сохранить пробу или обработать запись целиком.");
  byId("trial-info").textContent = copy.join(" ");
}
