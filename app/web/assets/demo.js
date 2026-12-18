import { clock } from "./lecture-tools.js";

const dialog = document.getElementById("demo-dialog");
const views = {
  summary: "Конспект",
  transcript: "Расшифровка",
  cards: "Карточки",
  chat: "AI-тьютор",
};

dialog.innerHTML = `
  <header>
    <button class="close" type="button" aria-label="Закрыть пример">×</button>
    <label class="demo-label" for="demo-subject">
      <svg class="icon" aria-hidden="true"><use href="/assets/icons.svg#audio"/></svg>
      Предмет
      <select id="demo-subject"></select>
    </label>
    <h2 id="demo-title" aria-live="polite">Пример лекции</h2>
    <audio id="demo-audio" controls preload="metadata" aria-labelledby="demo-title"></audio>
    <p id="demo-error" role="status" hidden></p>
    <div class="demo-tabs" role="tablist" aria-label="Материалы примера">
      ${Object.entries(views).map(([id, label]) => `
        <button type="button" role="tab" id="demo-tab-${id}" aria-controls="demo-${id}">
          ${label}
        </button>
      `).join("")}
    </div>
  </header>

  <section id="demo-summary" role="tabpanel" aria-labelledby="demo-tab-summary" tabindex="0">
    <div class="demo-summary-head">
      <h3>Ключевые мысли</h3>
      <div class="demo-downloads">
        <a id="demo-pdf" download aria-label="Скачать конспект в PDF">
          <svg class="icon" aria-hidden="true"><use href="/assets/icons.svg#download"/></svg>PDF
        </a>
        <a id="demo-docx" download aria-label="Скачать конспект в Word">
          <svg class="icon" aria-hidden="true"><use href="/assets/icons.svg#download"/></svg>Word
        </a>
      </div>
    </div>
    <ol></ol>
    <p class="demo-note">
      <strong>Как применить</strong>
      <span></span>
    </p>
  </section>

  <section id="demo-transcript" role="tabpanel" aria-labelledby="demo-tab-transcript"
           tabindex="0" hidden></section>

  <section id="demo-cards" role="tabpanel" aria-labelledby="demo-tab-cards" tabindex="0" hidden>
    <div class="demo-card">
      <div aria-live="polite" aria-atomic="true">
        <small id="demo-count"></small>
        <h3 id="demo-question"></h3>
      </div>
      <button type="button" class="button outline small" id="demo-reveal"
              aria-controls="demo-answer">
        Показать ответ
      </button>
      <p id="demo-answer" hidden></p>
    </div>
    <div class="demo-pagination">
      <button type="button" id="demo-prev" class="button outline small">← Назад</button>
      <button type="button" id="demo-next" class="button outline small">Далее →</button>
    </div>
  </section>

  <section id="demo-chat" role="tabpanel" aria-labelledby="demo-tab-chat" tabindex="0" hidden>
    <h3>Выбери вопрос для тьютора</h3>
    <div class="demo-prompts"></div>
    <p class="demo-note">
      <strong>Пример ответа AI-тьютора</strong>
      <span id="demo-reply" aria-live="polite"></span>
    </p>
  </section>

  <footer>
    <span>Попробуй на своей записи</span>
    <button type="button" id="demo-upload" class="button primary">
      <svg class="icon" aria-hidden="true"><use href="/assets/icons.svg#upload"/></svg>
      Загрузить лекцию
    </button>
  </footer>
`;

const tabs = [...dialog.querySelectorAll('[role="tab"]')];
const prompts = dialog.querySelector(".demo-prompts");
const reveal = dialog.querySelector("#demo-reveal");
const answer = dialog.querySelector("#demo-answer");
const subject = dialog.querySelector("#demo-subject");
const audio = dialog.querySelector("#demo-audio");
const transcript = dialog.querySelector("#demo-transcript");
const error = dialog.querySelector("#demo-error");
let lectures;
let lecture;
let loading;
let cardIndex = 0;

function showAnswer(visible) {
  answer.hidden = !visible;
  reveal.setAttribute("aria-expanded", String(visible));
  reveal.textContent = visible ? "Скрыть ответ" : "Показать ответ";
}

function showCard(index) {
  const { cards } = lecture;
  cardIndex = (index + cards.length) % cards.length;
  const [question, text] = cards[cardIndex];
  dialog.querySelector("#demo-count").textContent = `Карточка ${cardIndex + 1} из ${cards.length}`;
  dialog.querySelector("#demo-question").textContent = question;
  showAnswer(false);
  answer.textContent = text;
}

function showExample(index) {
  [...prompts.children].forEach((button, i) => button.setAttribute("aria-pressed", String(i === index)));
  dialog.querySelector("#demo-reply").textContent = lecture.tutor[index][1];
}

function markCue(index) {
  const active = transcript.children[index];
  for (const row of transcript.children) {
    if (row === active) row.setAttribute("aria-current", "time");
    else row.removeAttribute("aria-current");
  }
  if (!transcript.hidden && dialog.open) {
    active?.scrollIntoView({ block: "nearest", behavior: "instant" });
  }
}

function followAudio() {
  if (!lecture || !dialog.open || audio.readyState === 0) return;
  const current = audio.ended ? -1 : lecture.starts.findLastIndex(time => time <= audio.currentTime);
  if (!transcript.children[current]?.hasAttribute("aria-current")) markCue(current);
}

function audioError() {
  error.textContent = "Не удалось воспроизвести пример. Проверь соединение и открой лекцию снова.";
  error.hidden = false;
}

function cueButton(index, fromSummary) {
  const button = document.createElement("button");
  button.type = "button";
  button.innerHTML = '<svg class="icon" aria-hidden="true"><use href="/assets/icons.svg#play"/></svg>';
  const time = lecture.starts[index];
  button.append(fromSummary ? "Прослушать оригинал" : clock(time));
  button.setAttribute("aria-label", `Прослушать оригинал с ${clock(time)}`);
  button.addEventListener("click", async () => {
    if (fromSummary) selectTab(dialog.querySelector("#demo-tab-transcript"));
    markCue(index);
    try {
      audio.currentTime = time;
      await audio.play();
    } catch (failure) {
      if (failure.name !== "AbortError") audioError();
    }
  });
  return button;
}

function showLecture() {
  audio.pause();
  error.hidden = true;
  lecture = lectures[subject.selectedIndex];
  dialog.querySelector("#demo-title").textContent = lecture.title;
  audio.src = `/assets/demo-${lecture.slug}.mp3`;
  for (const format of ["pdf", "docx"]) {
    dialog.querySelector(`#demo-${format}`).href =
      `/api/v1/examples/${lecture.slug}/summary.${format}`;
  }
  dialog.querySelector("#demo-summary ol").replaceChildren(...lecture.key_points.map((text, i) => {
    const item = document.createElement("li");
    const label = document.createElement("strong");
    const end = text.indexOf(".") + 1;
    label.textContent = text.slice(0, end);
    item.append(label, text.slice(end), cueButton(i, true));
    return item;
  }));
  dialog.querySelector("#demo-summary .demo-note span").textContent = lecture.markdown;
  transcript.replaceChildren(...lecture.transcript.map((text, i) => {
    const row = document.createElement("p");
    const words = document.createElement("span");
    if (lecture.slug === "english") words.lang = "en";
    words.textContent = text;
    row.append(cueButton(i, false), words);
    return row;
  }));
  prompts.replaceChildren(...lecture.tutor.map(([prompt], i) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "button outline small";
    button.setAttribute("aria-controls", "demo-reply");
    button.textContent = prompt;
    button.addEventListener("click", () => showExample(i));
    return button;
  }));
  showCard(0);
  showExample(0);
  for (const panel of dialog.querySelectorAll('[role="tabpanel"]')) panel.scrollTop = 0;
}

function selectTab(active) {
  for (const tab of tabs) {
    const selected = tab === active;
    tab.tabIndex = selected ? 0 : -1;
    tab.setAttribute("aria-selected", String(selected));
    const panel = document.getElementById(tab.getAttribute("aria-controls"));
    panel.hidden = !selected;
    if (selected) panel.scrollTop = 0;
  }
  active.focus({ preventScroll: true });
  if (!transcript.hidden) {
    transcript.querySelector("[aria-current]")?.scrollIntoView({ block: "nearest", behavior: "instant" });
  }
}

tabs.forEach((tab, index) => {
  tab.addEventListener("click", () => selectTab(tab));
  tab.addEventListener("keydown", (event) => {
    const next = {
      ArrowLeft: (index + tabs.length - 1) % tabs.length,
      ArrowRight: (index + 1) % tabs.length,
      Home: 0,
      End: tabs.length - 1,
    };
    if (!Object.hasOwn(next, event.key)) return;
    event.preventDefault();
    selectTab(tabs[next[event.key]]);
  });
});

for (const trigger of document.querySelectorAll("[data-demo]")) {
  trigger.addEventListener("click", async (event) => {
    if (event.defaultPrevented) return;
    event.preventDefault();
    document.querySelector("#lecture-player audio")?.pause();
    dialog.classList.toggle("demo-loading", !lectures);
    dialog.showModal();
    dialog.scrollTop = 0;
    if (!lectures) {
      const title = dialog.querySelector("#demo-title");
      title.textContent = "Открываем примеры…";
      loading = new AbortController();
      try {
        const response = await fetch("/assets/demo-lectures.json", { signal: loading.signal });
        if (!response.ok) throw new Error();
        const data = await response.json();
        if (!dialog.open) return;
        lectures = data;
        subject.replaceChildren(...lectures.map(({ subject, slug }) => new Option(subject, slug)));
        dialog.classList.remove("demo-loading");
      } catch (failure) {
        if (failure.name === "AbortError") return;
        title.textContent = "Не удалось загрузить примеры. Открой их ещё раз.";
        return;
      }
    }
    showLecture();
    selectTab(document.getElementById(`demo-tab-${trigger.dataset.demo}`) || tabs[0]);
  });
}

subject.addEventListener("change", showLecture);
audio.addEventListener("timeupdate", followAudio);
audio.addEventListener("seeking", followAudio);
audio.addEventListener("error", audioError);
dialog.addEventListener("close", () => {
  loading?.abort();
  audio.pause();
});
reveal.addEventListener("click", () => showAnswer(answer.hidden));
dialog.querySelector("#demo-prev").addEventListener("click", () => showCard(cardIndex - 1));
dialog.querySelector("#demo-next").addEventListener("click", () => showCard(cardIndex + 1));
dialog.querySelector(".close").addEventListener("click", () => dialog.close());
dialog.addEventListener("click", (event) => {
  if (event.target !== dialog) return;
  const rect = dialog.getBoundingClientRect();
  if (event.clientX < rect.left || event.clientX > rect.right ||
      event.clientY < rect.top || event.clientY > rect.bottom) dialog.close();
});
dialog.querySelector("#demo-upload").addEventListener("click", () => {
  dialog.close();
  document.dispatchEvent(new Event("start-trial"));
});
