import assert from "node:assert/strict";
import test from "node:test";
import { reviewInterval } from "../app/web/assets/smart-review.js";

test("Интервалы повторения читаются в минутах и днях", () => {
  assert.equal(reviewInterval(10), "10 мин");
  for (const [days, unit] of [[1, "день"], [3, "дня"], [7, "дней"], [11, "дней"],
    [14, "дней"], [21, "день"], [22, "дня"], [365, "дней"]]) {
    assert.equal(reviewInterval(days * 1440), days + " " + unit);
  }
});
