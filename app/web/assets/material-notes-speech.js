import { button, node } from "./study-tools.js";

// Short utterances avoid browser length limits. A chunk always belongs to
// exactly one paragraph so that the spoken passage can be followed visually.
export function speechChunks(blocks) {
  const chunks = [];
  blocks.forEach(({ text, table }, index) => {
    let remaining = (table?.reading || text).trim();
    while (remaining) {
      let end = remaining.length;
      if (end > 160) {
        const head = remaining.slice(0, 160);
        const stop = Math.max(...[". ", "! ", "? ", "… "].map((s) => head.lastIndexOf(s)));
        end = stop >= 0 ? stop + 1 : head.lastIndexOf(" ");
        if (end < 1) end = /[\uD800-\uDBFF]$/.test(head) ? 159 : 160;
      }
      chunks.push({ text: remaining.slice(0, end), index });
      remaining = remaining.slice(end).trimStart();
    }
  });
  return chunks;
}

export function createSpeech(control, panel, readout, signal) {
  const synth = window.speechSynthesis;
  const voices = node("select");
  voices.setAttribute("aria-label", "Голос для чтения");
  const stop = button("Стоп", reset, "text-link");
  const warning = node("small");
  warning.setAttribute("role", "status");
  const remote = node("input");
  remote.type = "checkbox";
  const consent = node("label");
  consent.append(remote, " Разрешить сетевые голоса. При чтении текст получит сервис браузера.");
  panel.append(voices, stop, warning, consent);
  let queue = [];
  let position = 0;
  let paused = false;
  let active;
  let row;
  let available = [];

  function populate() {
    if (!synth || !window.SpeechSynthesisUtterance || (queue.length && !paused)) return;
    const language = readout().language.split("-")[0].toLowerCase();
    const all = synth.getVoices();
    const last = available[voices.selectedIndex - 1]?.voiceURI;
    available = all.filter((voice) => voice.localService || remote.checked);
    consent.hidden = !all.some((voice) => !voice.localService);
    const local = available.find((v) => v.localService && v.lang.toLowerCase().split("-")[0] === language);
    const names = available.map((v) => new Option(v.name + (v.localService ? "" : " (сеть)")));
    voices.replaceChildren(new Option("Выбрать голос"), ...names);
    const selected = available.find((v) => v.voiceURI === last) || local;
    voices.selectedIndex = available.indexOf(selected) + 1;
    voices.disabled = !available.length;
    warning.textContent = voices.selectedIndex ? "" : all.length
      ? "На устройстве нет голоса для этого языка. Выбери другой голос или установи нужный в системе."
      : "Голоса пока недоступны. Проверь настройки озвучивания на устройстве.";
  }

  function reset() {
    const reading = queue.length;
    queue = [];
    active = undefined;
    paused = false;
    position = 0;
    control.textContent = "Слушать";
    panel.hidden = true;
    row?.classList.remove("note-reading");
    voices.disabled = remote.disabled = false;
    if (reading) {
      synth.cancel();
      if (synth.paused) synth.resume();
    }
  }

  function failed() {
    reset();
    panel.hidden = false;
    warning.textContent = "Браузер не смог прочитать текст. Выбери другой голос или попробуй снова.";
  }

  function speak() {
    if (position === queue.length) return reset();
    const chunk = queue[position];
    const utterance = new SpeechSynthesisUtterance(chunk.text);
    utterance.voice = available[voices.selectedIndex - 1];
    utterance.lang = utterance.voice.lang;
    active = utterance;
    row?.classList.remove("note-reading");
    row = readout().rowAt(chunk.index);
    row?.classList.add("note-reading");
    utterance.onerror = () => {
      if (active !== utterance) return;
      // Some mobile engines cancel the current utterance on pause.
      if (paused) active = undefined;
      else failed();
    };
    utterance.onend = () => {
      if (active !== utterance) return;
      active = undefined;
      position++;
      if (!paused) speak();
    };
    try { synth.speak(utterance); } catch { failed(); }
  }

  function toggle() {
    const opening = panel.hidden;
    panel.hidden = false;
    if (!synth || !window.SpeechSynthesisUtterance) {
      voices.hidden = consent.hidden = true;
      stop.textContent = "Закрыть";
      warning.textContent = "Браузер не поддерживает озвучивание. Открой конспект в другом браузере.";
      return;
    }
    if (queue.length && !paused) {
      paused = true;
      synth.pause();
      voices.disabled = remote.disabled = false;
      control.textContent = "Продолжить";
      return;
    }
    if (opening) {
      // Never reuse a network voice for another version of the text.
      remote.checked = false;
      available = [];
      populate();
    }
    if (!voices.selectedIndex || !available.length) return;
    document.querySelector("#lecture-player audio")?.pause();
    control.textContent = "Пауза";
    warning.textContent = "";
    voices.disabled = remote.disabled = true;
    if (paused) {
      paused = false;
      if (active && active.voice.voiceURI !== available[voices.selectedIndex - 1].voiceURI) {
        // A voice is fixed for the lifetime of an utterance. Restart just the
        // current phrase when the reader explicitly changes it during a pause.
        active = undefined;
        synth.cancel();
      }
      synth.resume();
      if (!active) speak();
      return;
    }
    queue = speechChunks(readout().blocks);
    speak();
  }

  remote.addEventListener("change", populate);
  voices.addEventListener("change", () => { warning.textContent = ""; });
  synth?.addEventListener?.("voiceschanged", populate, { signal });
  document.addEventListener("play", (event) => {
    if (event.target.closest?.("#lecture-player")) reset();
  }, { capture: true, signal });
  window.addEventListener("pagehide", reset, { signal });
  signal.addEventListener("abort", reset, { once: true });
  return { toggle, reset };
}
