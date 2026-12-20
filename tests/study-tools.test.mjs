import assert from "node:assert/strict";
import test from "node:test";
import {
  attemptId, durationLabel, lectureCount, libraryQuery, privateStudyLink, studyRoute,
} from "../app/web/assets/study-tools.js";

const id = "619d170c-72fc-4221-8c47-59b77fb69e27";

test("Ссылки из курса сохраняют позицию в тексте или время в аудио", () => {
  const path = "#study/lecture/" + id + "/transcript";
  assert.deepEqual(studyRoute(path + "?offset=0&length=25"), {
    page: "lecture", id, tab: "transcript", offset: 0, length: 25,
  });
  assert.equal(studyRoute(path + "?offset=7&length=2&t=3.25").time, 3.25);
  for (const suffix of ["offset=-1&length=5", "offset=0&length=0", "offset=1e2&length=4", "offset=12"]) {
    assert.equal(studyRoute(path + "?" + suffix).offset, undefined);
  }
});

test("Все действующие ссылки кабинета можно восстановить после входа", () => {
  for (const path of ["home", "billing", "referrals", "upload?subject=" + id, "lecture/" + id + "/chat", "smart/oral", "exams"]) {
    assert.ok(privateStudyLink("#study/" + path));
  }
  for (const hash of ["#pricing", "#study/", "#study/lecture/abc", "#study/unknown", "#study/__proto__"]) {
    assert.equal(privateStudyLink(hash), false);
  }
});

test("Ссылки на тип загрузки разрешают только существующие инструменты", () => {
  for (const source of ["recorder", "document", "photo"]) {
    assert.equal(studyRoute("#study/upload?source=" + source).source, source);
  }
  assert.equal(studyRoute("#study/upload?source=other").source, undefined);
  assert.equal(studyRoute("#study/lectures?source=photo").source, undefined);
});

test("Сохранённая ссылка открывает тест конкретной лекции, неизвестная вкладка — конспект", () => {
  assert.deepEqual(studyRoute("#study/lecture/" + id + "/quiz"), { page: "lecture", id, tab: "quiz" });
  assert.equal(studyRoute("#study/lecture/" + id + "/constructor").tab, "summary");
  for (const hash of ["#study/lecture/../quiz", "#study/__proto__", "#workspace", "#study/nope"]) {
    assert.deepEqual(studyRoute(hash), { page: "home" });
  }
});

test("Поиск и предмет переходят в запрос вместе с номером страницы и фильтром готовности", () => {
  const title = "Лекция №2 & разбор? + 10%";
  const route = studyRoute("#study/tests?subject=" + id + "&q=" + encodeURIComponent(title));
  const path = libraryQuery(route, 30, 30);
  const params = new URLSearchParams(path.split("?")[1]);
  assert.deepEqual(Object.fromEntries(params), {
    offset: "30", limit: "30", subject_id: id, q: title, completed_only: "true",
  });
  assert.equal(studyRoute("#study/notes?q=" + "а".repeat(300)).q.length, 255);
});

test("Старые лекции доступны без папки, главная и лекции показывают все статусы", () => {
  assert.equal(libraryQuery(studyRoute("#study/lectures?subject=none")), "/lectures?offset=0&limit=30&subject_id=none");
  assert.equal(libraryQuery(studyRoute("#study/home?subject=none"), 0, 4), "/lectures?offset=0&limit=4");
  assert.equal(studyRoute("#study/lectures?subject=undefined").subject, "");
  for (const page of ["notes", "tests", "cards", "stats"]) {
    assert.match(libraryQuery({ page }), /completed_only=true/);
  }
});

test("Длительность округляется один раз, нулевой и длинный звук показываются корректно", () => {
  assert.equal(durationLabel(0), "0 с");
  assert.equal(durationLabel(59.75), "1 мин");
  assert.equal(durationLabel(3600), "1 ч");
  assert.equal(durationLabel(90061), "25 ч 1 мин 1 с");
});

test("В папках согласовано число лекций", () => {
  assert.deepEqual([0, 1, 4, 5, 11, 12, 21, 22, 111].map(lectureCount),
    ["0 лекций", "1 лекция", "4 лекции", "5 лекций", "11 лекций", "12 лекций", "21 лекция", "22 лекции", "111 лекций"]);
});

test("Новая попытка получает UUIDv4, в том числе в браузере без randomUUID", () => {
  const fallback = { getRandomValues: (buffer) => crypto.getRandomValues(buffer) };
  const ids = new Set([attemptId(), attemptId(), attemptId(fallback), attemptId(fallback)]);
  assert.equal(ids.size, 4);
  for (const value of ids) {
    assert.match(value, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
  }
});
