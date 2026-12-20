import { attemptId, button, icon, node } from "./study-tools.js";
import { clock, limitText } from "./lecture-tools.js";
import { sourceURL } from "./smart-tutor.js";

const endpoint = "/smart/oral";
const routeBase = "#study/smart/oral";
const primary = "button primary small";
const levels = { easy: "Лёгкий", normal: "Обычный", strict: "Строгий преподаватель" };
const waiting = { pending: "Ответ в очереди", processing: "Проверяем ответ" };

function link(text, href, style = "text-link") {
  const item = node("a", text, style);
  item.href = href;
  return item;
}

function problem(err) {
  if (err.status === 413) return "Файл слишком большой. Попробуй более короткую запись.";
  if (typeof err.detail === "string" && /[А-Яа-я]/.test(err.detail)) return err.detail;
  if (err.status === 404) return "Билет или предмет недоступен.";
  return err.message;
}

function exhausted({ quota }) {
  return quota.limit !== null && quota.used >= quota.limit;
}

function quotaNote(data) {
  const { quota, plans_enabled } = data;
  const note = node("p", "", "oral-limit");
  if (quota.limit === null) {
    note.append("Количество попыток не ограничено.");
  } else {
    const period = quota.plan === "free" ? "за всё время" : "за календарный месяц по UTC";
    const left = Math.max(0, quota.limit - quota.used);
    note.append("Осталось попыток " + left + " из " + quota.limit + " " + period + ". ");
    if (left) note.append("Попытку засчитаем только после оценки.");
    else if (plans_enabled) note.append(link("Посмотреть тарифы", "#study/billing"));
  }
  return note;
}

function catalog(root, data, subjects, { api, json }, active) {
  const intro = node("div", undefined, "extra-intro");
  const description = node("div");
  description.append(node("h2", "Устный экзамен"),
    node("p", "Выбери предмет и ответь голосом на случайный билет. ИИ задаст уточняющий вопрос, объяснит оценку и подскажет, что повторить."));
  intro.append(icon("wave"), description);
  root.append(intro);
  const setup = node("form", undefined, "extra-box");
  if (!exhausted(data)) {
    const fields = node("div", undefined, "exam-fields");
    const subject = node("select");
    subject.id = "oral-subject";
    for (const item of subjects) subject.add(new Option(item.name, item.id));
    subject.add(new Option("Без предмета", "none"));
    subject.value = subjects.find((item) => item.lecture_count)?.id || "none";
    const level = node("select");
    level.id = "oral-level";
    for (const [value, label] of Object.entries(levels)) level.add(new Option(label, value));
    level.value = "normal";
    for (const [label, input] of [["Предмет", subject], ["Сложность", level]]) {
      const field = node("label", label);
      field.append(input);
      fields.append(field);
    }
    const error = node("p", "", "notice error");
    error.setAttribute("role", "alert");
    const draw = node("button", "Получить билет", primary);
    draw.type = "submit";
    const upload = link("Загрузить лекцию", "#study/upload?subject=" + subject.value);
    const actions = node("div", undefined, "extra-actions");
    actions.append(draw, upload);
    setup.append(node("h3", "Новый билет"), fields, quotaNote(data), error, actions);
    let requestId = attemptId();
    setup.addEventListener("change", () => {
      requestId = attemptId();
      upload.href = "#study/upload?subject=" + subject.value;
      error.textContent = "";
    });
    setup.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (setup.inert) return;
      setup.inert = true;
      error.textContent = "";
      draw.textContent = "Выбираем билет…";
      try {
        const response = await api(endpoint, json({
          request_id: requestId, difficulty: level.value,
          subject_id: subject.value === "none" ? null : subject.value,
        }));
        if (active()) location.hash = routeBase + "/" + response.id;
      } catch (err) {
        error.textContent = problem(err);
      } finally {
        draw.textContent = "Получить билет";
        setup.inert = false;
      }
    });
  } else {
    setup.append(node("h3", "Нет доступных попыток"), quotaNote(data));
  }
  root.append(setup);
  if (!data.items.length) return;
  const history = node("section", undefined, "exam-collection");
  history.append(node("h2", "Мои билеты"));
  const items = node("div");
  const notice = node("p", "", "notice error");
  const seen = new Set();
  let offset = 0;
  const more = button("Показать ещё", async () => {
    more.disabled = true;
    notice.textContent = "";
    try {
      const next = await api(endpoint + "?offset=" + offset);
      if (active()) append(next);
    } catch (err) {
      notice.textContent = problem(err);
    } finally { more.disabled = false; }
  });
  function append(page) {
    for (const item of page.items) {
      offset++;
      if (seen.has(item.id)) continue;
      seen.add(item.id);
      const row = link("", routeBase + "/" + item.id, "exam-item");
      const date = new Date(item.created_at).toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short" });
      const caption = node("div");
      caption.append(node("strong", item.subject_name), node("small", levels[item.difficulty] + " · " + date));
      const status = item.grade ? item.grade + " из 5" : waiting[item.state] || "Продолжить";
      row.append(icon("wave"), caption, node("span", status, "status " + (item.grade ? "completed" : "pending")));
      items.append(row);
    }
    more.hidden = !page.more;
  }
  append(data);
  history.append(items, notice, more);
  root.append(history);
}

// Each permission request owns its own stream. Navigation while the prompt is
// open must stop even a stream the browser grants after the page was closed.
export function createVoiceCapture({ started, finished, failed },
  devices = globalThis.navigator?.mediaDevices, Recorder = globalThis.MediaRecorder) {
  let current;
  function release(run) {
    if (run === current) current = null;
    run.stream?.getTracks().forEach((track) => track.stop());
  }
  function error(run, reason) {
    if (current !== run) return;
    release(run);
    failed(reason?.name === "NotAllowedError" || reason?.name === "SecurityError"
      ? "Доступ к микрофону запрещён. Разреши доступ в браузере или загрузи аудио."
      : "Микрофон недоступен. Проверь устройство или загрузи аудио.");
  }
  async function start() {
    if (current) return;
    if (!devices?.getUserMedia || !Recorder) {
      failed("Для записи нужен браузер с доступом к микрофону по HTTPS или на localhost. Можно загрузить готовое аудио.");
      return;
    }
    const run = {};
    current = run;
    try {
      run.stream = await devices.getUserMedia({ audio: true });
      if (current !== run) return release(run);
      const mimeType = ["audio/webm;codecs=opus", "audio/ogg;codecs=opus", "audio/mp4"]
        .find((type) => Recorder.isTypeSupported?.(type));
      const recorder = new Recorder(run.stream, mimeType ? { mimeType } : {});
      run.recorder = recorder;
      const parts = [];
      recorder.ondataavailable = ({ data }) => { if (data.size) parts.push(data); };
      recorder.onerror = (event) => error(run, event.error);
      recorder.onstop = () => {
        if (current !== run) return;
        release(run);
        if (!parts.length) return failed("Запись пустая. Попробуй ещё раз.");
        const type = recorder.mimeType || parts[0].type || "audio/webm";
        const extension = type.includes("ogg") ? "ogg" : type.includes("mp4") ? "m4a" : "webm";
        finished(new File(parts, "answer." + extension, { type }));
      };
      recorder.start();
      started();
    } catch (err) { error(run, err); }
  }
  function stop() {
    const run = current;
    if (!run?.recorder || run.recorder.state === "inactive") return;
    try { run.recorder.stop(); }
    catch (err) { error(run, err); }
  }
  function dispose() {
    const run = current;
    if (!run) return;
    current = null;
    try {
      if (run.recorder?.state === "recording") run.recorder.stop();
    } catch {
      // Some browsers close the device before dispatching the recorder's stop event.
    } finally { release(run); }
  }
  return { start, stop, dispose };
}

function answerForm(container, exam, send, refresh, draft) {
  const form = node("section", undefined, "extra-box oral-form");
  const actions = node("div", undefined, "extra-actions");
  const record = button("Записать ответ", toggle, primary);
  const input = node("input");
  Object.assign(input, { type: "file", id: "oral-file", accept: ".mp3,.wav,.m4a,.mp4,.ogg,.webm", hidden: true });
  const choose = button("Загрузить аудио", () => input.click());
  input.addEventListener("change", () => {
    if (input.files.length) preview(input.files[0]);
    input.value = "";
  });
  const error = node("p", exam.error_message || "", "notice error");
  error.setAttribute("role", "alert");
  const status = node("span", "", "oral-clock");
  const listen = node("div", undefined, "oral-listen");
  const submit = button("Отправить ответ", () => post(file), primary);
  const audio = node("audio");
  audio.controls = true;
  audio.setAttribute("aria-label", "Прослушать ответ");
  const name = node("small");
  listen.append(name, audio, submit);
  listen.hidden = true;
  actions.append(record, choose, input, status);
  const limits = limitText({ max_audio_seconds: exam.max_seconds, max_upload_bytes: exam.max_bytes });
  const saved = exam.followup ? exam.second_answer : exam.answer;
  form.append(node("h3", "Твой ответ"), error);
  if (saved) {
    form.append(node("small", "Сохранённая расшифровка"), node("p", saved),
      button("Повторить проверку", () => post(null), primary));
  }
  form.append(actions, node("p", "От 0,5 с. " + limits + " MP3, WAV, M4A, MP4, OGG или WebM.", "oral-limit"),
    listen, node("small", "Отправляй только свой ответ без личных данных. ИИ получит текст ответа и фрагменты лекции. В истории останется расшифровка."));
  container.append(form);

  let file, url, countdown, autoStop, mode = "idle";
  function reset() {
    clearInterval(countdown);
    clearTimeout(autoStop);
    record.textContent = file ? "Перезаписать" : "Записать ответ";
    record.disabled = false;
    record.classList.remove("oral-recording");
    status.textContent = "";
    choose.disabled = false;
    listen.hidden = !file;
    for (const control of form.querySelectorAll("button")) control.disabled = false;
    mode = "idle";
  }
  function preview(value) {
    if (mode !== "idle" || form.inert) return;
    const supported = input.accept.split(",").some(ext => value.name.toLowerCase().endsWith(ext));
    if (!supported || !value.size || value.size > exam.max_bytes) {
      const problem = supported ? "Проверь размер файла. " + limits : "Выбери MP3, WAV, M4A, MP4, OGG или WebM.";
      error.textContent = problem + (file ? " Предыдущий ответ по-прежнему можно отправить." : "");
      return;
    }
    const next = URL.createObjectURL(value);
    error.textContent = "";
    audio.pause();
    if (url) URL.revokeObjectURL(url);
    file = value;
    url = next;
    name.textContent = file.name;
    audio.src = url;
    record.textContent = "Перезаписать";
    listen.hidden = false;
  }
  const capture = createVoiceCapture({
    started() {
      mode = "recording";
      record.textContent = "Остановить запись";
      record.classList.add("oral-recording");
      const beginning = Date.now();
      function tick() {
        status.textContent = clock((Date.now() - beginning) / 1000) + " / " + clock(exam.max_seconds);
      }
      tick();
      countdown = setInterval(tick, 500);
      autoStop = setTimeout(() => capture.stop(), exam.max_seconds * 1000 - 350);
    },
    finished(value) { reset(); preview(value); },
    failed(message) { reset(); error.textContent = message; },
  });
  function toggle() {
    if (mode === "closed" || form.inert) return;
    if (mode === "recording") {
      record.disabled = true;
      capture.stop();
    } else if (mode === "pending") {
      capture.dispose();
      reset();
    } else {
      mode = "pending";
      error.textContent = "";
      record.textContent = "Отменить запрос";
      for (const control of form.querySelectorAll("button")) control.disabled = control !== record;
      audio.pause();
      listen.hidden = true;
      void capture.start();
    }
  }
  async function post(blob) {
    if (form.inert || mode !== "idle") return;
    form.inert = true;
    error.textContent = "";
    audio.pause();
    status.textContent = "Отправляем…";
    try {
      await send(blob);
    } catch (err) {
      if (mode === "closed") return;
      status.textContent = "";
      error.textContent = problem(err);
      if ([403, 409].includes(err.status)) error.append(" ", button("Обновить билет", refresh, "text-link"));
      form.inert = false;
    }
  }
  function close() {
    if (mode === "closed") return;
    mode = "closed";
    window.removeEventListener("pagehide", close);
    clearInterval(countdown);
    clearTimeout(autoStop);
    capture.dispose();
    audio.pause();
    if (url) URL.revokeObjectURL(url);
    const pending = file && { file, state: exam.state };
    file = url = null;
    return pending;
  }
  window.addEventListener("pagehide", close);
  if (draft && draft.state === exam.state) preview(draft.file);
  return close;
}

function review(root, exam) {
  const { feedback } = exam;
  const report = node("section", undefined, "extra-box oral-report");
  const headline = node("div", undefined, "extra-row");
  headline.append(node("h2", "Учебная оценка"), node("strong", feedback.grade + " из 5", "oral-grade"));
  report.append(headline, node("p", feedback.explanation),
    node("h3", "Что раскрыто"), node("p", feedback.covered),
    node("h3", "Что упущено"), node("p", feedback.missed));
  if (exam.moments.length) {
    report.append(node("h3", "Что повторить"), node("p", exam.title));
    for (const moment of exam.moments) {
      const { start, offset, text } = moment;
      const source = start != null || offset != null;
      const path = source
        ? sourceURL({ lecture_id: exam.lecture_id, start, offset, quote: text })
        : "#study/lecture/" + exam.lecture_id + "/summary";
      const label = start != null ? clock(start) : source ? "Текст источника" : "Конспект";
      const item = link("", path, "oral-moment");
      item.append(node("strong", label), node("span", text));
      report.append(item);
      if (!source) report.append(node("small", "В этой лекции нет точных таймкодов."));
    }
  } else {
    report.append(node("small", "Лекция изменилась. Ссылки на прежнюю версию недоступны."));
  }
  const actions = node("div", undefined, "extra-actions");
  if (!exhausted(exam)) actions.append(link("Новый билет", routeBase, primary));
  actions.append(quotaNote(exam));
  report.append(actions);
  root.append(report);
}

export function showOral(root, options) {
  const { api, route } = options;
  let closed = false, timer, dispose;
  const active = () => !closed;
  const body = node("div");
  const status = node("p", "Загружаем…", "notice");
  status.setAttribute("role", "status");
  root.replaceChildren(...(route.id ? [link("← Мои билеты", routeBase)] : []), body, status);
  async function load() {
    if (!active() || body.inert) return;
    clearTimeout(timer);
    body.inert = true;
    status.classList.remove("error");
    status.textContent = body.childElementCount ? "" : "Загружаем…";
    try {
      if (!route.id) {
        const data = await api(endpoint);
        const subjects = exhausted(data) ? [] : await api("/subjects");
        if (!active()) return;
        body.replaceChildren();
        catalog(body, data, subjects, options, active);
        status.textContent = "";
        return;
      }
      const path = endpoint + "/" + route.id;
      const exam = await api(path);
      if (!active()) return;
      // A 409 may mean an unrelated ticket is busy. Keep the local answer
      // through failed refreshes, and restore it only for the same question.
      const draft = dispose?.();
      dispose = null;
      status.textContent = "";
      const heading = node("div", undefined, "extra-row exam-heading");
      heading.append(node("h2", exam.subject_name), node("span", levels[exam.difficulty]));
      body.replaceChildren(heading);
      if (exam.feedback) review(body, exam);
      const ticket = node("div", undefined, "exam-card");
      ticket.append(node("span", "Билет · 1 из 2"), node("h3", exam.ticket));
      if (exam.followup) {
        ticket.append(node("small", "Твой ответ"), node("p", exam.answer),
          node("span", "Уточняющий вопрос · 2 из 2"), node("h3", exam.followup));
      }
      if (exam.feedback) ticket.append(node("small", "Твой ответ"), node("p", exam.second_answer));
      body.append(ticket);
      if (exam.feedback) return;
      if (waiting[exam.state]) {
        status.textContent = waiting[exam.state] + "… Можно вернуться позже.";
        timer = setTimeout(load, 1800);
        return;
      }
      if (!exam.current) {
        body.append(node("p", "Материалы лекции изменились. Возьми новый билет."),
          link("Новый билет", routeBase, primary));
        return;
      }
      if (exhausted(exam)) {
        body.append(quotaNote(exam));
        return;
      }
      dispose = answerForm(body, exam, async (file) => {
        const step = exam.followup ? 2 : 1;
        if (file) {
          const form = new FormData();
          form.append("file", file);
          await api(path + "/answer/" + step, { method: "POST", body: form });
        } else {
          await api(path + "/retry/" + step, { method: "POST" });
        }
        if (active()) await load();
      }, load, draft);
    } catch (err) {
      if (!active()) return;
      status.classList.add("error");
      status.replaceChildren(problem(err) + " ", button("Повторить", load, "text-link"));
    } finally {
      body.inert = false;
    }
  }
  void load();
  return () => {
    closed = true;
    clearTimeout(timer);
    dispose?.();
  };
}
