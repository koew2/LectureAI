import { clock } from "./lecture-tools.js";
import { button, node } from "./study-tools.js";

const primary = "button primary small";

export function mountDemoPractice(root, lecture, listen) {
  const { quiz, starts } = lecture;
  if (!quiz?.length) {
    root.replaceChildren(node("p", "Обнови страницу, чтобы открыть тест к этой лекции."));
    return;
  }
  let score = 0;

  function showResult() {
    const result = node("div", undefined, "demo-quiz-result");
    const title = node("h3", `Правильных ответов — ${score} из ${quiz.length}`, "demo-quiz-title");
    title.tabIndex = -1;
    const hint = score === quiz.length
      ? "Все ответы верны. Попробуй тест по другому предмету."
      : "Повтори материал по конспекту и проверь себя ещё раз.";
    result.append(title, node("p", hint), button("Пройти ещё раз", () => {
      score = 0;
      showQuestion(0);
    }, primary));
    root.replaceChildren(result);
    root.scrollTop = 0;
    title.focus({ preventScroll: true });
  }

  function showQuestion(index, focus = true) {
    const item = quiz[index];
    const last = index + 1 === quiz.length;
    let answered = false;
    const count = node("small", `Вопрос ${index + 1} из ${quiz.length}`, "demo-quiz-count");
    const title = node("h3", item.question, "demo-quiz-title");
    title.id = "demo-quiz-question";
    title.tabIndex = -1;
    const options = node("div", undefined, "demo-quiz-options");
    options.setAttribute("role", "group");
    options.setAttribute("aria-labelledby", title.id);
    const feedback = node("p", undefined, "demo-quiz-feedback");
    feedback.tabIndex = -1;
    feedback.setAttribute("role", "status");
    const actions = node("div", undefined, "demo-quiz-actions");
    feedback.hidden = actions.hidden = true;

    function answer(chosen) {
      if (answered) return;
      answered = true;
      const correct = chosen === item.correct_index;
      if (correct) score++;
      for (const choice of choices) choice.disabled = true;
      choices[item.correct_index].dataset.state = "correct";
      if (!correct) choices[chosen].dataset.state = "incorrect";
      const verdict = correct ? "Верно!" : "Верный ответ — «" + item.options[item.correct_index] + "».";
      feedback.dataset.correct = String(correct);
      feedback.append(node("strong", verdict), " " + item.explanation);
      const replay = button("Послушать с " + clock(starts[item.cue]),
        () => listen(item.cue), "text-link demo-quiz-listen");
      const next = last ? button("Результат", showResult, primary)
        : button("Далее", () => showQuestion(index + 1), primary);
      actions.append(replay, next);
      feedback.hidden = actions.hidden = false;
      feedback.focus();
    }

    const choices = item.options.map((text, i) => button(text, () => answer(i), "demo-quiz-option"));
    options.append(...choices);
    options.addEventListener("keydown", (event) => {
      const i = choices.indexOf(event.target);
      if (answered || i < 0) return;
      const size = choices.length;
      const keys = {
        ArrowLeft: (i + size - 1) % size, ArrowRight: (i + 1) % size,
        ArrowUp: (i + size - 1) % size, ArrowDown: (i + 1) % size,
        Home: 0, End: size - 1,
      };
      if (!Object.hasOwn(keys, event.key)) return;
      event.preventDefault();
      choices[keys[event.key]].focus();
    });
    root.replaceChildren(count, title, options, feedback, actions);
    root.scrollTop = 0;
    if (focus) title.focus({ preventScroll: true });
  }

  showQuestion(0, false);
}
