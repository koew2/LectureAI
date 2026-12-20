const names = typeof Intl.DisplayNames === "function"
  ? new Intl.DisplayNames(["ru"], { type: "language" }) : null;

export function languageName(code) {
  if (code === "auto") return "Определить автоматически";
  if (code === "ba") return "Башкирский";
  if (code === "bo") return "Тибетский";
  const name = names?.of(code) || code;
  return name[0].toLocaleUpperCase("ru") + name.slice(1);
}

export function fillLanguages(select, languages, selected, defaultCode = "auto") {
  const others = languages.filter((code) => !["ru", "en", "auto"].includes(code));
  others.sort((a, b) => languageName(a).localeCompare(languageName(b), "ru"));
  const codes = ["auto", "ru", "en", ...others];
  select.replaceChildren(...codes.map((code) => new Option(
    languageName(code), code, code === defaultCode, code === selected,
  )));
}

export function limitText({ max_upload_bytes: bytes, max_audio_seconds: seconds }) {
  const size = bytes % 1048576 === 0 ? (bytes / 1048576) + " МиБ" : bytes.toLocaleString("ru") + " байт";
  const duration = [Math.floor(seconds / 3600), Math.floor(seconds % 3600 / 60), seconds % 60]
    .map((n, i) => n ? n + [" ч", " мин", " с"][i] : "").filter(Boolean).join(" ");
  return "До " + size + " и " + duration + ".";
}

export function clock(value) {
  const seconds = Math.max(0, Math.floor(Number(value) || 0));
  return [Math.floor(seconds / 60), seconds % 60].map((n) => String(n).padStart(2, "0")).join(":");
}

function cueTime(value) {
  const ms = Math.round(value * 1000);
  const parts = [Math.floor(ms / 3600000), Math.floor(ms / 60000) % 60, Math.floor(ms / 1000) % 60];
  return parts.map((n) => String(n).padStart(2, "0")).join(":") + "." + String(ms % 1000).padStart(3, "0");
}

export function canExportVtt(parts) {
  return parts?.length > 0 && parts.every(({ start, end }, i) =>
    Number.isFinite(start) && Number.isFinite(end) && start >= 0 &&
    Math.round(end * 1000) > Math.round(start * 1000) &&
    (!i || Math.round(start * 1000) >= Math.round(parts[i - 1].start * 1000)));
}

export function exportText(transcript, format) {
  if (format === "plain") return transcript.clean_text;
  const parts = transcript.timestamps_json;
  if (format === "timed") return parts.map((part) => clock(part.start) + "  " + part.text).join("\r\n");
  if (format !== "vtt" || !canExportVtt(parts)) throw new Error("Нет интервалов для субтитров");
  return "WEBVTT\n\n" + parts.map(({ start, end, text }) => {
    const cue = text.replace(/\s+/g, " ").trim().replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
    return cueTime(start) + " --> " + cueTime(end) + "\n" + cue;
  }).join("\n\n") + "\n";
}
