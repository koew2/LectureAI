import test from "node:test";
import assert from "node:assert/strict";
import { referralCode } from "../app/web/assets/connections.js";
import { examDate } from "../app/web/assets/exams.js";
import { operation, quoteOptions } from "../app/web/assets/billing.js";
import { studyRoute } from "../app/web/assets/study-tools.js";

const code = "aa-_" + "Z".repeat(28);
const id = "619d170c-72fc-4221-8c47-59b77fb69e27";

test("Приглашение допускает только один персональный код нужного формата", () => {
  assert.equal(referralCode("?other=1&ref=" + code), code);
  for (const value of ["", "a".repeat(33), "a".repeat(31), code + "&ref=" + code, "?" + code.slice(1)]) {
    assert.equal(referralCode("?ref=" + value), null);
  }
});

test("Подборка и подключение Telegram открываются по прямой ссылке", () => {
  assert.deepEqual(studyRoute("#study/exams/" + id), { page: "exams", id });
  assert.deepEqual(studyRoute("#study/exams/../../auth"), { page: "exams" });
  for (const page of ["referrals", "telegram"]) {
    assert.deepEqual(studyRoute("#study/" + page), { page });
  }
  assert.deepEqual(studyRoute("#study/lecture/" + id + "/summary"), { page: "lecture", id, tab: "summary" });
});

test("Дата экзамена не смещается на сутки при смене часового пояса", () => {
  assert.match(examDate("2028-02-29"), /^29 февраля 2028/);
  assert.match(examDate("2029-01-01", true), /^1 янв/);
});

test("Бонус входит в доступные минуты один раз, операция показывает начисление", () => {
  assert.deepEqual(operation({ kind: "referral", minutes: 60 }), ["Бонус за приглашение", "+60 мин"]);
  const account = { minutes_available: 65, bonus_available: 60, payments: [] };
  assert.equal(quoteOptions({ id, minutes: 65 }, account).canStart, true);
  assert.equal(quoteOptions({ id, minutes: 66 }, account).canStart, false);
});
