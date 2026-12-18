import assert from "node:assert/strict";
import test from "node:test";
import { billingError, confirmationLink, operation, quoteOptions } from "../app/web/assets/billing.js";
import { studyRoute } from "../app/web/assets/study-tools.js";

test("Тариф и баланс открываются по прямой ссылке после входа и обновления", () => {
  assert.deepEqual(studyRoute("#study/billing"), { page: "billing" });
});

test("Используем рассчитанные сервером минуты и доступность разовой оплаты", () => {
  const account = { minutes_available: 1, payments: [] };
  const offer = { id: "a", duration: 60.01, minutes: 2, single_available: true };
  assert.deepEqual(quoteOptions(offer, account), { pending: undefined, canStart: false, canBuy: true });
  account.minutes_available = 2;
  assert.equal(quoteOptions(offer, account).canStart, true);
  assert.equal(quoteOptions({ ...offer, single_available: false }, account).canBuy, false);
  account.unlimited = true;
  account.minutes_available = 0;
  assert.deepEqual(quoteOptions(offer, account), { pending: undefined, canStart: true, canBuy: false });
});

test("Открытый платёж не даёт повторно оплатить лекцию или потратить за неё минуты", () => {
  const pending = { id: "p", quote_id: "a", status: "pending" };
  const offer = { id: "a", minutes: 1, single_available: true };
  const account = { minutes_available: 5, payments: [pending] };
  assert.deepEqual(quoteOptions(offer, account), { pending, canStart: false, canBuy: false });
  assert.deepEqual(quoteOptions({ ...offer, id: "b" }, account), { pending, canStart: true, canBuy: false });
  pending.status = "canceled";
  assert.deepEqual(quoteOptions(offer, account), { pending: undefined, canStart: true, canBuy: true });
});

test("История различает резерв, возврат минут и отмену денежного платежа", () => {
  assert.deepEqual(operation({ kind: "reserve", minutes: 5 }), ["В резерве на обработку", "5 мин"]);
  assert.deepEqual(operation({ kind: "charge", minutes: 5 }), ["Списано из резерва", "−5 мин"]);
  assert.deepEqual(operation({ kind: "release", minutes: 5 }), ["Возврат минут", "+5 мин"]);
  assert.deepEqual(operation({ product: "single", status: "canceled", price: 49 }),
    ["Одна лекция · Оплата отменена", "49 ₽"]);
  assert.deepEqual(operation({ kind: "renew", plan: "student", minutes: 900 }),
    ["Продление Student", "+900 мин"]);
});

test("Ссылки на оплату допускают только HTTPS на разрешённых доменах ЮKassa", () => {
  for (const host of ["yookassa.ru", "checkout.yookassa.ru", "yoomoney.ru"]) {
    const url = "https://" + host + "/confirmation";
    assert.equal(confirmationLink(url), url);
  }
  for (const url of [null, "", "/local", "http://yookassa.ru", "https://yookassa.ru.example.org",
    "https://not-yookassa.ru", "https://example.org@yookassa.ru", "https://yookassa.ru:8443"]) {
    assert.equal(confirmationLink(url), null);
  }
});

test("Истощение лимита вопросов и минут предлагает разные действия", () => {
  assert.match(billingError({ detail: "Not enough minutes" }), /Минут не хватает/);
  assert.match(billingError({ detail: "Daily question limit reached" }), /вопросы закончились/);
  assert.equal(billingError({ detail: "Повтори попытку" }), "Повтори попытку");
  assert.equal(billingError({ detail: [{ type: "required" }], message: "Проверь данные" }), "Проверь данные");
});
