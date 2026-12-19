import assert from "node:assert/strict";
import test from "node:test";
import { locatePhoto, sendPhoto } from "../app/web/assets/material-moments.js";
import { sendRecording } from "../app/web/assets/material-upload.js";
import { playingCue } from "../app/web/assets/player.js";
import { studyRoute } from "../app/web/assets/study-tools.js";

const id = "619d170c-72fc-4221-8c47-59b77fb69e27";

test("После повторной обработки фото ищет новую реплику по времени, а не по старому номеру", () => {
  const before = [{ start: 0, end: 4 }, { start: 4.5, end: 8.5 }];
  const after = [{ start: 0, end: 2 }, { start: 2, end: 6 }, { start: 6, end: 10 }];
  const seconds = 6.25;
  assert.deepEqual(locatePhoto(before, seconds, 9.5), { index: 1, start: 4.5, end: 8.5 });
  assert.deepEqual(locatePhoto(after, seconds, 9.5), { index: 2, start: 6, end: 9.5 });
});

test("На стыке и при наложении реплик снимок совпадает с подсветкой плеера", () => {
  const parts = [{ start: 0, end: 2 }, { start: 2, end: 4 }, { start: 3, end: 5 }];
  for (const seconds of [0, 1.99, 2, 3.2, 4.99]) {
    assert.equal(locatePhoto(parts, seconds, 5).index, playingCue(parts, seconds, 5));
  }
});

test("В старой лекции без окончания фразы берём следующую метку, длинную паузу не растягиваем", () => {
  const parts = [{ start: 0 }, { start: 2 }, { start: 120 }];
  assert.deepEqual(locatePhoto(parts, 1, 150), { index: 0, start: 0, end: 2 });
  assert.deepEqual(locatePhoto(parts, 68, 150), { index: -1, start: 64, end: 76 });
  assert.deepEqual(locatePhoto([], 3, 10), { index: -1, start: 0, end: 10 });
  assert.deepEqual(locatePhoto([], 99, 10), { index: -1, start: 6, end: 10 });
});

test("Неизвестная длительность и повреждённые таймкоды не дают обратных интервалов", () => {
  assert.deepEqual(locatePhoto([{ start: 10, end: 15 }], 13, null),
    { index: 0, start: 10, end: 15 });
  assert.deepEqual(locatePhoto([], 13, null), { index: -1, start: 9, end: 21 });
  for (const parts of [
    [{ start: 5 }, { start: 1, end: -10 }],
    [{ start: 12, end: 4 }, { start: 20, end: 80 }],
    [{ start: NaN }, { start: -1 }, { start: 1, end: 1 }],
  ]) {
    const { start, end } = locatePhoto(parts, 5.3, 20);
    assert.ok(0 <= start && start < end && end <= 20);
  }
});

test("Поиск по специальным символам открывает выбранную вкладку и правильную лекцию", () => {
  const query = encodeURIComponent("Сила & µ + 150%? #2");
  for (const tab of ["transcript", "summary"]) {
    assert.deepEqual(studyRoute("#study/lecture/" + id + "/" + tab + "?find=" + query),
      { page: "lecture", id, tab });
  }
});

const photo = { file: new File(["picture"], "Доска & формула.jpg"), seconds: 4.56789 };

test("Снимок отправляется файлом с отметкой, не выходящей за конец записи", async () => {
  const [path, { method, body }] = await sendPhoto((...args) => args, id, photo);
  assert.equal(path, "/materials/" + id + "/photo?seconds=4.567");
  assert.equal(method, "POST");
  assert.equal(body.get("file").name, photo.file.name);
  assert.equal(await body.get("file").text(), "picture");
});

function draftState(receipt = null) {
  return {
    photos: [photo, { ...photo, seconds: 5.2 }],
    receipt,
    async remember(result) { this.receipt = result && { id: result.id, quote: result.minutes != null }; },
    async clear() { this.receipt = null; this.photos = []; },
  };
}

function submit(draft, api, current = () => true) {
  return sendRecording({ api, data: new FormData(), feedback() {}, current }, draft);
}

test("После обрыва посреди загрузки повтор с сохранённой квитанцией отправляет только снимки", async () => {
  const draft = draftState();
  const result = { id, status: "pending" };
  await assert.rejects(submit(draft, async path => {
    if (path === "/lectures/upload") return result;
    assert.equal(draft.receipt.id, id);
    if (path.endsWith("seconds=5.2")) throw new Error("offline");
  }), /фото 2/);
  const restored = draftState(structuredClone(draft.receipt));
  assert.equal(draft.photos.length, 2);
  const paths = [];
  assert.deepEqual(await submit(restored, async path => {
    paths.push(path);
    if (path === "/lectures/" + id) return result;
  }), result);
  assert.deepEqual(paths, ["/lectures/" + id, "/materials/" + id + "/photo?seconds=4.567",
    "/materials/" + id + "/photo?seconds=5.2"]);
  assert.equal(restored.photos.length, 0);
});

test("При смене аккаунта не отправляем снимки из чужого черновика и не очищаем его", async () => {
  for (const switchAfter of [1, 2]) {
    const draft = draftState();
    let calls = 0;
    await submit(draft, async () => { calls++; return { id }; }, () => calls < switchAfter);
    assert.equal(calls, switchAfter);
    assert.equal(draft.receipt.id, id);
    assert.equal(draft.photos.length, 2);
  }
});

test("Активное предложение сохраняет id, просроченное заменяется при следующей отправке", async () => {
  const offer = { id, minutes: 1 };
  const replacement = { id: "another", minutes: 1 };
  for (const active of [true, false]) {
    const draft = draftState({ id, quote: true });
    let uploads = 0;
    const result = await submit(draft, async path => {
      if (path === "/lectures/" + id) throw { status: 404 };
      if (path === "/billing/account") return { payments: [], quotes: active ? [offer] : [] };
      if (path === "/lectures/upload") { uploads++; return replacement; }
      assert.ok(path.startsWith("/materials/" + (active ? id : replacement.id) + "/photo?"));
    });
    assert.equal(uploads, active ? 0 : 1);
    assert.equal(result, active ? offer : replacement);
  }
});

test("Ошибка квоты сохраняет квитанцию, истёкшая заявка и 404 оставляют только черновик", async () => {
  for (const [status, detail, keep] of [
    [409, "Account audio storage quota exceeded", true],
    [409, "Время подтверждения истекло. Загрузи запись снова.", false],
    [404, "Запись не найдена.", false],
  ]) {
    const draft = draftState();
    await assert.rejects(submit(draft, async path => {
      if (path === "/lectures/upload") return { id, minutes: 1 };
      throw { status, detail };
    }));
    assert.equal(!!draft.receipt, keep);
    assert.equal(draft.photos.length, 2);
  }
});
