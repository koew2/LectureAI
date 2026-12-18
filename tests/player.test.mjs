import assert from "node:assert/strict";
import test from "node:test";
import { canSeek, playingCue } from "../app/web/assets/player.js";

test("Перемотка доступна только по реальным меткам в пределах записи", () => {
  for (const start of [-1, 300, 301, null, undefined, "60", Infinity, NaN]) {
    assert.equal(canSeek({ start }, 300), false);
  }
  assert.equal(canSeek({ start: 5, end: 5 }, 300), false);
  assert.equal(canSeek({ start: 60, end: 61.2 }, 60), false);
  assert.equal(canSeek({ start: 0, end: 5 }, 60), true);
  assert.equal(canSeek({ start: 299.8, end: 300 }, 300), true);
  assert.equal(canSeek({ start: 1.5 }, null), true);
});

test("Подсветка переключается на новую реплику и гаснет в паузах", () => {
  const parts = [
    { start: 0.5, end: 2 },
    { start: 2, end: 4 },
    { start: 3, end: 5 },
    { start: 6 },
    { start: 8, end: 9 },
  ];
  assert.equal(playingCue(parts, 0), -1);
  assert.equal(playingCue(parts, 1.999), 0);
  assert.equal(playingCue(parts, 2), 1);
  assert.equal(playingCue(parts, 3.2), 2);
  assert.equal(playingCue(parts, 5), -1);
  assert.equal(playingCue(parts, 6.2), -1);
  assert.equal(playingCue(parts, 8.8), 4);
  assert.equal(playingCue(parts, 8.8, 8), -1);
  assert.equal(playingCue([], 0), -1);
});
