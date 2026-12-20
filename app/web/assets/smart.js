import { icon, node } from "./study-tools.js";
import { showOral } from "./smart-oral.js";
import { showPlan } from "./smart-plan.js";
import { showReview } from "./smart-review.js";
import { showTutor } from "./smart-tutor.js";

const sections = {
  review: ["Повторение", "cards", showReview],
  tutor: ["ИИ-тьютор", "talk", showTutor],
  oral: ["Устный экзамен", "mic", showOral],
  plan: ["Мой план", "calendar", showPlan],
};

export function smartHash({ section, id }) {
  return "#study/smart/" + section + (id ? "/" + id : "");
}

export function showSmart(root, options) {
  const menu = node("nav", undefined, "smart-nav");
  menu.setAttribute("aria-label", "Умное обучение");
  const current = options.route.section;
  for (const [section, [title, symbol]] of Object.entries(sections)) {
    const link = node("a");
    link.append(icon(symbol), node("span", title));
    link.href = smartHash({ section });
    if (current === section) link.setAttribute("aria-current", "page");
    menu.append(link);
  }
  const body = node("div");
  root.replaceChildren(menu, body);
  return sections[current][2](body, options);
}
