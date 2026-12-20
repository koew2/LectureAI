import { clock } from "./lecture-tools.js";

// Relative audio levels from the memory example, sampled at equal intervals.
// The seek control still works before the full MP3 has been downloaded.
const levels = [
  58, 94, 73, 43, 32, 10, 45, 46, 64, 39, 10, 68, 76, 89, 88, 79, 72, 87, 10, 49, 71, 52, 10, 69, 84,
  95, 46, 90, 77, 89, 73, 20, 10, 80, 63, 96, 73, 43, 10, 69, 78, 97, 81, 56, 78, 40, 10, 63, 100, 72,
  94, 43, 13, 10, 86, 87, 90, 80, 15, 86, 66, 58, 13, 22, 70, 89, 61, 31, 10, 36, 76, 72, 97, 92, 30, 10,
];

export function mountSample() {
  const audio = document.getElementById("sample-audio");
  const play = document.getElementById("sample-play");
  const seek = document.getElementById("sample-seek");
  const wave = document.getElementById("sample-wave");
  const counter = document.getElementById("sample-time");
  const error = document.getElementById("sample-error");

  const bars = levels.map(height => {
    const bar = document.createElement("span");
    bar.style.height = height + "%";
    return bar;
  });
  wave.replaceChildren(...bars);

  function sync() {
    const playing = !audio.paused && !audio.ended;
    play.classList.toggle("is-playing", playing);
    play.setAttribute("aria-label", playing ? "Пауза примера" : "Послушать пример лекции");
    if (!Number.isFinite(audio.duration) || audio.duration <= 0) return;
    seek.disabled = !!audio.error;
    seek.max = audio.duration;
    seek.value = audio.currentTime;
    const total = clock(Math.round(audio.duration));
    const current = audio.ended ? total : clock(audio.currentTime);
    seek.setAttribute("aria-valuetext", current + " из " + total);
    counter.textContent = playing || audio.currentTime ? current : total;
    const progress = audio.currentTime / audio.duration;
    bars.forEach((bar, i) => bar.classList.toggle("played", i < progress * bars.length));
  }

  function playbackError() {
    error.textContent = "Не удалось включить аудио. Можно открыть текст примера.";
    error.hidden = false;
    seek.disabled = true;
    sync();
  }
  play.addEventListener("click", async () => {
    if (!audio.paused) return audio.pause();
    error.hidden = true;
    if (audio.error) audio.load();
    if (audio.ended) audio.currentTime = 0;
    try {
      await audio.play();
    } catch (failure) {
      if (failure.name !== "AbortError") playbackError();
    }
  });
  seek.addEventListener("input", () => {
    if (!seek.disabled) audio.currentTime = Number(seek.value);
    sync();
  });
  for (const event of ["loadedmetadata", "durationchange", "timeupdate", "play", "pause", "ended"]) {
    audio.addEventListener(event, sync);
  }
  audio.addEventListener("error", playbackError);
  document.addEventListener("play", (event) => {
    if (event.target !== audio) audio.pause();
  }, true);
  window.addEventListener("pagehide", () => audio.pause());
  document.addEventListener("start-trial", () => audio.pause());
  document.addEventListener("session-started", () => audio.pause());
  sync();
  return audio;
}
