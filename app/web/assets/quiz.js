import { attemptId, button, node } from "./study-tools.js";

export function createQuiz(api, json, showTab, refreshLecture, progressSaved, exam = null) {
  const panel = exam?.panel || document.getElementById("view-quiz");
  let current;

  function clear() {
    current = null;
    panel.replaceChildren();
  }

  function show(lecture) {
    if (current?.id === lecture.id && current.version === lecture.updated_at) return;
    const state = { id: lecture.id, version: lecture.updated_at };
    current = state;
    const path = exam ? "/exams/" + lecture.id : "/lectures/" + lecture.id + "/quiz";
    const content = node("div");
    const notice = node("p", "", "notice");
    notice.setAttribute("role", "status");
    panel.replaceChildren(content, notice);

    function focusContent() {
      if (panel.hidden) return;
      const title = content.querySelector("h3");
      if (!title) return;
      title.tabIndex = -1;
      title.focus({ preventScroll: true });
      const top = panel.getBoundingClientRect().top;
      if (top < 76 || top > window.innerHeight * .55) panel.scrollIntoView({ block: "start" });
    }

    async function run(task, pending, failure) {
      if (current !== state || state.busy) return;
      state.busy = true;
      notice.textContent = pending;
      notice.classList.remove("error");
      content.inert = true;
      content.setAttribute("aria-busy", "true");
      try {
        const update = await task();
        if (state !== current) return;
        notice.textContent = "";
        content.inert = false;
        update();
      } catch (error) {
        if (state !== current) return;
        notice.classList.add("error");
        if ([404, 409].includes(error.status)) {
          content.replaceChildren(button(exam ? "Обновить подборку" : "Обновить лекцию", () => {
            clear();
            refreshLecture();
          }));
          notice.textContent = "Материалы изменились. Обнови страницу, чтобы открыть актуальный тест.";
        } else {
          notice.textContent = error.status === 429 ? error.message : failure;
        }
      } finally {
        content.inert = false;
        content.removeAttribute("aria-busy");
        state.busy = false;
      }
    }

    function intro() {
      content.replaceChildren(
        node("h3", "Проверь себя по лекции"),
        node("p", "ИИ составит вопросы по расшифровке. Выбери один ответ на каждый вопрос, затем проверь результат и разбери ошибки."),
        button("Создать тест", () => load(true), "button primary"),
      );
    }

    function load(generate = false) {
      if (!generate) content.replaceChildren(button("Открыть тест ещё раз", () => load(), "button outline small quiz-retry"));
      return run(async () => {
        const data = await api(path, generate ? { method: "POST" } : {});
        return () => {
          if (!data) return intro();
          state.quiz = data;
          if (data.latest) review(data.latest);
          else start();
        };
      }, generate ? "ИИ составляет вопросы по лекции…" : "Загружаем тест…",
      generate ? "ИИ не смог подготовить тест. Лекция сохранена. Попробуй создать тест ещё раз."
        : "Не удалось загрузить тест. Проверь подключение и повтори запрос.");
    }

    function start() {
      notice.textContent = "";
      state.index = 0;
      state.answers = Array(state.quiz.questions.length).fill(null);
      state.refreshHistory = null;
      state.attemptId = attemptId();
      ask();
    }

    function ask() {
      const { quiz, index, answers } = state;
      const question = quiz.questions[index];
      const total = quiz.questions.length;
      const last = index === total - 1;
      const bar = node("progress");
      bar.max = total;
      bar.setAttribute("aria-label", "Ответов дано");
      const count = node("span");
      const head = node("div", undefined, "quiz-step");
      head.append(node("strong", "Вопрос " + (index + 1) + " из " + total), count);
      const group = node("div", undefined, "quiz-options");
      group.setAttribute("role", "radiogroup");
      const promptId = exam ? "exam-quiz-prompt" : "quiz-prompt";
      group.setAttribute("aria-labelledby", promptId);
      const prompt = node("h3", question.question);
      prompt.id = promptId;
      const prev = button("Назад", () => { state.index--; ask(); });
      prev.disabled = !index;
      const next = button(last ? "Проверить ответы" : "Дальше", () => {
        if (last) submit();
        else { state.index++; ask(); }
      }, "button primary small");
      function sync() {
        bar.value = answers.filter((a) => a !== null).length;
        count.textContent = "Ответов дано " + bar.value + " из " + total;
        next.disabled = answers[index] == null;
      }
      question.options.forEach((text, option) => {
        const label = node("label");
        const radio = node("input");
        radio.type = "radio";
        radio.name = exam ? "exam-quiz-choice" : "quiz-choice";
        radio.checked = answers[index] === option;
        radio.addEventListener("change", () => { answers[index] = option; sync(); });
        label.append(radio, node("span", text));
        group.append(label);
      });
      const controls = node("div", undefined, "quiz-controls");
      controls.append(prev, next);
      sync();
      content.replaceChildren(head, bar, prompt, group, controls);
      focusContent();
    }

    function submit() {
      // Retry the same immutable submission if the response was lost after commit.
      const payload = { answers: state.answers, attempt_id: state.attemptId };
      if (!exam) payload.quiz_id = state.quiz.id;
      content.replaceChildren(button("Повторить проверку", submit, "button primary small quiz-retry"));
      return run(async () => {
        const response = await api(path + "/attempts", json(payload));
        const result = exam ? response.materials.quiz.latest : response;
        progressSaved();
        return () => {
          if (exam) {
            state.quiz = response.materials.quiz;
            exam.saved(response);
          } else {
            state.quiz.attempts.unshift(result);
            state.quiz.latest = result;
          }
          review(result);
          focusContent();
        };
      }, "Проверяем ответы…", "Не удалось получить результат. Повтори проверку, ответы сохранены в этой вкладке.");
    }

    function review(result) {
      state.refreshHistory = () => { if (!state.busy) void load(); };
      const { attempts, latest } = state.quiz;
      const good = result.correct_count === result.total_count;
      const score = node("div", undefined, "quiz-score");
      const text = node("div");
      text.append(node("h3", good ? "Все ответы верны!" : "Результат теста"),
        node("p", "Правильных ответов " + result.correct_count + " из " + result.total_count));
      score.append(node("strong", result.score + "%"), text);
      const actions = node("div", undefined, "action-row");
      actions.append(button("Пройти ещё раз", start, "button primary small"),
        button("Открыть конспект", () => showTab("summary")),
        button("Повторить карточки", () => showTab("cards")));
      content.replaceChildren(score, actions);
      if (exam) {
        content.append(node("p", "Попыток — " + attempts + ". Результаты учтены в плане и статистике лекций."));
      } else if (attempts.length > 1) {
        const history = node("label", "История попыток");
        const select = node("select");
        for (const [i, attempt] of attempts.entries()) {
          const time = new Date(attempt.created_at).toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short" });
          const label = "№" + (attempts.length - i) + " · " + time + " · " + attempt.score + "%";
          select.add(new Option(label, attempt.id, false, attempt.id === result.id));
        }
        select.addEventListener("change", () => {
          const id = select.value;
          select.value = result.id;
          void run(async () => {
            const saved = id === latest.id ? latest : await api(path + "/attempts/" + id);
            return () => review(saved);
          }, "Загружаем попытку…", "Не удалось открыть попытку. Выбери её ещё раз.");
        });
        history.append(select);
        content.append(history);
      }
      content.append(node("h4", good ? "Разбор ответов" : "Что повторить"));
      result.review.forEach((q, index) => {
        const right = q.correct_index === q.selected_index;
        const row = node("details", undefined, "quiz-review");
        row.open = !right;
        const title = node("summary");
        title.append(node("span", right ? "Верно" : "Ошибка", "status " + (right ? "completed" : "failed")),
          document.createTextNode((index + 1) + ". " + q.question));
        row.append(title);
        if (!right) row.append(node("p", "Твой ответ — " + q.options[q.selected_index], "wrong-choice"));
        row.append(node("p", "Верный ответ — " + q.options[q.correct_index], "correct-choice"),
          node("p", q.explanation));
        if (!right) row.append(node("p", q.recommendation, "quiz-tip"));
        content.append(row);
      });
    }
    if (exam) {
      state.quiz = lecture.materials.quiz;
      if (state.quiz.latest) review(state.quiz.latest);
      else start();
    } else void load();
  }
  return { clear, show, refreshHistory: () => current?.refreshHistory?.() };
}
