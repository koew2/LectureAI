import { attemptId } from "./study-tools.js";
import { clock } from "./lecture-tools.js";
import { button, node } from "./study-tools.js";

const rate = 16000;
const headerSize = 44;
const volatileDrafts = new Map();

function warnBeforeExit(event) {
  event.preventDefault();
  event.returnValue = true;
}

function forgetVolatileDraft(owner) {
  volatileDrafts.delete(owner);
  if (!volatileDrafts.size) window.removeEventListener("beforeunload", warnBeforeExit);
}

export function frameLimit(maxSeconds, maxBytes) {
  return Math.max(0, Math.floor(Math.min(maxSeconds * rate,
    (Math.min(maxBytes, 2 ** 32 - 1) - headerSize) / 2)));
}

// Measure photographs on the same timeline as the uploaded WAV, including after a reload.
export function photoMoment(frames, playhead = Infinity) {
  return Math.max(0, Math.floor(Math.min(frames / rate, playhead) * 1000) / 1000);
}

export function wavFile(chunks) {
  const size = chunks.reduce((n, chunk) => n + chunk.size, 0);
  const bytes = new Uint8Array(headerSize);
  const view = new DataView(bytes.buffer);
  const ascii = new TextEncoder();
  bytes.set(ascii.encode("RIFF"));
  bytes.set(ascii.encode("WAVEfmt "), 8);
  bytes.set(ascii.encode("data"), 36);
  view.setUint32(4, size + 36, true);
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true); // linear PCM
  view.setUint16(22, 1, true);
  view.setUint32(24, rate, true);
  view.setUint32(28, rate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  view.setUint32(40, size, true);
  const stamp = new Date().toLocaleString("ru-RU").replaceAll(":", "-");
  return new File([bytes, ...chunks], "Лекция " + stamp + ".wav", { type: "audio/wav" });
}

function database() {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open("lectureai-recorder", 1);
    request.onupgradeneeded = () => request.result.createObjectStore("parts");
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

// Negative key for the server receipt, zero for photos and positive indices for PCM chunks.
function transaction(db, mode, action) {
  return new Promise((resolve, reject) => {
    const tx = db.transaction("parts", mode);
    let request;
    try {
      request = action(tx.objectStore("parts"));
    } catch (error) {
      // A synchronous error midway through restoring a draft must roll back
      // the entire replacement, including the first delete.
      tx.abort();
      reject(error);
      return;
    }
    tx.oncomplete = () => resolve(request.result);
    tx.onabort = () => reject(tx.error);
  });
}

function lockDraft(owner) {
  if (!navigator.locks) return Promise.resolve(() => {});
  return new Promise((resolve, reject) => {
    const released = navigator.locks.request("lectureai-recorder:" + owner, { ifAvailable: true }, lock => {
      if (!lock) return resolve(null);
      return new Promise(unlock => resolve(() => { unlock(); return released; }));
    });
    released.catch(reject);
  });
}

function stopTracks(stream) {
  stream?.getTracks().forEach(track => track.stop());
}

function permissionError(error, camera = false) {
  const device = camera ? "камере" : "микрофону";
  return ["NotAllowedError", "SecurityError"].includes(error.name)
    ? "Нет доступа к " + device + ". Разреши доступ в настройках сайта и попробуй снова."
    : "Не удалось подключиться к " + device + ". Проверь устройство и попробуй снова.";
}

function recording({ root, onReady, onClear, onError, hasLecture }, {
  userId, maxSeconds, maxBytes, photosEnabled, maxPhotos = 20, maxPhotoBytes = 12 * 1024 ** 2,
}) {
  const owner = String(userId);
  const limit = frameLimit(maxSeconds, maxBytes);
  let db, range, lock, storageFailed = false;
  const writes = new Set();
  let closed = false, busy = false, phase = "loading";
  let chunks = [], pending = [], frames = 0, photos = [];
  let mic = null, camera = null, readingPhoto = false, chosenTime;
  let previewFile = null, offeredFile = null;
  let uploadKey = null, receipt = null, transfer = Promise.resolve();
  const panel = node("div", undefined, "lecture-recorder");
  const heading = node("div", undefined, "recorder-heading");
  const status = node("strong");
  status.setAttribute("role", "status");
  const timer = node("span");
  timer.setAttribute("role", "timer");
  const wave = node("canvas");
  wave.width = 528;
  wave.height = 96;
  wave.setAttribute("aria-hidden", "true");
  const peaks = new Float32Array(66);
  const drawing = wave.getContext("2d");
  const controls = node("div", undefined, "recorder-row");
  const start = button("Начать запись", () => phase === "recording" ? pause() : begin());
  const stop = button("Остановить", finish);
  const cancel = button("Отменить", pause);
  const preview = node("audio");
  preview.controls = true;
  preview.setAttribute("aria-label", "Прослушать запись");
  const download = node("a", "Скачать WAV", "text-link");
  const reset = button("Стереть черновик", () => {
    if (confirm("Стереть запись и снимки из черновика на этом устройстве?")) void clear();
  }, "text-link");
  const hint = node("small");
  const storage = node("small");
  storage.setAttribute("role", "status");
  const images = node("div", undefined, "recorder-images");
  const actions = node("div", undefined, "recorder-row");
  const pick = node("input");
  pick.type = "file";
  pick.hidden = true;
  pick.accept = ".jpg,.jpeg,.png,.webp";
  const choose = button("Фото из файла", () => {
    chosenTime = moment();
    pick.click();
  });
  pick.onchange = () => {
    const file = pick.files[0];
    pick.value = "";
    if (file) void addPhoto(file, chosenTime ?? moment());
    chosenTime = undefined;
  };
  pick.oncancel = () => { chosenTime = undefined; };
  const show = button("Открыть камеру", openCamera);
  const video = node("video");
  video.autoplay = video.muted = video.playsInline = true;
  video.onloadeddata = render;
  const capture = button("Сделать снимок", takePicture);
  const hide = button("Закрыть камеру", closeCamera, "text-link");
  const gallery = node("div", undefined, "recorder-gallery");
  const photoHint = node("small");
  heading.append(status, timer, wave);
  controls.append(start, stop, cancel, download, reset);
  actions.append(show, capture, hide, choose, pick);
  images.append(video, actions, photoHint, gallery);
  panel.append(heading, preview, controls, hint, storage, images);
  root.replaceChildren(panel);
  root.hidden = false;

  function render() {
    const ready = phase === "ready" || phase === "restored";
    const live = phase === "recording";
    const waiting = phase === "waiting";
    const paused = phase === "paused";
    panel.dataset.phase = phase;
    panel.inert = busy;
    status.textContent = {
      loading: "Ищем черновик…", idle: "Диктофон", waiting: "Подключаем микрофон…",
      recording: "Идёт запись", paused: "Пауза", ready: "Запись готова", restored: "Черновик восстановлен",
    }[phase];
    timer.textContent = clock(frames / rate);
    wave.hidden = ready;
    start.hidden = waiting || phase === "loading" || (!live && frames >= limit);
    start.disabled = readingPhoto && !live;
    start.textContent = live ? "Пауза" : frames ? "Продолжить запись" : "Начать запись";
    stop.hidden = !live && !paused;
    stop.disabled = readingPhoto;
    cancel.hidden = !waiting;
    preview.hidden = download.hidden = reset.hidden = !ready;
    reset.disabled = readingPhoto;
    hint.textContent = receipt?.quote && receipt.photosSent
      ? "Черновик сохранён до подтверждения. Нажми «Рассчитать стоимость», чтобы вернуться к оформлению."
      : receipt
      ? "Аудио уже отправлено. Повтори отправку для сохранения снимков. Дозапись создаст новую лекцию."
      : frames >= limit
      ? "Достигнут лимит записи. Отправь её на обработку или скачай файл."
      : "До " + clock(limit / rate) + ". Черновик сохраняется в этом браузере до отправки.";
    hint.hidden = storageFailed || phase === "loading";
    images.hidden = (!photosEnabled && !photos.length) || !frames || waiting;
    actions.hidden = !photosEnabled;
    show.hidden = !!camera;
    capture.hidden = hide.hidden = !camera;
    video.hidden = !camera?.stream;
    capture.disabled = !video.videoWidth || !camera?.stream;
    choose.hidden = !!camera;
    show.disabled = choose.disabled = readingPhoto || photos.length >= maxPhotos;
    photoHint.textContent = !photosEnabled
      ? "Сейчас можно отправить только аудио. Скачай снимки по нажатию и убери их из черновика."
      : photos.length >= maxPhotos ? "Добавлено " + maxPhotos + " фото."
      : preview.hidden ? "Снимок привяжется к текущему моменту записи."
      : "Для привязки снимка выбери нужный момент в плеере.";
    // Keep the form locked until the last photo is ready, including on an automatic stop.
    const complete = ready && !closed && !readingPhoto && (photosEnabled || !photos.length);
    const file = complete ? previewFile : null;
    if (file !== offeredFile) {
      offeredFile = file;
      if (file) onReady(file);
      else onClear();
    }
  }

  function displaySignal(samples) {
    const elapsed = clock(frames / rate);
    if (elapsed !== timer.textContent) timer.textContent = elapsed;
    let peak = 0;
    for (const sample of samples) peak = Math.max(peak, Math.abs(sample));
    peaks.copyWithin(0, 1);
    peaks[peaks.length - 1] = Math.sqrt(peak / 32768);
    drawing.clearRect(0, 0, wave.width, wave.height);
    drawing.fillStyle = getComputedStyle(wave).color;
    peaks.forEach((value, i) => {
      const height = Math.max(4, value * wave.height);
      drawing.fillRect(i * 8, (wave.height - height) / 2, 4, height);
    });
  }

  function preserveDraft() {
    if (!frames || !storageFailed) return;
    volatileDrafts.set(owner, { chunks, photos, frames, uploadKey, receipt, lock });
    window.addEventListener("beforeunload", warnBeforeExit);
  }

  function backupError() {
    storageFailed = true;
    preserveDraft();
    storage.textContent = "Черновик доступен до перезагрузки этой вкладки. Скачай WAV после записи.";
    if (!closed) render();
  }

  function persist(action) {
    if (!db || storageFailed) return;
    const write = transaction(db, "readwrite", action).catch(backupError);
    writes.add(write);
    write.then(() => writes.delete(write));
    return write;
  }

  function savePhotos() {
    if (receipt) receipt.photosSent = false;
    persist(store => {
      if (receipt) store.put(receipt, [owner, -1]);
      return store.put(photos, [owner, 0]);
    });
  }

  async function sendDraft(send) {
    // Persist the attempt before the network call, including an interrupted first response.
    if (!uploadKey) {
      uploadKey = { request: attemptId(), frames };
      await persist(store => store.put(uploadKey, [owner, -2]));
    }
    return send({ request: uploadKey.request, receipt, photos: [...photos], remember, clear });
  }

  async function remember(result, photosSent = false) {
    receipt = result ? { id: result.id, quote: result.minutes != null, frames, photosSent } : null;
    if (!closed) render();
    const key = [owner, -1];
    await persist(store => receipt ? store.put(receipt, key) : store.delete(key));
  }

  function flush() {
    if (!pending.length) return;
    const chunk = new Blob(pending);
    pending = [];
    chunks.push(chunk);
    persist(store => store.put(chunk, [owner, chunks.length]));
  }

  function receive({ data }) {
    const samples = data.subarray(0, limit - frames);
    pending.push(samples);
    const first = !frames;
    frames += samples.length;
    if (receipt) void remember(null);
    if (uploadKey) {
      uploadKey = null;
      persist(store => store.delete([owner, -2]));
    }
    if (first) {
      preserveDraft();
      render();
    }
    displaySignal(samples);
    if (pending.length >= 25) flush();
    if (frames >= limit) finish();
  }

  function disconnect() {
    const current = mic;
    mic = null;
    if (current?.processor) current.processor.port.onmessage = null;
    stopTracks(current?.stream);
    current?.context?.close().catch(() => {});
    flush();
  }

  function pause() {
    disconnect();
    phase = preview.hasAttribute("src") ? "ready" : frames ? "paused" : "idle";
    if (!frames) closeCamera();
    render();
  }

  async function begin() {
    if (closed || busy || mic || frames >= limit) return;
    if (!navigator.mediaDevices?.getUserMedia || !window.AudioWorkletNode) {
      onError("Для записи открой сайт по HTTPS или на localhost в современном браузере.");
      return;
    }
    const previous = phase;
    preview.pause();
    const current = mic = {};
    phase = "waiting";
    render();
    try {
      const context = current.context = new AudioContext();
      await context.resume();
      if (mic !== current) return;
      const stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1 } });
      if (mic !== current) return stopTracks(stream);
      current.stream = stream;
      await context.audioWorklet.addModule(new URL("./material-worklet.js", import.meta.url));
      if (mic !== current) return;
      const processor = current.processor = new AudioWorkletNode(context, "lecture-mic", {
        channelCount: 1, channelCountMode: "explicit", processorOptions: { rate },
      });
      const interrupt = () => {
        if (mic !== current) return;
        pause();
        onError("Микрофон отключился. Проверь устройство и продолжи запись.");
      };
      const track = stream.getAudioTracks()[0];
      track.onended = track.onmute = processor.onprocessorerror = interrupt;
      context.onstatechange = () => { if (context.state !== "running") interrupt(); };
      if (track.readyState !== "live" || context.state !== "running") return interrupt();
      processor.port.onmessage = receive;
      current.input = context.createMediaStreamSource(stream);
      current.input.connect(processor).connect(context.destination);
      clearPreview();
      phase = "recording";
      render();
    } catch (error) {
      if (mic !== current) return;
      disconnect();
      phase = previous;
      render();
      onError(permissionError(error));
    }
  }

  function clearPreview() {
    if (!preview.hasAttribute("src")) return;
    previewFile = null;
    preview.pause();
    URL.revokeObjectURL(preview.src);
    preview.removeAttribute("src");
    preview.load();
    download.removeAttribute("href");
  }

  function finish() {
    disconnect();
    if (!frames) {
      pause();
      onError("Запись пока пустая. Включи микрофон и попробуй снова.");
      return;
    }
    previewFile = wavFile(chunks);
    phase = "ready";
    preview.src = download.href = URL.createObjectURL(previewFile);
    download.download = previewFile.name;
    render();
  }

  function moment() {
    return photoMoment(frames, preview.hidden ? Infinity : preview.currentTime);
  }

  async function openCamera() {
    if (camera || busy || closed) return;
    const current = camera = {};
    render();
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: { ideal: "environment" }, width: { ideal: 1920 } },
      });
      if (camera !== current) return stopTracks(stream);
      stream.getVideoTracks()[0].onended = () => {
        if (camera === current) closeCamera();
      };
      current.stream = video.srcObject = stream;
      render();
      await video.play();
    } catch (error) {
      if (camera !== current) return;
      closeCamera();
      onError(permissionError(error, true));
    }
  }

  function closeCamera() {
    stopTracks(camera?.stream);
    camera = null;
    video.srcObject = null;
    render();
  }

  function takePicture() {
    const seconds = moment();
    const canvas = node("canvas");
    canvas.width = video.videoWidth;
    canvas.height = video.videoHeight;
    canvas.getContext("2d").drawImage(video, 0, 0);
    closeCamera();
    readingPhoto = true;
    render();
    canvas.toBlob(blob => {
      if (closed) return;
      readingPhoto = false;
      if (blob) void addPhoto(new File([blob], "Снимок.jpg", { type: blob.type }), seconds);
      else {
        render();
        onError("Не удалось сделать снимок. Попробуй ещё раз.");
      }
    }, "image/jpeg", .91);
  }

  function clearGallery() {
    for (const img of gallery.querySelectorAll("img")) URL.revokeObjectURL(img.src);
    gallery.replaceChildren();
  }

  function showPhotos() {
    clearGallery();
    photos.sort((a, b) => a.seconds - b.seconds);
    for (const photo of photos) {
      const item = node("div");
      const img = node("img");
      img.alt = photo.file.name;
      img.src = URL.createObjectURL(photo.file);
      const label = clock(photo.seconds);
      const link = node("a");
      link.href = img.src;
      link.download = photo.file.name;
      link.setAttribute("aria-label", "Скачать фото в " + label);
      link.append(img, node("span", label));
      const remove = button("×", () => {
        photos = photos.filter(p => p !== photo);
        savePhotos();
        showPhotos();
      }, "button");
      remove.setAttribute("aria-label", "Убрать фото в " + label);
      item.append(link, remove);
      gallery.append(item);
    }
    render();
  }

  async function addPhoto(file, seconds) {
    if (closed || busy || !photosEnabled || photos.length >= maxPhotos || readingPhoto) return;
    if (!file.size || file.size > maxPhotoBytes || !/\.(jpe?g|png|webp)$/i.test(file.name)) {
      render();
      const maximum = (maxPhotoBytes / 1024 ** 2).toLocaleString("ru-RU");
      onError("Выбери фото JPG, PNG или WebP до " + maximum + " МиБ.");
      return;
    }
    readingPhoto = true;
    render();
    try {
      // Snapshot the contents. A file handle can expire before the next browser session.
      const copy = new File([await file.arrayBuffer()], file.name, { type: file.type });
      const bitmap = await createImageBitmap(copy);
      const pixels = bitmap.width * bitmap.height;
      bitmap.close();
      if (closed || busy) return;
      if (pixels > 24_000_000) {
        onError("Разрешение снимка больше 24 мегапикселей. Уменьши его и попробуй снова.");
        return;
      }
      flush();
      photos.push({ file: copy, seconds });
      savePhotos();
      showPhotos();
    } catch {
      if (!closed) onError("Не удалось прочитать снимок. Выбери другое изображение.");
    } finally {
      readingPhoto = false;
      render();
    }
  }

  async function clear() {
    uploadKey = receipt = null;
    closeCamera();
    disconnect();
    clearGallery();
    clearPreview();
    chunks = [];
    frames = 0;
    photos = [];
    forgetVolatileDraft(owner);
    peaks.fill(0);
    displaySignal([]);
    phase = "idle";
    render();
    if (!db) return;
    try {
      await transaction(db, "readwrite", store => store.delete(range));
      storageFailed = false;
      storage.textContent = "";
      render();
    } catch {
      if (!closed) onError("Браузер не смог очистить черновик на этом устройстве.");
    }
  }

  function pageHidden() {
    closeCamera();
    if (mic) pause();
  }

  async function restore(previousRelease) {
    render();
    try {
      // Reopening in this tab must wait for the browser to relinquish our own previous lock.
      lock = previousRelease.then(() => {
        if (closed) return null;
        // Keep a volatile draft's lock across page changes in this tab, so
        // recovery cannot overwrite a newer draft started by a different tab.
        return volatileDrafts.get(owner)?.lock ?? lockDraft(owner);
      }).catch(() => () => {}); // Private browsing may disable the Locks API too.
      const release = await lock;
      if (closed) return;
      if (!release) {
        const message = "Диктофон занят в другой вкладке. Сохрани запись там и открой диктофон снова.";
        panel.replaceChildren(node("p", message));
        return;
      }
      // A quota error can leave only the first part of a recording on disk.
      // Use the entire in-tab draft, even if IndexedDB still cannot open.
      const backup = volatileDrafts.get(owner);
      if (backup) ({ chunks, photos, frames, uploadKey, receipt } = backup);
      db = await database();
      if (closed) return db.close();
      range = IDBKeyRange.bound([owner], [owner, []]);
      if (backup) {
        await persist(store => {
          store.delete(range);
          if (uploadKey) store.put(uploadKey, [owner, -2]);
          if (receipt) store.put(receipt, [owner, -1]);
          chunks.forEach((chunk, index) => store.put(chunk, [owner, index + 1]));
          return store.put(photos, [owner, 0]);
        });
        if (!storageFailed) forgetVolatileDraft(owner);
      }
      const parts = backup ? [] : await transaction(db, "readonly", store => store.getAll(range));
      if (closed) return;
      for (const part of parts) {
        if (Array.isArray(part)) photos = part;
        else if (part instanceof Blob) {
          chunks.push(part);
          frames += part.size / 2;
        } else if (typeof part?.request === "string" && /^[\da-f-]{36}$/i.test(part.request)) uploadKey = part;
        else if (typeof part?.id === "string" && /^[\da-f-]{36}$/i.test(part.id)) receipt = part;
      }
      if (receipt && receipt.frames !== frames) receipt = null;
      if (uploadKey && uploadKey.frames !== frames) uploadKey = null;
    } catch {
      if (closed) return;
      backupError();
    }
    if (receipt?.quote && receipt.photosSent && hasLecture) {
      const published = await hasLecture(receipt.id);
      if (closed) return;
      if (published) await clear();
      if (closed) return;
    }
    window.addEventListener("pagehide", pageHidden);
    if (frames) {
      finish();
      phase = "restored";
      showPhotos();
    } else {
      phase = "idle";
      render();
    }
  }

  function close() {
    closed = true;
    window.removeEventListener("pagehide", pageHidden);
    disconnect();
    closeCamera();
    clearGallery();
    clearPreview();
    root.hidden = true;
    root.replaceChildren();
    // Keep ownership until the in-flight response is saved, even after a route/account change.
    return transfer.then(async () => {
      // A final chunk can still fail after the user has left the recorder.
      await Promise.all(writes);
      preserveDraft();
      db?.close();
      if (volatileDrafts.has(owner)) return;
      return lock.then(release => release?.(), () => {});
    });
  }

  return {
    restore, close, clear,
    submit(send) {
      const request = sendDraft(send);
      transfer = request.catch(() => {});
      return request;
    },
    setBusy(flag) { busy = flag; if (busy) closeCamera(); render(); },
    get hasDraft() { return frames > 0; },
    get photos() { return photosEnabled ? [...photos] : []; },
  };
}

export function createRecorder(callbacks) {
  let session, released = Promise.resolve();
  function close() {
    if (session) released = session.close();
    session = null;
  }
  return {
    async open(options) {
      close();
      if (!options.userId) return;
      session = recording(callbacks, options);
      await session.restore(released);
    },
    close,
    submit(send) { return session.submit(send); },
    setBusy(flag) { session?.setBusy(flag); },
    async submitted() { await session?.clear(); },
    get hasDraft() { return !!session?.hasDraft; },
    get photos() { return session?.photos ?? []; },
  };
}
