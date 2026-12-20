import assert from "node:assert/strict";
import test from "node:test";
import {
  canExportVtt,
  clock,
  exportText,
  languageName,
  limitText,
} from "../app/web/assets/lecture-tools.js";

test("Обычный TXT сохраняет чистый текст даже без таймкодов", () => {
  const clean_text = "Тема — ёмкость.\n\nПример: 2 < 3 & 4 > 1.";
  assert.equal(exportText({ clean_text }, "plain"), clean_text);
});

test("TXT с таймкодами берёт текст каждого сегмента и разделяет строки CRLF", () => {
  const transcript = {
    clean_text: "Первый шаг. Проверка. Итог.",
    timestamps_json: [
      { start: 0.9, text: "Первый шаг." },
      { start: 61.999, text: "Проверка." },
      { start: 3602, text: "Итог." },
    ],
  };
  assert.equal(
    exportText(transcript, "timed"),
    "00:00  Первый шаг.\r\n01:01  Проверка.\r\n60:02  Итог.",
  );
  assert.equal(canExportVtt(transcript.timestamps_json), false);
});

test("Часы показывают полные секунды и не выводят отрицательное время", () => {
  assert.equal(clock(-1), "00:00");
  assert.equal(clock(59.999), "00:59");
  assert.equal(clock(60), "01:00");
  assert.equal(clock(7201.5), "120:01");
});

test("WebVTT округляет с переносом минуты и часа, экранирует текст и границы реплик", () => {
  const transcript = {
    timestamps_json: [
      { start: 59.9998, end: 61.0401, text: "  Формула\n\n x < 5 & y > 0 --> ответ  " },
      { start: 3599.9998, end: 3600.0007, text: "Итог." },
    ],
  };
  assert.equal(canExportVtt(transcript.timestamps_json), true);
  assert.equal(
    exportText(transcript, "vtt"),
    "WEBVTT\n\n" +
      "00:01:00.000 --> 00:01:01.040\n" +
      "Формула x &lt; 5 &amp; y &gt; 0 --&gt; ответ\n\n" +
      "01:00:00.000 --> 01:00:00.001\nИтог.\n",
  );
});

test("WebVTT требует корректный интервал после округления у каждого сегмента", () => {
  const valid = { start: 0, end: 1, text: "Вступление." };
  const invalid = [
    { start: -0.5, end: 1 },
    { start: 1, end: 1 },
    { start: 2, end: 1 },
    { start: 1.0001, end: 1.0004 },
    { start: NaN, end: 2 },
    { start: 1, end: Infinity },
    { start: 1 },
    { end: 2 },
  ];
  const samples = invalid.map((part) => [valid, { ...part, text: "Тема." }]);
  for (const parts of [undefined, [], ...samples]) {
    assert.equal(canExportVtt(parts), false);
    assert.throws(() => exportText({ timestamps_json: parts }, "vtt"), /интервалов/);
  }
});

test("WebVTT допускает перекрытие реплик, но отклоняет обратный порядок начала", () => {
  const first = { start: 1, end: 3, text: "Вопрос." };
  const second = { start: 2, end: 4, text: "Ответ." };
  assert.equal(canExportVtt([first, second]), true);
  assert.equal(canExportVtt([first, { ...second, start: 0.9999 }]), true);
  assert.equal(canExportVtt([second, first]), false);
  assert.throws(() => exportText({ timestamps_json: [second, first] }, "vtt"), /интервалов/);
});

test("Подсказка отражает настройки сервера без округления лимитов", () => {
  assert.equal(
    limitText({ max_upload_bytes: 100 * 1024 * 1024, max_audio_seconds: 14400 }),
    "До 100 МиБ и 4 ч.",
  );
  assert.equal(
    limitText({ max_upload_bytes: 512, max_audio_seconds: 3661 }),
    "До 512 байт и 1 ч 1 мин 1 с.",
  );
  assert.equal(limitText({ max_upload_bytes: 16, max_audio_seconds: 42 }), "До 16 байт и 42 с.");
});

test("Названия языков и автоматического режима отображаются по-русски", () => {
  assert.equal(languageName("auto"), "Определить автоматически");
  assert.equal(languageName("ru"), "Русский");
  assert.equal(languageName("en"), "Английский");
  assert.equal(languageName("ba"), "Башкирский");
  assert.equal(languageName("bo"), "Тибетский");
});
