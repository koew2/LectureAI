import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import test from "node:test";
import { fileURLToPath } from "node:url";

const assets = new URL("../app/web/assets/", import.meta.url);
const lectures = JSON.parse(readFileSync(new URL("demo-lectures.json", assets), "utf8"));
const audioPath = slug => fileURLToPath(new URL(`demo-${slug}.mp3`, assets));

test("В каждом предмете есть конспект, карточки и ответы тьютора", () => {
  assert.deepEqual(lectures.map(({ slug }) => slug), [
    "memory", "programming", "history", "mathematics", "medicine", "english",
  ]);
  assert.equal(new Set(lectures.map(item => item.subject)).size, lectures.length);
  for (const { title, subject, markdown, cards, tutor, key_points } of lectures) {
    assert.ok(title.trim() && subject.trim() && markdown.trim());
    assert.ok(key_points.length >= 3 && key_points.every(text => text.includes(". ")));
    assert.ok(cards.length >= 3 && tutor.length >= 2);
    for (const [question, answer] of [...cards, ...tutor]) {
      assert.ok(question.trim() && answer.trim());
    }
  }
});

test("У каждой мысли есть фрагмент, у каждой реплики есть своя отметка", () => {
  for (const { slug, transcript, key_points, starts } of lectures) {
    assert.ok(readFileSync(audioPath(slug)).length > 0);
    assert.ok(key_points.length <= transcript.length);
    assert.equal(starts.length, transcript.length);
    assert.equal(starts[0], 0);
    starts.forEach((start, i) => {
      assert.ok(transcript[i].trim());
      assert.ok(Number.isFinite(start) && (!i || starts[i - 1] < start));
    });
  }
});

test("Все переходы ведут внутрь соответствующего MP3", t => {
  for (const { slug, starts } of lectures) {
    const result = spawnSync("ffprobe", [
      "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_name,duration",
      "-of", "json", audioPath(slug),
    ], { encoding: "utf8" });
    if (result.error?.code === "ENOENT") return t.skip("Не установлен ffprobe");
    assert.equal(result.status, 0, result.stderr);
    const [audio] = JSON.parse(result.stdout).streams;
    assert.equal(audio.codec_name, "mp3");
    assert.ok(starts.at(-1) < Number(audio.duration), slug);
  }
});
