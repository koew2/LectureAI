import { clock } from "./lecture-tools.js";

const byId = (id) => document.getElementById(id);
let listeners;

export function canSeek({ start, end }, duration) {
  return Number.isFinite(start) && start >= 0 &&
    (!Number.isFinite(duration) || start < duration) &&
    (end == null || (Number.isFinite(end) && end > start));
}

export function playingCue(parts, time, duration) {
  // Prefer the later speaker if Whisper intervals overlap. Never extend a
  // phrase into silence, or assume where an old cue with no end should stop.
  return parts.findLastIndex((part) =>
    part.start <= time && time < part.end && canSeek(part, duration));
}

export function clearPlayer() {
  listeners?.abort();
  const host = byId("lecture-player");
  const audio = host.querySelector("audio");
  if (audio) {
    audio.pause();
    audio.removeAttribute("src");
    audio.load();
  }
  host.replaceChildren();
}

function button(className, label) {
  const control = document.createElement("button");
  control.type = "button";
  control.className = className;
  control.textContent = label;
  return control;
}

function reveal(control) {
  control.focus({ preventScroll: true });
  const bounds = (control.closest(".segment") || control).getBoundingClientRect();
  const top = byId("lecture-player").getBoundingClientRect().bottom;
  if (bounds.top < top || bounds.bottom > innerHeight) {
    control.scrollIntoView({ block: "center", behavior: "instant" });
  }
}

export function mountPlayer(lecture, audioUrl, showTranscript, startTime) {
  const host = byId("lecture-player");
  // Completion of the summary can refresh the text while the user is listening.
  // Keep the same media element in place, but bind it to the new transcript rows.
  let audio = host.querySelector("audio");
  if (!audio || audio.error || audio.getAttribute("src") !== audioUrl) {
    clearPlayer();
    audio = document.createElement("audio");
    audio.controls = true;
    audio.preload = "metadata";
    audio.setAttribute("aria-label", "Запись лекции");
    audio.src = audioUrl;
    host.append(audio);
  }
  listeners?.abort();
  listeners = new AbortController();
  const { signal } = listeners;
  const message = host.querySelector("p") || document.createElement("p");
  message.className = "notice error";
  message.setAttribute("role", "status");
  const back = host.querySelector("button") || button("text-link", "К конспекту");
  back.hidden = message.hidden = true;
  if (!back.isConnected) host.append(back, message);

  const parts = lecture.transcription.timestamps_json || [];
  const rows = byId("transcript-content").querySelectorAll(".segment");
  const stamps = [];
  let active = -1;
  let origin;

  function highlight(index) {
    if (active === index) return;
    rows[active]?.removeAttribute("aria-current");
    rows[index]?.setAttribute("aria-current", "time");
    active = index;
  }

  function sync() {
    highlight(audio.ended ? -1 : playingCue(parts, audio.currentTime, audio.duration));
  }

  async function playFrom(index) {
    if (!canSeek(parts[index], audio.duration)) return;
    message.hidden = true;
    highlight(index);
    audio.currentTime = parts[index].start;
    try {
      await audio.play();
    } catch (error) {
      if (signal.aborted || audio.error || error.name === "AbortError") return;
      message.textContent = "Нажми кнопку воспроизведения в плеере.";
      message.hidden = false;
    }
  }

  rows.forEach((row, i) => {
    const time = row.querySelector("time");
    if (!canSeek(parts[i], lecture.duration)) {
      time.hidden = true;
      return;
    }
    const label = clock(parts[i].start);
    const stamp = button("cue-time", label);
    stamp.setAttribute("aria-label", "Слушать с " + label);
    stamp.addEventListener("click", () => playFrom(i), { signal });
    time.replaceWith(stamp);
    stamps[i] = stamp;
  });

  const links = lecture.point_segments || [];
  const keyPoints = byId("key-points");
  // A recovered heading-only summary already contains the key points as its list.
  const points = keyPoints.hidden
    ? [...byId("summary-content").querySelectorAll("li")].slice(-links.length)
    : keyPoints.children;
  links.forEach((index, i) => {
    if (!Number.isInteger(index) || !stamps[index] || !points[i]) return;
    const listen = button("cue-original", "Прослушать оригинал");
    listen.title = "Слушать с " + clock(parts[index].start);
    listen.addEventListener("click", () => {
      origin = listen;
      back.hidden = false;
      showTranscript();
      reveal(stamps[index]);
      void playFrom(index);
    }, { signal });
    points[i].append(listen);
  });

  back.addEventListener("click", () => {
    byId("tab-summary").click();
    reveal(origin);
  }, { signal });
  for (const event of ["play", "timeupdate", "seeking", "ended"]) {
    audio.addEventListener(event, sync, { signal });
  }
  audio.addEventListener("seeked", () => {
    sync();
    if (active < 0 || byId("view-transcript").hidden) return;
    const row = rows[active];
    const bounds = row.getBoundingClientRect();
    if (bounds.top < host.getBoundingClientRect().bottom || bounds.bottom > innerHeight) {
      row.scrollIntoView({ block: "center", behavior: "instant" });
    }
  }, { signal });
  audio.addEventListener("error", () => {
    highlight(-1);
    audio.hidden = back.hidden = true;
    message.textContent = "Запись недоступна или её формат не поддерживается браузером.";
    message.hidden = false;
    for (const control of byId("lecture-content").querySelectorAll(".cue-time, .cue-original")) {
      control.disabled = true;
    }
  }, { signal });
  if (!audio.paused || audio.currentTime > 0) sync();
  if (startTime != null) {
    // Only jump to an actual cue. Missing or changed recordings must not silently start at zero.
    const index = parts.findIndex((part) => part.start === startTime);
    const jump = () => {
      if (!stamps[index] || !canSeek(parts[index], audio.duration)) {
        message.textContent = "Этот фрагмент недоступен. Проверь актуальную расшифровку.";
        message.hidden = false;
        return;
      }
      reveal(stamps[index]);
      void playFrom(index);
    };
    if (audio.readyState >= 1) jump();
    else audio.addEventListener("loadedmetadata", jump, { signal, once: true });
  }
}
