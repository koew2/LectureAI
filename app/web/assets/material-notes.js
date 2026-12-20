import { button, icon, node } from "./study-tools.js";
import { languageName } from "./lecture-tools.js";
import { focusRow, noteBlocks, renderNotes, styleSelection } from "./material-notes-format.js";
import { showTopicMap, topicMap } from "./material-notes-map.js";
import { createSpeech } from "./material-notes-speech.js";

const languages = ["en", "ru", "de", "fr", "es", "it", "pt", "zh", "ja", "ko", "tr", "ar", "uk", "kk"];
const draftPrefix = (userId) => "lectureai:notes:" + userId + ":";
const volatileDrafts = new Map();

// Keep unsent changes scoped to this account and tab. A blocked or full storage
// must not discard the editor on a route change while the page is still open.
export function clearNotesDrafts(userId) {
  const prefix = draftPrefix(userId);
  for (const key of volatileDrafts.keys()) if (key.startsWith(prefix)) volatileDrafts.delete(key);
  try {
    for (const key of Object.keys(sessionStorage)) {
      if (key.startsWith(prefix)) sessionStorage.removeItem(key);
    }
  } catch { /* Browser storage is disabled. */ }
}

function readDraft(key) {
  if (volatileDrafts.has(key)) return volatileDrafts.get(key);
  try {
    const draft = JSON.parse(sessionStorage.getItem(key));
    if (typeof draft?.text === "string" && draft.version != null) return draft;
  } catch { /* Do not replace saved notes with an unreadable draft. */ }
  return null;
}

function writeDraft(key, draft) {
  try {
    if (draft) sessionStorage.setItem(key, JSON.stringify(draft));
    else sessionStorage.removeItem(key);
    volatileDrafts.delete(key);
    return true;
  } catch {
    if (draft) volatileDrafts.set(key, draft);
    else volatileDrafts.delete(key);
    return false;
  }
}

function buildEditor({ root, lecture, key, submit, close, signal }) {
  const editor = node("div", undefined, "note-editor");
  editor.hidden = true;
  const tools = node("div", undefined, "note-format");
  const input = node("textarea");
  input.setAttribute("aria-label", "Текст конспекта");
  input.autocomplete = "off";
  input.dir = "auto";
  const hint = node("small");
  const actions = node("div", undefined, "note-actions");
  const preview = node("div", undefined, "note-copy");
  preview.hidden = true;
  const compare = node("details");
  const latest = node("div", undefined, "note-copy");
  compare.append(node("summary", "Конспект изменился. Сравни черновик с сохранённой версией"), latest);
  const save = button("Сохранить", () => submit(input.value, !compare.hidden), "button primary small");
  const cancel = button("Отменить", () => {
    if (input.value !== lecture.notes.text && !confirm("Отменить правки и убрать черновик?")) return;
    writeDraft(key, null);
    close();
  }, "text-link");
  const toggle = button("Предпросмотр", () => {
    if (preview.hidden) renderNotes(preview, noteBlocks(input.value));
    preview.hidden = !preview.hidden;
    tools.hidden = input.hidden = !preview.hidden;
    toggle.textContent = preview.hidden ? "Предпросмотр" : "Продолжить правки";
    if (preview.hidden) input.focus();
  }, "text-link");

  function changed() {
    const text = input.value;
    const draft = text === lecture.notes.text ? null : { text, version: base };
    const stored = writeDraft(key, draft);
    const tooLong = text.length > 100000 && Array.from(text).length > 100000;
    save.disabled = tooLong || !text.trim() || !draft;
    hint.textContent = tooLong ? "Сократи конспект до 100 000 знаков."
      : !stored ? "Черновик доступен до перезагрузки. Сохрани изменения перед выходом."
      : draft ? "Черновик доступен в этой вкладке до выхода из аккаунта или закрытия вкладки."
      : "Выдели текст или поставь курсор на строку, затем выбери оформление.";
  }
  function apply(marker) {
    if (input.readOnly) return;
    const change = styleSelection(input.value, input.selectionStart, input.selectionEnd, marker);
    input.setRangeText(change.added, change.start, change.end);
    input.focus();
    input.setSelectionRange(change.from, change.to);
    changed();
  }
  for (const [label, marker] of [
    ["Заголовок", "#"], ["Подзаголовок", "##"], ["Список", "-"],
    ["Нумерация", "1."], ["Жирный", "**"], ["Маркер", "=="],
  ]) {
    const tool = button(label, () => apply(marker), "note-tool");
    if (marker === "==") tool.classList.add("note-marker");
    if (marker === "**") tool.classList.add("note-bold");
    tools.append(tool);
  }
  input.addEventListener("input", changed);
  input.addEventListener("keydown", (event) => {
    if (!event.ctrlKey && !event.metaKey) return;
    if (event.code === "KeyS" || event.code === "KeyB") event.preventDefault();
    if (event.code === "KeyS") save.click();
    if (event.code === "KeyB") apply("**");
  });
  window.addEventListener("beforeunload", (event) => {
    if (!volatileDrafts.has(key)) return;
    event.preventDefault();
    event.returnValue = true;
  }, { signal });
  actions.append(save, toggle, cancel);
  editor.append(compare, tools, input, preview, hint, actions);
  root.append(editor);
  let base;
  return {
    show(draft) {
      base = draft?.version ?? lecture.notes.version;
      compare.hidden = base === lecture.notes.version;
      if (!compare.hidden) renderNotes(latest, noteBlocks(lecture.notes.text));
      preview.hidden = true;
      toggle.textContent = "Предпросмотр";
      editor.hidden = input.hidden = tools.hidden = false;
      input.value = draft?.text ?? lecture.notes.text;
      changed();
      input.setSelectionRange(0, 0);
      input.scrollTop = 0;
      input.focus();
    },
    hide() { editor.hidden = true; },
    busy(value) {
      input.readOnly = save.disabled = cancel.disabled = toggle.disabled = value;
      for (const tool of tools.children) tool.disabled = value;
      save.textContent = value ? "Сохраняем…" : "Сохранить";
    },
  };
}

export function mountNotes({ root, lecture, userId, features, save, translate, onError }) {
  const lifetime = new AbortController();
  const { signal } = lifetime;
  const key = draftPrefix(userId) + lecture.id;
  const tools = node("div", undefined, "note-tools");
  const notice = node("div", undefined, "note-message");
  notice.setAttribute("role", "status");
  const versions = node("div", undefined, "note-versions");
  const exportHelp = node("small", "В файлы PDF, Word и TXT попадает сохранённый конспект.", "note-export-help");
  const translation = node("div", undefined, "note-translation");
  const speechPanel = node("div", undefined, "note-speech");
  const copy = node("div", undefined, "note-copy");
  const resume = button("Открыть черновик", () => edit.click(), "text-link");
  resume.hidden = !readDraft(key);
  translation.hidden = speechPanel.hidden = true;
  const edit = button("Править", () => {
    speech.reset();
    message("");
    versions.hidden = translation.hidden = copy.hidden = tools.hidden = resume.hidden = true;
    editor.show(readDraft(key));
  }, "note-tool");
  edit.prepend(icon("edit"));
  const listen = button("Слушать", () => {
    message("");
    if (features.speech) speech.toggle();
    else upgrade("Озвучивание", "Pro");
  }, "note-tool");
  const translateToggle = button("Перевод", () => {
    message("");
    if (!features.translate) return upgrade("Перевод", "Student и Pro");
    translation.hidden = !translation.hidden;
    translateToggle.setAttribute("aria-expanded", String(!translation.hidden));
    if (!translation.hidden) language.focus();
  }, "note-tool");
  const map = button("Карта", () => {
    message("");
    if (!features.maps) return upgrade("Интеллект-карта", "Student и Pro");
    const revised = version === "saved" && lecture.notes.edited;
    const points = version === "translation" || revised ? [] : lecture.summary.key_points_json;
    showTopicMap(root, topicMap(blocks, lecture.filename, points), ({ point, index }) => {
      clearFocus();
      focused = point == null ? rowAt(index) : document.getElementById("key-points")?.children[point];
      focusRow(focused);
    });
  }, "note-tool");
  map.title = "Интеллект-карта";
  const language = node("select");
  language.setAttribute("aria-label", "Язык перевода");
  language.append(...languages.map((code) => new Option(languageName(code), code)));
  const originalLanguage = lecture.detected_language ||
    (lecture.language && lecture.language !== "auto" ? lecture.language : "") ||
    (/[а-яё]/i.test(lecture.notes.text) ? "ru" : "en");
  language.value = originalLanguage === "en" ? "ru" : "en";
  const send = button("Перевести", translateNotes, "button primary small");
  translation.append(language, send);
  tools.append(edit, listen, translateToggle, map);
  root.replaceChildren(tools, resume, translation, versions, exportHelp, speechPanel, notice, copy);
  const editor = buildEditor({ root, lecture, key, submit, close: () => show("saved"), signal });
  const speech = createSpeech(listen, speechPanel, () => ({ blocks, rowAt, language: copy.lang }), signal);
  let blocks;
  let rows;
  let version;
  let translated;
  let focused;

  function message(text, error = false) {
    notice.textContent = text;
    notice.classList.toggle("error", error);
    if (error) onError?.(text);
  }
  function upgrade(feature, plan) {
    const link = node("a", "Открыть тарифы", "text-link");
    link.href = "#study/billing";
    notice.append(feature + " входит в " + plan + ". ", link);
  }
  function clearFocus() {
    focused?.classList.remove("note-target");
    focused?.querySelectorAll(".note-hit").forEach((mark) => mark.replaceWith(mark.textContent));
    focused = undefined;
  }
  function rowAt(index) {
    // The player binds its audio cues to the separate list of key points.
    // That list is filled just after mountNotes, so resolve its rows on demand.
    return index < rows.length ? rows[index] : document.getElementById("key-points")?.children[index - rows.length];
  }
  function show(view) {
    speech.reset();
    message("");
    root.querySelector(".note-map")?.close();
    editor.hide();
    clearFocus();
    version = view;
    tools.hidden = copy.hidden = false;
    translation.hidden = true;
    translateToggle.setAttribute("aria-expanded", "false");
    const { notes } = lecture;
    const options = [["saved", translated ? "Оригинал" : "Мои правки"]];
    if (notes.edited && notes.original !== notes.text) options.push(["generated", "Версия ИИ"]);
    if (translated) options.push(["translation", languageName(translated.language)]);
    versions.replaceChildren(...options.map(([id, name]) => {
      const choice = button(name, () => show(id), "note-tool");
      choice.setAttribute("aria-pressed", String(id === view));
      return choice;
    }));
    versions.hidden = options.length === 1;
    exportHelp.hidden = view === "saved";
    edit.hidden = view !== "saved";
    translateToggle.hidden = view === "generated";
    copy.lang = view === "translation" ? translated.language : originalLanguage;
    const text = view === "translation" ? translated.text : view === "generated" ? notes.original : notes.text;
    blocks = noteBlocks(text);
    // The legacy recovery path appended these exact bullets to a heading-only
    // response. Read and search them once, and keep the player's list visible.
    const points = lecture.summary.key_points_json;
    const repeated = view !== "translation" && text === notes.original && points.length &&
      root.parentElement?.querySelector("#key-points") && points.every((point) => !point.includes("\n")) &&
      text.endsWith("\n\n" + points.map((point) => "- " + point).join("\n"));
    rows = renderNotes(copy, repeated ? blocks.slice(0, -points.length) : blocks);
  }
  async function submit(text, stale) {
    if (stale && !confirm("Заменить текущую версию конспекта текстом черновика?")) return;
    editor.busy(true);
    message("");
    try {
      const saved = await save({ text, version: lecture.notes.version });
      if (readDraft(key)?.text === text) writeDraft(key, null);
      if (signal.aborted) return;
      lecture.notes = saved;
      translated = undefined;
      show("saved");
      message("Изменения сохранены");
    } catch (error) {
      if (!signal.aborted) message(error.status === 409
        ? "Конспект изменился в другой вкладке. Обнови страницу и сравни черновик с новой версией."
        : error.message || "Не удалось сохранить конспект. Попробуй снова.", true);
    } finally { editor.busy(false); }
  }
  async function translateNotes() {
    if (translated?.language === language.value) return show("translation");
    message("");
    edit.disabled = send.disabled = language.disabled = true;
    send.textContent = "Переводим…";
    try {
      const text = await translate({ language: language.value, version: lecture.notes.version });
      if (signal.aborted) return;
      translated = { language: language.value, text };
      show("translation");
    } catch (error) {
      if (!signal.aborted) message(typeof error.detail === "string" && /[а-яё]/i.test(error.detail)
        ? error.detail : error.message || "Не удалось перевести конспект. Попробуй снова.", true);
    } finally {
      edit.disabled = send.disabled = language.disabled = false;
      send.textContent = "Перевести";
    }
  }
  show("saved");
  return {
    destroy() {
      lifetime.abort();
      clearFocus();
      root.querySelector(".note-map")?.close();
      root.replaceChildren();
    },
    focusMatch(query) {
      if (!query?.trim()) return false;
      if (version !== "saved") show("saved");
      clearFocus();
      const term = query.trim().toLowerCase();
      const match = blocks.findIndex((part) => part.text.toLowerCase().includes(term) ||
        part.raw.toLowerCase().includes(term));
      focused = rowAt(match);
      return focusRow(focused, query.trim());
    },
  };
}
