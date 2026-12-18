import { button, icon, lectureCount, node } from "./study-tools.js";

const el = (id) => document.getElementById(id);

function fill(select, subjects, chosen, filter = false) {
  const options = [new Option("Без предмета", filter ? "none" : "")];
  if (filter) options.unshift(new Option("Все предметы", ""));
  select.replaceChildren(...options, ...subjects.map(({ id, name }) => new Option(name, id)));
  if (chosen) select.value = chosen;
  if (select.selectedIndex < 0) select.selectedIndex = 0;
}

export function subjectManager(api, json, refresh) {
  const dialog = el("subject-dialog");
  const input = el("subject-name");
  const select = el("move-to");
  const submit = el("subject-submit");
  const message = el("subject-notice");
  const upload = el("upload-subject");
  const current = el("lecture-subject");
  let subjects = [];
  let active;
  let operation;

  function clear() {
    operation = active = null;
    subjects = [];
    if (dialog.open) dialog.close();
    el("move-name").textContent = input.value = message.textContent = "";
    current.querySelector("span").textContent = "";
    current.hidden = true;
    el("subject-list").replaceChildren();
    select.replaceChildren();
    fill(upload, []);
    fill(el("subject-filter"), [], "", true);
  }

  function name(id) {
    return id ? subjects.find((s) => s.id === id)?.name || "Предмет" : "Без предмета";
  }

  function showLecture(lecture) {
    active = lecture;
    current.hidden = !lecture;
    current.querySelector("span").textContent = lecture ? name(lecture.subject_id) : "";
    current.title = "Перенести в другой предмет";
  }

  function edit(task = {}) {
    operation = task;
    const move = task.move;
    const rename = task.rename;
    el("subject-dialog-title").textContent = move ? "Перенести лекцию" : rename ? "Переименовать предмет" : "Новый предмет";
    submit.textContent = move ? "Перенести" : rename ? "Сохранить" : "Создать";
    input.value = rename?.name || "";
    input.hidden = input.disabled = input.labels[0].hidden = !!move;
    select.hidden = select.disabled = select.labels[0].hidden = !move;
    el("move-name").hidden = el("create-on-move").hidden = !move;
    el("move-name").textContent = move ? move.filename || "Лекция" : "";
    submit.disabled = el("create-on-move").disabled = false;
    message.hidden = true;
    if (move) fill(select, subjects, task.destination || move.subject_id);
    if (!dialog.open) dialog.showModal();
    if (move) select.focus();
    else { input.focus(); input.select(); }
  }

  function moveButton(lecture) {
    const action = button("", () => edit({ move: lecture }), "study-icon");
    action.append(icon("move"));
    action.title = "Перенести лекцию";
    action.setAttribute("aria-label", "Перенести " + (lecture.filename || "лекцию"));
    return action;
  }

  function draw(data, progress, route) {
    subjects = data;
    const home = route.page === "home";
    fill(el("subject-filter"), subjects, route.subject, true);
    fill(upload, subjects, upload.value);
    if (active) showLecture(active);
    if (!home && route.page !== "subjects") return;
    el("subjects-hint").hidden = !!data.length;
    el("all-subjects").hidden = !home || data.length < 3;
    el("subjects-title").hidden = !home;
    const list = el("subject-list");
    const count = progress.total_lectures - subjects.reduce((n, s) => n + s.lecture_count, 0);
    const folders = [...data];
    if (!home || count > 0) folders.push({ id: "none", name: "Без предмета", lecture_count: Math.max(0, count) });
    list.replaceChildren(...folders.slice(0, home ? 3 : undefined).map((subject) => {
      const row = node("li");
      const link = node("a");
      link.href = "#study/lectures?subject=" + subject.id;
      const folder = node("span", "", "subject-folder");
      folder.append(icon("folder"));
      link.append(folder, node("strong", subject.name), node("span", lectureCount(subject.lecture_count)));
      row.append(link);
      if (subject.id !== "none") {
        const rename = button("", () => edit({ rename: subject }), "study-icon");
        rename.title = "Переименовать предмет";
        rename.setAttribute("aria-label", "Переименовать " + subject.name);
        rename.append(icon("edit"));
        row.append(rename);
      }
      return row;
    }));
  }

  el("subject-close").addEventListener("click", () => dialog.close());
  el("new-subject").addEventListener("click", () => edit());
  el("add-upload-subject").addEventListener("click", () => edit({ upload: true }));
  el("create-on-move").addEventListener("click", () => edit({ thenMove: operation.move }));
  current.addEventListener("click", () => { if (active) edit({ move: active }); });

  el("subject-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const task = operation;
    if (!task || submit.disabled) return;
    const { move, rename } = task;
    submit.disabled = input.disabled = select.disabled = el("create-on-move").disabled = true;
    message.hidden = true;
    try {
      if (move) {
        const response = await api("/lectures/" + move.id + "/subject",
          { ...json({ subject_id: select.value || null }), method: "PATCH" });
        if (operation !== task) return;
        move.subject_id = response.subject_id;
        if (active?.id === move.id) showLecture(move);
      } else {
        const options = json({ name: input.value.trim() });
        const saved = await api(rename ? "/subjects/" + rename.id : "/subjects",
          { ...options, method: rename ? "PATCH" : "POST" });
        if (operation !== task) return;
        subjects = [...subjects.filter((s) => s.id !== saved.id), saved];
        fill(upload, subjects, task.upload ? saved.id : upload.value);
        if (task.thenMove && dialog.open) {
          edit({ move: task.thenMove, destination: saved.id });
          void refresh();
          return;
        }
      }
      dialog.close();
      void refresh();
    } catch (error) {
      if (operation !== task) return;
      message.textContent = error.status === 409 ? "Такой предмет уже есть. Укажи другое название."
        : error.status === 422 ? "Укажи название предмета длиной до 80 символов." : error.message;
      message.hidden = false;
      input.disabled = !!move;
      select.disabled = !move;
      submit.disabled = el("create-on-move").disabled = false;
      (move ? select : input).focus();
    }
  });
  return { draw, clear, name, showLecture, moveButton };
}
