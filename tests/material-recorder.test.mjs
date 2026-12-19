import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { spawnSync } from "node:child_process";
import vm from "node:vm";
import { frameLimit, photoMoment, wavFile } from "../app/web/assets/material-recorder.js";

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
