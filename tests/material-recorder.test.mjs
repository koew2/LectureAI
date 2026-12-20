import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { spawnSync } from "node:child_process";
import vm from "node:vm";
import { createRecorder, frameLimit, photoMoment, wavFile } from "../app/web/assets/material-recorder.js";

// Exercise the very same AudioWorklet class with fixed device rates and native block sizes.
function capture(sampleRate, seconds, signal) {
  const script = readFileSync(new URL("../app/web/assets/material-worklet.js", import.meta.url), "utf8");
  const blocks = [];
  let Processor;
  vm.runInNewContext(script, {
    sampleRate,
    registerProcessor(name, value) {
      assert.equal(name, "lecture-mic");
      Processor = value;
    },
    AudioWorkletProcessor: class {
      port = { postMessage: value => blocks.push(value) };
    },
  });
  const mic = new Processor({ processorOptions: { rate: 16000 } });
  for (let i = 0; i < sampleRate * seconds; i += 128) {
    const data = Float32Array.from({ length: Math.min(128, sampleRate * seconds - i) },
      (_, j) => signal((i + j) / sampleRate));
    assert.equal(mic.process([[data]]), true);
  }
  return blocks;
}

test("Диктофон ограничивает длину по времени и байтам с учётом заголовка WAV", () => {
  assert.equal(frameLimit(2, 100000), 32000);
  assert.equal(frameLimit(2, 64043), 31999);
  assert.equal(frameLimit(5, 65470), 32713);
  assert.equal(frameLimit(300, 15), 0);
});

test("Часы снимка отсчитывают только записанные кадры, после остановки учитывают плеер", () => {
  const frames = 26083;
  assert.equal(photoMoment(frames), 1.63);
  assert.equal(photoMoment(frames, 0), 0);
  assert.equal(photoMoment(frames, 0.7568), 0.756);
  assert.equal(photoMoment(frames, 10), 1.63);
  assert.equal(photoMoment(frames, -1), 0);
});

test("Микрофон не переполняет PCM и не теряет отсчёты на границах блоков", () => {
  for (const sampleRate of [16000, 44100, 48000, 96000]) {
    const blocks = capture(sampleRate, 1, t => t < 0.5 ? 2 : -2);
    assert.equal(blocks.length, 25);
    assert.equal(blocks[0].length, 640);
    assert.equal(blocks[0][0], 32767);
    assert.equal(blocks.at(-1).at(-1), -32768);
  }
});

test("Продолжение после перерыва и смены микрофона даёт единый WAV, читаемый FFmpeg", async () => {
  const chunks = [44100, 48000].map(sampleRate =>
    new Blob(capture(sampleRate, 1, t => 0.5 * Math.sin(2 * Math.PI * 440 * t))));
  const file = wavFile(chunks);
  assert.match(file.name, /\.wav$/);
  assert.equal(file.type, "audio/wav");
  assert.equal(file.size, 64044);
  const input = Buffer.from(await file.arrayBuffer());
  const info = spawnSync("ffprobe", ["-v", "error", "-show_entries",
    "stream=codec_name,channels,sample_rate", "-of", "json", "pipe:0"], { input });
  assert.equal(info.status, 0, info.stderr?.toString());
  const [stream] = JSON.parse(info.stdout).streams;
  assert.equal(stream.codec_name, "pcm_s16le");
  assert.equal(stream.sample_rate, "16000");
  assert.equal(stream.channels, 1);
  const pcm = spawnSync("ffmpeg", ["-v", "error", "-xerror", "-i", "pipe:0",
    "-f", "s16le", "pipe:1"], { input });
  assert.equal(pcm.status, 0, pcm.stderr?.toString());
  assert.deepEqual(pcm.stdout, input.subarray(44));
  assert.equal(photoMoment(pcm.stdout.length / 2), 2);
});

test("При сбое IndexedDB диктофон восстанавливает запись и фото только владельцу", async t => {
  const picture = new File(["photo"], "Доска.jpg");
  const chunk = new Blob([new Int16Array([12, 34, 56])]);
  // Simulate first a quota error, then a refusal to open, then a storage recovery.
  let blocked = false, writable = false;
  let entries = new Map([[0, [{ seconds: 0, file: picture }]], [1, chunk]]);
  const db = {
    close() {},
    transaction(_, mode) {
      const staged = new Map(entries);
      const tx = {
        error: new Error("quota"),
        objectStore: () => ({
          getAll: () => ({ result: [...staged.values()] }),
          put(value, [, key]) { staged.set(key, value); return {}; },
          delete() { staged.clear(); return {}; },
        }),
      };
      queueMicrotask(() => {
        if (mode === "readwrite" && !writable) return tx.onabort();
        entries = staged;
        tx.oncomplete();
      });
      return tx;
    },
  };
  function element() {
    return {
      dataset: {},
      append() {}, replaceChildren() {}, setAttribute() {}, addEventListener() {},
      querySelectorAll: () => [], pause() {}, load() {},
      hasAttribute(name) { return name in this; },
      removeAttribute(name) { delete this[name]; },
      getContext: () => ({ clearRect() {}, fillRect() {} }),
    };
  }
  const globals = {
    window: new EventTarget(),
    document: { createElement: element },
    getComputedStyle: () => ({ color: "black" }),
    IDBKeyRange: { bound: () => ({}) },
    indexedDB: {
      open() {
        if (blocked) throw new Error("unavailable");
        const request = { result: db };
        queueMicrotask(() => request.onsuccess());
        return request;
      },
    },
  };
  for (const [name, value] of Object.entries(globals)) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, name);
    Object.defineProperty(globalThis, name, { value, configurable: true });
    t.after(() => previous ? Object.defineProperty(globalThis, name, previous) : delete globalThis[name]);
  }

  let file, published = false;
  const recorder = createRecorder({
    root: element(),
    onReady(value) { file = value; },
    onClear() { file = null; },
    onError: assert.fail,
    hasLecture: async () => published,
  });
  const params = { userId: "owner", photosEnabled: true, maxSeconds: 100, maxBytes: 64000 };
  await recorder.open(params);
  const original = await file.arrayBuffer();
  const quote = { id: "0506e5cb-17de-46ac-bf9f-6bed5687ba0f", minutes: 1 };
  const saving = recorder.submit(draft => draft.remember(quote, true));
  blocked = true;
  await recorder.open({ ...params, userId: "another" });
  await saving;
  assert.equal(recorder.hasDraft, false);
  assert.equal(file, null);
  await recorder.open(params);
  assert.deepEqual(await file.arrayBuffer(), original);
  assert.equal(await recorder.photos[0].file.text(), "photo");
  let receipt;
  await recorder.submit(async draft => { receipt = draft.receipt; });
  assert.equal(receipt.id, quote.id);
  assert.equal(receipt.photosSent, true);
  blocked = false;
  writable = true;
  await recorder.open(params);
  assert.equal(entries.get(-1).id, quote.id);
  assert.equal(entries.get(0)[0].file.name, "Доска.jpg");
  assert.deepEqual(await entries.get(1).arrayBuffer(), await chunk.arrayBuffer());
  published = true;
  await recorder.open(params);
  assert.equal(recorder.hasDraft, false);
  assert.equal(recorder.photos.length, 0);
  assert.equal(entries.size, 0);
  recorder.close();
});
