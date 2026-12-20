import test from "node:test";
import assert from "node:assert/strict";
import { createVoiceCapture } from "../app/web/assets/smart-oral.js";

class BrowserRecorder {
  static isTypeSupported(type) { return type.startsWith("audio/webm"); }
  constructor(stream, { mimeType }) {
    this.stream = stream;
    this.mimeType = mimeType;
    this.state = "inactive";
  }
  start() { this.state = "recording"; }
  stop() {
    this.state = "inactive";
    this.ondataavailable({ data: new Blob(["first"]) });
    this.ondataavailable({ data: new Blob(["second"]) });
    this.onstop();
  }
}

function stream() {
  const track = { stops: 0, stop() { this.stops++; } };
  return { getTracks: () => [track], track };
}

test("Два фрагмента записи образуют один WebM, повторное нажатие не запускает второй микрофон", async () => {
  const media = stream();
  let requests = 0, starts = 0;
  const files = [];
  const capture = createVoiceCapture({
    started() { starts++; },
    finished(file) { files.push(file); },
    failed: assert.fail,
  }, { async getUserMedia(options) {
    requests++;
    assert.deepEqual(options, { audio: true });
    return media;
  } }, BrowserRecorder);
  await Promise.all([capture.start(), capture.start()]);
  capture.stop();
  capture.stop();
  capture.dispose();
  assert.equal(starts, 1);
  assert.equal(requests, 1);
  assert.equal(media.track.stops, 1);
  assert.equal(files.length, 1);
  assert.equal(files[0].name, "answer.webm");
  assert.equal(await files[0].text(), "firstsecond");
});

test("При запрете микрофона и неподдерживаемом браузере есть подсказка о загрузке файла", async () => {
  const problems = [];
  const events = { started: assert.fail, finished: assert.fail, failed: (message) => problems.push(message) };
  const denied = createVoiceCapture(events, {
    async getUserMedia() { throw new DOMException("private message", "NotAllowedError"); },
  }, BrowserRecorder);
  await denied.start();
  await createVoiceCapture(events, null, null).start();
  assert.match(problems[0], /запрещён.*загрузи аудио/);
  assert.match(problems[1], /загрузить готовое аудио/);
  assert.doesNotMatch(problems[0], /private/);
});

test("Уход со страницы до разрешения микрофона выключает запоздалый поток", async () => {
  const media = stream();
  let allow;
  const capture = createVoiceCapture({
    started: assert.fail, finished: assert.fail, failed: assert.fail,
  }, { getUserMedia() { return new Promise((resolve) => { allow = resolve; }); } }, BrowserRecorder);
  const pending = capture.start();
  capture.dispose();
  allow(media);
  await pending;
  assert.equal(media.track.stops, 1);
});

test("Закрытие страницы освобождает микрофон даже после сбоя MediaRecorder", async () => {
  const media = stream();
  class BrokenRecorder extends BrowserRecorder {
    stop() { throw new DOMException("device was disconnected"); }
  }
  const capture = createVoiceCapture({
    started() {}, finished: assert.fail, failed: assert.fail,
  }, { async getUserMedia() { return media; } }, BrokenRecorder);
  await capture.start();
  capture.dispose();
  capture.dispose();
  assert.equal(media.track.stops, 1);
});
