import { durationLabel, node } from "./study-tools.js";
const el = (id) => document.getElementById(id);

function track(label, count, total, href) {
  const link = node("a");
  link.href = "#study/" + href;
  const bar = node("progress");
  bar.max = total || 1;
  bar.value = count;
  bar.setAttribute("aria-label", label);
  link.append(node("span", label), node("b", count + " из " + total), bar);
  return link;
}

export function drawProgress(stats, home) {
  const empty = !stats.total_lectures;
  const ready = !!stats.completed_lectures;
  el("progress-title").textContent = empty ? "Начни с первой лекции" : ready ? "Твой прогресс" : "Материалы для занятий";
  const review = el("progress-review");
  review.hidden = !stats.due_cards;
  review.textContent = stats.due_cards ? "Повторить сегодня · " + stats.due_cards : "";
  el("quick-study").hidden = !home;
  const hint = el("progress-intro");
  hint.hidden = ready;
  hint.textContent = empty
    ? "Выбери запись или документ. Здесь появятся конспект, карточки и тест по твоему материалу."
    : stats.processing_lectures
      ? "Когда лекция будет готова, здесь появится прогресс по карточкам и тестам."
      : "Открой лекцию, чтобы проверить язык записи или повторить обработку.";
  const tracks = el("progress-tracks");
  tracks.hidden = !ready;
  tracks.replaceChildren(
    track("Изучено карточек", stats.studied_cards, stats.total_cards, "cards"),
    track("Пройдено тестов", stats.completed_quizzes, stats.completed_lectures, "tests"),
  );
  const action = el("progress-action");
  el("progress-example").hidden = !empty || !home;
  action.hidden = !home && ready;
  action.textContent = empty ? "Загрузить первую лекцию" : ready ? "Вся статистика" : "Открыть лекции";
  action.href = empty ? "#study/upload" : ready ? "#study/stats" : "#study/lectures";
  action.classList.toggle("primary", !ready);
  action.classList.toggle("outline", ready);

  el("score-help").hidden = home || !ready;
  const metrics = el("study-metrics");
  metrics.hidden = home;
  metrics.replaceChildren();
  if (home) return;
  const score = stats.average_score === null ? "—" : stats.average_score.toLocaleString("ru-RU") + "%";
  for (const [label, value] of [
    ["Обработано лекций", stats.completed_lectures + " из " + stats.total_lectures],
    ["Длительность аудио", durationLabel(stats.duration_seconds)],
    ["Попыток в тестах", stats.attempts],
    ["Средний балл", score],
  ]) {
    const pair = node("div");
    pair.append(node("dt", label), node("dd", value));
    metrics.append(pair);
  }
}
