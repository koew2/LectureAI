import test from "node:test";
import assert from "node:assert/strict";
import { planMaterial, planSourceKey, planToday } from "../app/web/assets/smart-plan.js";
import { studyRoute } from "../app/web/assets/study-tools.js";

const id = "619d170c-72fc-4221-8c47-59b77fb69e27";

test("План учитывает местный день студента на границе суток", () => {
  const now = new Date("2028-02-29T22:30:00Z");
  assert.equal(planToday("Europe/Moscow", now), "2028-03-01");
  assert.equal(planToday("UTC", now), "2028-02-29");
  assert.equal(planToday("America/New_York", now), "2028-02-29");
});

test("Предмет, готовая подборка и лекции без предмета различаются", () => {
  assert.equal(planSourceKey({ subject_id: id }), "subject:" + id);
  assert.equal(planSourceKey({ exam_id: id }), "exam:" + id);
  assert.equal(planSourceKey({ subject_id: null, exam_id: null }), "unfiled");
  assert.equal(studyRoute("#study/smart/plan/" + id).id, id);
});

test("Задания открывают вкладку нужной лекции и не ведут на исчезнувшие материалы", () => {
  for (const [kind, tab] of Object.entries({
    mistake: "quiz", quiz: "quiz", cards: "cards", oral: "summary", recap: "summary", summary: "summary",
  })) {
    const material = planMaterial({ kind, lecture_id: id });
    assert.deepEqual(studyRoute(material.href), { page: "lecture", id, tab });
    assert.equal(planMaterial({ kind, lecture_id: null }), null);
  }
});
