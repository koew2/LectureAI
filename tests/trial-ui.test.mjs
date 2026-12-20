import assert from "node:assert/strict";
import test from "node:test";
import { previewText, readTrials, storeTrials } from "../app/web/assets/trial-ui.js";

test("Проба показывает длину файла и реальный объём обработки", () => {
  assert.equal(previewText(41.03), "Вся запись · 00:41");
  assert.equal(previewText(300), "Вся запись · 05:00");
  assert.equal(previewText(317.77), "Первые 05:00 из 05:18");
  assert.equal(previewText(330, 298), "Первые 04:58 из 05:30");
});

test("После обновления вкладки можно вернуться к каждой неистёкшей пробе", () => {
  const values = new Map();
  const saved = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage");
  Object.defineProperty(globalThis, "sessionStorage", {
    configurable: true,
    value: {
      setItem: (key, value) => values.set(key, value),
      getItem: (key) => values.get(key),
      removeItem: (key) => values.delete(key),
    },
  });
  try {
    const first = "424a55c2-13e7-4e31-b406-0db7a44d9b91";
    const second = "1125bdc6-ce2e-404c-a677-362f8d8a8566";
    const old = "acf66a4d-b39b-4566-94b6-a83a0ccf9d03";
    const now = Date.now();
    const trials = new Map([[first, now - 60_000], [second, now]]);
    storeTrials(new Map([...trials, [old, now - 86400000], ["../wrong", now]]));
    assert.deepEqual(readTrials(), trials);
    trials.clear();
    storeTrials(trials);
    assert.equal(values.size, 0);
    assert.equal(readTrials().size, 0);
  } finally {
    if (saved) Object.defineProperty(globalThis, "sessionStorage", saved);
    else delete globalThis.sessionStorage;
  }
});
