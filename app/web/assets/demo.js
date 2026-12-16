const dialog = document.getElementById("demo-dialog");
const views = {
  summary: "Конспект",
  transcript: "Расшифровка",
  cards: "Карточки",
  chat: "AI-тьютор",
};
const cards = [
  ["Какие три процесса памяти мы разобрали?", "Кодирование, хранение и извлечение."],
  ["Что такое кодирование?", "Превращение новой информации в форму, удобную для запоминания."],
  ["Как тренировать извлечение?", "Закрой конспект и ответь на вопрос без подсказки."],
];
const examples = [
  [
    "Объясни на примере",
    "Представь свой дом, когда слышишь итальянское слово casa. Так ты связываешь звук " +
    "со знакомым образом. А когда видишь дом и вспоминаешь слово, ты тренируешь извлечение.",
  ],
  [
    "Как себя проверить?",
    "Посмотри на рисунок дома и назови его по-итальянски. Сверь ответ с первой фразой " +
    "в расшифровке. Завтра попробуй ещё раз.",
  ],
];

dialog.innerHTML = `
  <header>
    <button class="close" type="button" aria-label="Закрыть пример">×</button>
    <div class="demo-label">
      <svg class="icon" aria-hidden="true"><use href="/assets/icons.svg#audio"/></svg>
      Пример лекции
    </div>
    <h2 id="demo-title">Как работает память</h2>
    <div class="demo-tabs" role="tablist" aria-label="Материалы примера">
      ${Object.entries(views).map(([id, label]) => `
        <button type="button" role="tab" id="demo-tab-${id}" aria-controls="demo-${id}">
          ${label}
        </button>
      `).join("")}
    </div>
  </header>

  <section id="demo-summary" role="tabpanel" aria-labelledby="demo-tab-summary" tabindex="0">
    <h3>Три процесса памяти</h3>
    <ol>
      <li><strong>Кодирование.</strong> Связываем новую информацию со знакомым образом.</li>
      <li><strong>Хранение.</strong> Удерживаем информацию во времени.</li>
      <li><strong>Извлечение.</strong> Вспоминаем то, что узнали раньше.</li>
    </ol>
    <p class="demo-note">
      <strong>Как применить</strong>
      Закрой конспект и назови все три процесса по памяти.
    </p>
  </section>

  <section id="demo-transcript" role="tabpanel" aria-labelledby="demo-tab-transcript"
           tabindex="0" hidden>
    <p>
      <time datetime="PT0S">00:00</time>
      По-итальянски дом — casa. Представьте свой дом. Свяжите звучание слова с картинкой
      в голове. Это кодирование.
    </p>
    <p>
      <time datetime="PT10S">00:10</time>
      Мы можем сохранить эту связь до завтра или даже дольше. Этот процесс называют хранением.
    </p>
    <p>
      <time datetime="PT17S">00:17</time>
      Завтра по дороге на учёбу посмотрите на дом. Как он называется по-итальянски?
      Когда вы вспоминаете слово, происходит извлечение.
    </p>
    <p>
      <time datetime="PT28S">00:28</time>
      А теперь закройте конспект. Какие три процесса мы разобрали?
    </p>
  </section>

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
    <div class="demo-prompts">
      ${examples.map(([prompt]) => `
        <button type="button" class="button outline small" aria-controls="demo-reply">
          ${prompt}
        </button>
      `).join("")}
    </div>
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
const prompts = [...dialog.querySelectorAll(".demo-prompts button")];
const reveal = dialog.querySelector("#demo-reveal");
const answer = dialog.querySelector("#demo-answer");
let cardIndex = 0;

function showAnswer(visible) {
  answer.hidden = !visible;
  reveal.setAttribute("aria-expanded", String(visible));
  reveal.textContent = visible ? "Скрыть ответ" : "Показать ответ";
}

function showCard(index) {
  cardIndex = (index + cards.length) % cards.length;
  const [question, text] = cards[cardIndex];
  dialog.querySelector("#demo-count").textContent = `Карточка ${cardIndex + 1} из ${cards.length}`;
  dialog.querySelector("#demo-question").textContent = question;
  showAnswer(false);
  answer.textContent = text;
}

function showExample(index) {
  prompts.forEach((button, i) => button.setAttribute("aria-pressed", String(i === index)));
  dialog.querySelector("#demo-reply").textContent = examples[index][1];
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
  active.focus();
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
  trigger.addEventListener("click", (event) => {
    if (event.defaultPrevented) return;
    event.preventDefault();
    showCard(0);
    showExample(0);
    dialog.showModal();
    dialog.scrollTop = 0;
    selectTab(document.getElementById(`demo-tab-${trigger.dataset.demo}`) || tabs[0]);
  });
}

reveal.addEventListener("click", () => showAnswer(answer.hidden));
dialog.querySelector("#demo-prev").addEventListener("click", () => showCard(cardIndex - 1));
dialog.querySelector("#demo-next").addEventListener("click", () => showCard(cardIndex + 1));
prompts.forEach((button, i) => button.addEventListener("click", () => showExample(i)));
dialog.querySelector(".close").addEventListener("click", () => dialog.close());
dialog.addEventListener("click", (event) => {
  if (event.target !== dialog) return;
  const rect = dialog.getBoundingClientRect();
  if (event.clientX < rect.left || event.clientX > rect.right ||
      event.clientY < rect.top || event.clientY > rect.bottom) dialog.close();
});
dialog.querySelector("#demo-upload").addEventListener("click", () => {
  dialog.close();
  document.getElementById("start-lecture").click();
});
