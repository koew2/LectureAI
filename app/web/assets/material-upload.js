import { createRecorder } from "./material-recorder.js";
import { limitText } from "./lecture-tools.js";
import { sendPhoto } from "./material-moments.js";

const el = (id) => document.getElementById(id);
const types = {
  audio: [".mp3,.wav,.m4a,.ogg,audio/ogg", "аудиофайл", "MP3, WAV, M4A или OGG. Можно перетащить файл сюда."],
  document: [".pdf,.docx,.pptx,.txt", "документ", "PDF с текстом, Word, PowerPoint или TXT. До 300 страниц PDF или слайдов."],
  photo: [".jpg,.jpeg,.png,.webp", "фотографию", "JPEG, PNG или WebP. Лучше всего читается чёткий печатный текст на русском и английском."],
};

// Trust the server for ownership, quote expiry and current state. A quote may have
// become a lecture in another tab while the user was offline.
async function acceptedRecording(api, receipt, current) {
  try {
    const { id, status } = await api("/lectures/" + receipt.id);
    return { id, status };
  } catch (error) {
    if (error.status !== 404) throw error;
  }
  if (!receipt.quote || !current()) return null;
  let account;
  try {
    account = await api("/billing/account");
  } catch (error) {
    if (error.status === 404) return null;
    throw error;
  }
  if (account.payments.some(item => item.quote_id === receipt.id && item.status === "pending")) {
    throw new Error("Запись ожидает оплаты. Продолжи в разделе «Тариф и баланс».");
  }
  return account.quotes.find(quote => quote.id === receipt.id);
}

export async function sendRecording({ api, data, feedback, current }, draft) {
  let result;
  if (draft.receipt) {
    result = await acceptedRecording(api, draft.receipt, current);
    if (!current()) return;
    if (result && draft.receipt.photosSent) {
      if (result.minutes == null) await draft.clear();
      return result;
    }
    if (!result) await draft.remember(null);
  }
  if (!result && current()) {
    const headers = draft.request ? { "X-Recording-Id": draft.request } : {};
    result = await api("/lectures/upload", { method: "POST", body: data, headers });
    // Persist the receipt *before* posting the first photo. Restoring a WAV creates
    // a new File object, so neither its reference nor its timestamp can identify it.
    await draft.remember(result);
  }
  for (const [i, photo] of draft.photos.entries()) {
    if (!current()) return;
    feedback("Сохраняем фото " + (i + 1) + " из " + draft.photos.length + "…");
    try {
      await sendPhoto(api, result.id, photo);
    } catch (error) {
      if (!current()) return;
      if (error.status === 404 ||
          (error.status === 409 && error.detail === "Время подтверждения истекло. Загрузи запись снова.")) {
        await draft.remember(null);
        throw new Error("Запись на сервере больше недоступна. Повтори отправку записи и снимков.");
      }
      const message = typeof error.detail === "string" && /[а-я]/i.test(error.detail)
        ? error.detail : "Проверь фото и подключение.";
      throw new Error("Аудио принято. Не удалось сохранить фото " + (i + 1) + ". " + message +
        " Повтори отправку снимков.");
    }
  }
  if (!current()) return;
  // A quote can expire without ever becoming a lecture. Keep the local original
  // and its photos until the server confirms the lecture exists.
  if (result.minutes != null) await draft.remember(result, true);
  else await draft.clear();
  return result;
}

export function createMaterialUpload({ api, options, feedback, metered }) {
  const tabs = el("material-types");
  const input = el("audio-file");
  const info = el("material-info");
  const submit = el("submit-upload");
  const choices = [...tabs.querySelectorAll("button")];
  const initial = { hint: el("audio-hint").textContent, accept: input.accept };
  let mode = "audio";
  let owner;
  let revision = 0;
  let recorded;
  let busy = false;
  let accountRevision = 0;
  const recorder = createRecorder({
    root: el("material-recorder"),
    async hasLecture(id) {
      try {
        const signal = AbortSignal.timeout?.(5000);
        return (await api("/lectures/" + id, { signal })).id === id;
      } catch {
        // The quote may be pending or expired, or the server may be offline.
        return false;
      }
    },
    onReady(file) { recorded = file; submit.disabled = busy; },
    onClear() { recorded = null; submit.disabled = mode === "recorder" || busy; },
    onError(message) { feedback(message, true); },
  });

  function select(kind) {
    recorder.close();
    if (kind !== mode || kind === "recorder") input.value = "";
    recorded = null;
    mode = kind;
    const recording = mode === "recorder";
    const text = mode === "document" || mode === "photo";
    for (const tab of choices) tab.setAttribute("aria-pressed", String(tab.dataset.kind === mode));
    el("drop-zone").hidden = recording;
    input.required = !recording;
    el("upload-language").hidden = el("upload-form").querySelector("label[for=upload-language]").hidden = text;
    const [accept, label, hint] = types[mode] || types.audio;
    input.accept = owner ? accept : initial.accept;
    el("drop-zone").querySelector("label span").textContent = "Выбрать " + label;
    el("audio-hint").textContent = owner ? hint : initial.hint;
    submit.disabled = busy || recording;
    if (owner) submit.textContent = text ? "Создать конспект" : metered() ? "Рассчитать стоимость" : "Начать обработку";
    info.hidden = true;
    feedback("");
    const config = options();
    if (config) el("upload-limits").textContent = text
      ? "До " + Math.min(mode === "photo" ? 12 : 20, config.max_upload_bytes / 1048576) + " МиБ."
      : limitText(config);
  }

  function rememberSelection(name, value) {
    // A hashchange would reopen the screen and interrupt an active recording.
    const [path, query] = location.hash.split("?");
    if (!owner || path !== "#study/upload") return;
    const params = new URLSearchParams(query);
    if (value) params.set(name, value);
    else params.delete(name);
    const hash = path + (params.size ? "?" + params : "");
    if (location.hash !== hash) history.replaceState(history.state, "", hash);
  }

  el("upload-subject").addEventListener("change", event => {
    rememberSelection("subject", event.currentTarget.value);
  });

  async function change(kind, manual = false) {
    if (busy || !owner) return;
    if (manual) rememberSelection("source", kind === "audio" ? "" : kind);
    const turn = ++revision;
    select(kind);
    if (kind === "audio") return;
    submit.disabled = true;
    feedback("Проверяем доступ…");
    try {
      const [features, config] = await Promise.all([api("/materials/access"), options() || api("/lecture-options")]);
      if (turn !== revision) return;
      feedback("");
      const blocked = kind === "photo" && !features.photos;
      const limit = kind === "document" && features.documents_left != null;
      const noSlots = limit && features.documents_left === 0;
      info.hidden = !(blocked || limit || (kind === "recorder" && !features.photos));
      info.querySelector("span").textContent = limit
        ? "На Free до конца месяца осталось документов — " + features.documents_left + " из 3."
        : "Фото и привязка снимков к записи доступны с тарифа Student.";
      info.querySelector("a").hidden = limit && !noSlots;
      if (blocked || noSlots) { el("drop-zone").hidden = true; input.required = false; return; }
      if (kind === "recorder") {
        await recorder.open({
          userId: owner, maxSeconds: config.max_audio_seconds, maxBytes: config.max_upload_bytes,
          photosEnabled: features.photos, maxPhotoBytes: Math.min(config.max_upload_bytes, 12 * 1048576),
        });
      } else submit.disabled = false;
    } catch (error) {
      if (turn === revision) feedback("Не удалось открыть инструмент. Выбери его ещё раз.", true);
    }
  }

  for (const tab of choices) tab.addEventListener("click", () => {
    if (mode !== tab.dataset.kind || (submit.disabled && !recorder.hasDraft &&
        !el("material-recorder").querySelector('[data-phase="recording"],[data-phase="waiting"]'))) {
      void change(tab.dataset.kind, true);
    }
  });

  return {
    page(userId, visible, source) {
      if (userId !== owner) accountRevision++;
      owner = userId;
      revision++;
      tabs.hidden = !owner;
      if (owner && visible && source) {
        void change(source);
        return;
      }
      if (!owner || !visible || mode !== "audio") select("audio");
    },
    get file() { return mode === "recorder" ? recorded : input.files[0]; },
    get material() { return ["document", "photo"].includes(mode); },
    validate(file) {
      if (mode === "recorder" && !file) return "Сначала останови запись.";
      const kind = mode === "recorder" ? "audio" : mode;
      const [accept] = types[kind];
      if (!file?.size || !accept.split(",").includes("." + file.name.split(".").pop().toLowerCase())) {
        return "Выбери непустой файл. Подойдут форматы " + accept.split(",").filter(s => s.startsWith(".")).join(", ") + ".";
      }
      const max = Math.min(options()?.max_upload_bytes ?? Infinity,
        kind === "photo" ? 12 * 1048576 : kind === "document" ? 20 * 1048576 : Infinity);
      if (file.size > max) return "Файл слишком большой. " + el("upload-limits").textContent;
      return "";
    },
    busy(flag) {
      busy = flag;
      for (const tab of choices) tab.disabled = flag;
      recorder.setBusy(flag);
      if (!flag) submit.disabled = mode === "recorder" && !recorded;
    },
    async send(data) {
      if (mode === "recorder") {
        const account = accountRevision;
        const current = () => account === accountRevision;
        return recorder.submit(draft => sendRecording({ api, data, feedback, current }, draft));
      }
      return api(this.material ? "/materials/upload" : "/lectures/upload", { method: "POST", body: data });
    },
  };
}
