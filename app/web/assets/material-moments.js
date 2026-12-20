import { clock } from "./lecture-tools.js";
import { button, node } from "./study-tools.js";
import { canSeek } from "./player.js?v=1";

// Recompute against the current transcript every time. Segment indices are not stable.
export function locatePhoto(parts, seconds, duration) {
  const limit = Number.isFinite(duration) && duration > 0 ? duration : Infinity;
  const time = Math.min(limit, Math.max(0, seconds));
  let best = { index: -1, start: Math.max(0, time - 4), end: Math.min(limit, time + 8) };
  let distance = 8;
  parts.forEach((part, index) => {
    if (!canSeek(part, limit)) return;
    const start = part.start;
    const next = parts[index + 1]?.start;
    const fallbackEnd = Number.isFinite(next) && next > start ? next : start + 8;
    const end = Math.min(limit, part.end ?? Math.min(fallbackEnd, start + 12));
    const gap = Math.max(0, start - time, time - end);
    if (gap < distance || (gap === distance && start <= time)) {
      best = { index, start, end };
      distance = gap;
    }
  });
  return best;
}

export function sendPhoto(api, id, { file, seconds }) {
  const data = new FormData();
  data.set("file", file);
  return api("/materials/" + id + "/photo?seconds=" + (Math.floor(seconds * 1000) / 1000), { method: "POST", body: data });
}

export function mountMoments({ lecture, api, json, showTranscript }) {
  const host = document.getElementById("material-moments");
  const audio = document.querySelector("#lecture-player audio");
  const transcript = document.getElementById("transcript-content");
  const segments = transcript.querySelectorAll(".segment");
  const path = "/materials/" + lecture.id;
  const controller = new AbortController();
  const { signal } = controller;
  const urls = [];
  let stopAt;
  let frame;
  let snapshotTime = 0;
  let marks = [];
  let photos = [];
  const details = node("details");
  const counter = node("summary", "Закладки и фото");
  const tools = node("form", undefined, "moment-tools");
  const label = node("input");
  label.placeholder = "Название закладки";
  label.setAttribute("aria-label", label.placeholder);
  label.maxLength = 120;
  const add = node("button", "Добавить закладку", "button outline small");
  add.type = "submit";
  const pick = node("input");
  pick.type = "file";
  pick.hidden = true;
  pick.accept = ".jpg,.jpeg,.png,.webp";
  const attach = button("Прикрепить фото", () => {
    snapshotTime = audio.currentTime;
    pick.value = "";
    pick.click();
  });
  const alert = node("p", "", "notice");
  alert.setAttribute("role", "status");
  const list = node("ol", undefined, "moment-list");
  const index = node("div", undefined, "moment-strip");
  tools.append(label, add);
  if (lecture.features.photos) tools.append(attach, pick);
  details.append(counter, tools, alert, list);
  host.replaceChildren(details, index);
  host.hidden = false;

  function status(text = "", failed = false) {
    alert.hidden = !text;
    alert.textContent = text;
    alert.classList.toggle("error", failed);
  }
  function failed(error) {
    if (signal.aborted) return;
    details.open = true;
    const message = typeof error.detail === "string" && /[а-я]/i.test(error.detail) ? error.detail : error.message;
    status(message, true);
  }
  async function play(seconds, end) {
    try {
      if (audio.error) throw audio.error;
      stopAt = end;
      audio.currentTime = seconds;
      await audio.play();
      if (!signal.aborted && stopAt != null) checkEnd();
    } catch (error) {
      stopAt = null;
      if (signal.aborted || error.name === "AbortError") return;
      details.open = true;
      status(audio.error ? "Не удалось открыть аудио." : "Запусти воспроизведение в плеере.", true);
    }
  }
  function checkEnd() {
    cancelAnimationFrame(frame);
    if (stopAt == null || audio.paused) return;
    if (audio.currentTime >= stopAt) {
      stopAt = null;
      audio.pause();
    } else frame = requestAnimationFrame(checkEnd);
  }
  // The media event also fires if the tab is backgrounded and animation frames stop.
  audio.addEventListener("timeupdate", checkEnd, { signal });
  audio.addEventListener("pause", () => { stopAt = null; }, { signal });
  host.closest("#lecture-content").addEventListener("click", event => {
    if (event.target.closest(".cue-time, .cue-original, audio")) stopAt = null;
  }, { signal, capture: true });

  function counts() {
    counter.textContent = "Закладки (" + marks.length + ")" +
      (lecture.features.photos ? " и фото (" + photos.length + ")" : "");
    attach.disabled = photos.length >= 20;
  }
  function bookmarks() {
    counts();
    list.replaceChildren();
    for (const mark of marks.sort((a, b) => a.seconds - b.seconds)) {
      const row = node("li");
      const title = clock(mark.seconds) + " · " + (mark.label || "Важный момент");
      const remove = button("Убрать", async () => {
        remove.disabled = true;
        try {
          await api(path + "/bookmarks/" + mark.id, { method: "DELETE", signal });
          marks = marks.filter(entry => entry.id !== mark.id);
          bookmarks();
          status();
        } catch (error) { failed(error); remove.disabled = false; }
      }, "text-link");
      remove.setAttribute("aria-label", "Убрать закладку " + title);
      row.append(button(title, () => play(mark.seconds), "text-link"), remove);
      list.append(row);
    }
  }
  function snapshot(photo) {
    const interval = locatePhoto(lecture.transcription.timestamps_json, photo.seconds, lecture.duration);
    const target = segments[interval.index] || transcript;
    const figure = node("figure", undefined, "moment-photo");
    const caption = node("figcaption");
    const time = clock(photo.seconds);
    const image = node("img");
    image.alt = "Снимок в " + time;
    const link = node("a");
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.title = "Открыть фото крупно";
    link.append(image);
    const listen = () => {
      showTranscript();
      figure.scrollIntoView({ block: "center", behavior: "instant" });
      void play(interval.start, interval.end);
    };
    const cue = button("Слушать " + clock(interval.start) + " – " + clock(interval.end), listen, "text-link");
    caption.append(node("strong", "Фото · " + time), cue);
    const recognized = node("details");
    recognized.append(node("summary", "Текст на снимке"), node("p", photo.text || "Текст не распознан. Открой снимок крупнее."));
    caption.append(recognized);
    figure.append(link, caption);
    target.append(figure);
    const preview = button("Фото · " + time, listen, "moment-preview");
    index.append(preview);
    async function load() {
      try {
        const blob = await api(path + "/photos/" + photo.id, { download: true, signal });
        if (signal.aborted) return;
        const url = URL.createObjectURL(blob);
        urls.push(url);
        link.href = image.src = url;
        const thumb = image.cloneNode();
        thumb.alt = "";
        preview.prepend(thumb);
      } catch {
        if (!signal.aborted) caption.append(button("Загрузить снимок снова", event => {
          event.currentTarget.remove();
          void load();
        }, "text-link"));
      }
    }
    void load();
  }
  tools.addEventListener("submit", async event => {
    event.preventDefault();
    add.disabled = true;
    try {
      const mark = await api(path + "/bookmarks", {
        ...json({ seconds: audio.currentTime, label: label.value }), signal,
      });
      if (signal.aborted) return;
      marks.push(mark);
      label.value = "";
      bookmarks();
      status("Закладка добавлена в " + clock(mark.seconds) + ".");
    } catch (error) { failed(error); }
    finally { add.disabled = false; }
  });
  pick.addEventListener("change", async () => {
    const file = pick.files[0];
    if (!file) return;
    attach.disabled = true;
    status("Распознаём текст на снимке…");
    try {
      const photo = await sendPhoto(api, lecture.id, { file, seconds: snapshotTime });
      if (signal.aborted) return;
      if (!photos.some(item => item.id === photo.id)) { photos.push(photo); snapshot(photo); }
      status("Снимок сохранён в " + clock(photo.seconds) + ".");
    } catch (error) { failed(error); }
    finally { counts(); }
  });
  async function load() {
    add.disabled = attach.disabled = true;
    status("Загружаем отметки…");
    try {
      const data = await api(path + "/moments", { signal });
      if (signal.aborted) return;
      marks = data.bookmarks;
      photos = data.photos;
      bookmarks();
      photos.forEach(snapshot);
      add.disabled = false;
      status();
    } catch (error) {
      failed(error);
      if (!signal.aborted) alert.append(button("Повторить", load, "text-link"));
    }
  }
  void load();
  return () => {
    controller.abort();
    cancelAnimationFrame(frame);
    urls.forEach(url => URL.revokeObjectURL(url));
    host.replaceChildren();
    host.hidden = true;
  };
}

export function mountPhotoSource(id, api) {
  const panel = node("details", undefined, "moment-source");
  const caption = node("summary", "Сверить текст со снимком");
  const hint = node("small", "На схемах и рукописных записях возможны ошибки распознавания. Проверь формулы, имена и числа по снимку.");
  const status = node("p", "", "muted");
  const controller = new AbortController();
  const { signal } = controller;
  let url;
  let loading = false;
  panel.append(caption, hint, status);
  document.getElementById("transcript-content").prepend(panel);
  panel.addEventListener("toggle", async () => {
    if (!panel.open || loading || url) return;
    loading = true;
    status.textContent = "Загружаем снимок…";
    try {
      const blob = await api("/materials/" + id + "/image", { download: true, signal });
      if (signal.aborted) return;
      url = URL.createObjectURL(blob);
      const full = node("a");
      full.href = url;
      full.target = "_blank";
      full.rel = "noopener noreferrer";
      const image = node("img");
      image.alt = "Открыть исходный снимок крупнее";
      image.src = url;
      full.append(image);
      status.replaceWith(full);
    } catch {
      status.textContent = "Не удалось показать фото. Закрой и открой снимок ещё раз.";
    } finally { loading = false; }
  }, { signal });
  return () => {
    controller.abort();
    if (url) URL.revokeObjectURL(url);
    panel.remove();
  };
}
