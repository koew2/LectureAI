import test from "node:test";
import assert from "node:assert/strict";
import { studyRoute } from "../app/web/assets/study-tools.js";
import { sourceURL, tutorTitle } from "../app/web/assets/smart-tutor.js";
import { smartHash } from "../app/web/assets/smart.js";

const id = "e38e0729-e6ba-4300-8a4d-bb7ed05042af";

test("Длинные названия диалогов показываются с многоточием на границе слова", () => {
  assert.equal(tutorTitle("Астрономия"), "Астрономия");
  const start = "Выбранные лекции · Сравни движение Земли за сутки и за год.";
  assert.equal(tutorTitle(start + " Объясни разницу."), start.slice(0, -1) + "…");
});

test("study activities restore a private conversation, ticket or plan by ID", () => {
  for (const section of ["tutor", "plan", "oral"]) {
    assert.deepEqual(studyRoute(smartHash({ section, id })), { page: "smart", section, id });
  }
  assert.deepEqual(studyRoute("#study/smart/__proto__"), { page: "smart", section: "review" });
  assert.deepEqual(studyRoute("#study/smart/tutor/../api"), { page: "smart", section: "tutor" });
});

test("source links preserve a real zero or fractional second and reject invalid offsets", () => {
  for (const time of [0, 0.125, 4320]) {
    const route = studyRoute(sourceURL({ lecture_id: id, start: time }));
    assert.deepEqual(route, { page: "lecture", id, tab: "transcript", time });
  }
  for (const start of [null, -1, "Infinity", "", "2xx"]) {
    assert.equal(studyRoute(sourceURL({ lecture_id: id, start })).time, undefined);
  }
});

test("Ссылки на текст передают только позицию в UTF-16 и длину цитаты", () => {
  const source = { lecture_id: id, start: null, quote: "📚 Пример" };
  const route = "#study/lecture/" + id + "/transcript";
  assert.equal(sourceURL({ ...source, offset: 0 }), route + "?offset=0&length=9");
  assert.equal(sourceURL({ ...source, offset: 250 }), route + "?offset=250&length=9");
  for (const offset of [0, 250, 595000]) {
    assert.deepEqual(studyRoute(sourceURL({ ...source, offset })), {
      page: "lecture", id, tab: "transcript", offset, length: 9,
    });
  }
  assert.equal(sourceURL({ ...source, offset: -1 }), route);
  assert.equal(sourceURL(source), route);
  assert.equal(sourceURL({ ...source, start: 5, offset: 0 }), route + "?t=5");
});
