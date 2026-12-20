import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { mountDemoPractice } from "../app/web/assets/demo-practice.js";
import { clock } from "../app/web/assets/lecture-tools.js";

const catalog = new URL("../app/web/assets/demo-lectures.json", import.meta.url);
const lectures = JSON.parse(readFileSync(catalog, "utf8"));

test("У всех шести примеров есть вопросы с одним ответом и ссылкой на реплику", () => {
  assert.equal(lectures.length, 6);
  for (const { quiz, transcript, starts, slug } of lectures) {
    assert.ok(quiz.length >= 2 && quiz.length <= 3, slug);
    assert.equal(new Set(quiz.map(item => item.question)).size, quiz.length, slug);
    for (const item of quiz) {
      assert.ok(item.question.trim() && item.explanation.trim(), slug);
      assert.equal(item.options.length, 3, slug);
      const options = item.options.map(text => text.trim().toLowerCase());
      assert.equal(new Set(options).size, 3, slug);
      assert.ok(options.every(Boolean), slug);
      assert.ok(Number.isInteger(item.correct_index) && options[item.correct_index], slug);
      assert.ok(Number.isInteger(item.cue) && transcript[item.cue]?.trim(), slug);
      assert.ok(Number.isFinite(starts[item.cue]), slug);
    }
  }
});

// Use the same event handlers as the tab, including repeat events and focus changes.
function panel(t) {
  const previous = globalThis.document;
  const doc = {
    createElement(tag) {
      return {
        tag, children: [], dataset: {}, listeners: {},
        setAttribute(name, value) { this[name] = value; },
        replaceChildren(...items) { this.children = items; },
        append(...items) { this.children.push(...items); },
        addEventListener(type, callback) { this.listeners[type] = callback; },
        focus() { doc.activeElement = this; },
        click() { this.listeners.click(); },
      };
    },
  };
  globalThis.document = doc;
  t.after(() => {
    if (previous === undefined) delete globalThis.document;
    else globalThis.document = previous;
  });
  return doc.createElement("section");
}

test("Повторное нажатие не удваивает балл, а повтор теста и смена предмета сбрасывают счёт", t => {
  const root = panel(t);
  for (const lecture of lectures) {
    const heard = [];
    mountDemoPractice(root, lecture, index => heard.push(index));
    for (const [index, item] of lecture.quiz.entries()) {
      const [count, title, group, feedback, actions] = root.children;
      assert.equal(count.textContent, `Вопрос ${index + 1} из ${lecture.quiz.length}`);
      assert.equal(title.textContent, item.question);
      assert.ok(feedback.hidden && actions.hidden);
      const choices = group.children;
      const answer = choices[item.correct_index];
      const wrong = choices[(item.correct_index + 1) % choices.length];
      const correct = index !== 1;
      const chosen = correct ? answer : wrong;
      chosen.click();
      chosen.click();
      answer.click();
      assert.ok(choices.every(choice => choice.disabled));
      assert.equal(answer.dataset.state, "correct");
      if (!correct) assert.equal(wrong.dataset.state, "incorrect");
      assert.equal(feedback.dataset.correct, String(correct));
      assert.equal(feedback.children[1].trim(), item.explanation);
      assert.ok(!feedback.hidden && !actions.hidden);
      assert.equal(actions.children.length, 2);
      const [replay, next] = actions.children;
      assert.ok(replay.textContent.endsWith(clock(lecture.starts[item.cue])));
      replay.click();
      assert.equal(heard[index], item.cue);
      next.click();
    }
    const [result] = root.children;
    assert.equal(result.children[0].textContent,
      `Правильных ответов — ${lecture.quiz.length - 1} из ${lecture.quiz.length}`);
    result.children[2].click();
    for (const item of lecture.quiz) {
      root.children[2].children[item.correct_index].click();
      root.children[4].children[1].click();
    }
    assert.equal(root.children[0].children[0].textContent,
      `Правильных ответов — ${lecture.quiz.length} из ${lecture.quiz.length}`);
  }
});

test("Стрелки и Home/End перемещают фокус без ответа, новый предмет начинается с первого вопроса", t => {
  const root = panel(t);
  mountDemoPractice(root, lectures[0], assert.fail);
  const group = root.children[2];
  const choices = group.children;
  for (const [key, index] of [["ArrowUp", 2], ["ArrowRight", 1], ["Home", 0], ["End", 2]]) {
    let prevented = false;
    group.listeners.keydown({ key, target: choices[0], preventDefault() { prevented = true; } });
    assert.ok(prevented && root.children[3].hidden);
    assert.equal(document.activeElement, choices[index]);
  }
  choices[0].click();
  mountDemoPractice(root, lectures[1], assert.fail);
  assert.equal(root.children[1].textContent, lectures[1].quiz[0].question);
  assert.ok(root.children[3].hidden && root.children[4].hidden);
});
