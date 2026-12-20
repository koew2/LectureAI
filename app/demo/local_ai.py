"""Loopback-only demo transport. Run separately with python -m app.demo.local_ai."""

import json
import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, TypeAdapter

from app.schemas import FlashcardData, StudyNotes
from app.services.ai import LOCAL_DEMO_MODEL, _terms
from app.services.exam_materials import ExamSection, Term
from app.services.quizzes import QuizContent, QuizQuestion
from app.services.smart_ai import has_reference
from app.services.smart_oral import Assessment, Followup
from app.services.smart_tutor import TutorReply

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
_DEMO = "Демо · "
_NO_TEXT = _DEMO + "В этом фрагменте не удалось выделить учебную фразу."


class Example(BaseModel):
    title: str
    markdown: str
    transcript: list[str]
    key_points: list[str]
    cards: list[tuple[str, str]]
    tutor: list[tuple[str, str]]


_CATALOG = Path(__file__).resolve().parents[1] / "web" / "assets" / "demo-lectures.json"
EXAMPLES = TypeAdapter(list[Example]).validate_json(_CATALOG.read_bytes())


def _example(text: str) -> Example | None:
    """Only reuse authored answers for a close match to a bundled recording."""
    words = _terms(text)
    for example in EXAMPLES:
        if example.markdown in text:
            return example
        reference = _terms(" ".join(example.transcript))
        shared = len(words & reference)
        if shared >= 6 and shared >= 0.6 * max(len(reference), len(words)):
            return example
    return None


_DECORATION = re.compile(
    r"(?:страница|слайд|стр\.?|page|slide)\s*№?\s*\d+(?:\s*(?:из|of|/)\s*\d+)?[.:]?"
    r"|[^\n]{1,140}\s+[/|·]\s*\d+"
    r"|Самопроверка\.?|Проверь себя\.?"
    r"|Локальная демонстрация\. Фразы из исходного материала\."
    r"|Демонстрационный конспект по частям записи\.",
    re.IGNORECASE,
)


def _paragraphs(text: str) -> Iterator[str]:
    """Keep verbatim spans across soft PDF line breaks, never across page labels."""
    start = end = 0
    for match in re.finditer(r"[^\r\n]+", text):
        line = match[0].strip(" \t|¦‚•")
        line = re.sub(r"^(?:[-–—*]|\d{1,3}[.)]|#{1,6})\s+", "", line)
        if not line or _DECORATION.fullmatch(line):
            continue
        left = match.start() + match[0].index(line)
        gap = text[end:left]
        if not (
            end
            and gap.isspace()
            and gap.count("\n") == 1
            and text[end - 1] not in ".!?…:"
            and (line[0].islower() or end - start >= 45)
        ):
            if end:
                yield text[start:end]
            start = left
        end = left + len(line)
    if end:
        yield text[start:end]


def _sentences(text: str) -> list[str]:
    # Keep the original whitespace for verifiable text offsets and wrapped PDF lines.
    parts = (
        part
        for paragraph in _paragraphs(text)
        for line in re.split(r"(?<=[.!?…])\s+", paragraph)
        # Leave space for four sections (including their cards) in the smallest merge budget.
        for part in re.findall(r"\S.{0,199}(?=\s|$)|\S{1,200}", line, re.DOTALL)
        if re.search(r"[^\W\d_]{3,}|\w\s*=\s*\w", part) and not _DECORATION.fullmatch(part)
    )
    return list(dict.fromkeys(parts))


def _sample(lines: list[str], count: int = 3) -> list[str]:
    if len(lines) <= count:
        return lines
    return [lines[i * (len(lines) - 1) // (count - 1)] for i in range(count)]


def _direct_question(sentence: str) -> tuple[str, str] | None:
    """Ask about explicit relationships only, with the answer taken from the text."""
    statement = " ".join(sentence.split()).rstrip(".!")
    if "?" in statement:
        return None
    if match := re.fullmatch(r"(.{1,75}?) (длится|длятся|равен|равна|равны|равно) (.+)", statement):
        subject, verb, answer = match.groups()
        start = "Сколько" if verb.startswith("дл") else "Чему"
        return f"{start} {verb} {subject[0].lower() + subject[1:]}?", answer
    if match := re.fullmatch(r"(.{1,55}?) (вращается|обращается) вокруг (.+)", statement):
        subject, verb, axis = match.groups()
        return f"Вокруг чего {verb} {subject}?", axis.partition(" и одновременно ")[0]
    if match := re.fullmatch(r"(.{1,60}?) объясняет (.+)", statement):
        cause, effect = match.groups()
        return f"Что объясняет {effect.partition(', а ')[0]}?", cause
    if match := re.fullmatch(r"(.{1,55}?)\s*=\s*(.+)", statement):
        subject, answer = match.groups()
        return f"Какое значение указано для «{subject}»?", answer
    if match := re.fullmatch(r"(.{1,55}?) [—–] это (.+)", statement):
        subject, answer = match.groups()
        return f"Как в материале объясняется «{subject}»?", answer
    return None


def _quality(line: str) -> int:
    if line.endswith("?"):
        return 0
    if re.match(r"(?:вокруг|по|при|из|на|для|за|или|и)\s", line) or has_reference(line):
        return 1
    if _direct_question(line):
        return 4
    if len(line.split()) >= 3 and (line.endswith((".", "!")) or len(line) >= 55):
        return 3 if re.search(r"\d", line) else 2
    return 1


def _study_lines(text: str) -> list[str]:
    lines = _sentences(text)
    quality = {line: _quality(line) for line in lines}
    facts = [line for line in lines if quality[line] >= 2]
    if not facts:
        return sorted(lines, key=quality.__getitem__, reverse=True)
    # Reserve room for later topics even if the opening paragraph contains several facts.
    ranked = sorted(facts, key=quality.__getitem__, reverse=True)
    if len(ranked) <= 4:
        return ranked
    return [*ranked[:3], next(line for line in reversed(facts) if line not in ranked[:3])]


def _study_question(sentence: str) -> tuple[str, str]:
    if direct := _direct_question(sentence):
        return direct
    sentence = " ".join(sentence.split()).rstrip(".!?")
    word = max(
        re.finditer(r"\d+(?:[.,]\d+)?|\w+", sentence),
        key=lambda m: (m[0][0].isdigit(), len(m[0])),
    )
    puzzle = sentence[: word.start()] + "…" + sentence[word.end() :]
    if not re.search(r"\w", puzzle):
        return "Какое слово встречается в материале?", word[0]
    return f"Что пропущено во фразе «{puzzle}»?", word[0]


def _notes(text: str, *, merge: bool) -> StudyNotes:
    if merge:
        # The summarizer reduces up to four previously produced sections at a time.
        sections = TypeAdapter(list[StudyNotes]).validate_json(text)
        useful = [section for section in sections if section.structured_markdown != _NO_TEXT]
        if not useful:
            return sections[0]
        if len(useful) == 1:
            return useful[0]
        sections = useful
        points = _sample([point for section in sections for point in section.key_points_json], 4)
        cards = [section.flashcards[0] for section in sections]
        body = "Демонстрационный конспект по частям записи.\n\n" + "\n\n".join(points)
    else:
        example = _example(text)
        points = _study_lines(text)[:4]
        if not points:
            # A fixed-size final chunk can contain only the page number or the end of one word.
            return StudyNotes(
                structured_markdown=_NO_TEXT,
                key_points_json=[_NO_TEXT],
                flashcards=[
                    FlashcardData(
                        question=_DEMO + "Как получить вопросы по материалу?",
                        answer="Проверь читаемость оригинала и загрузи полный текст.",
                    )
                ],
            )
        if example:
            body = (
                f"# {example.title}\n\nДемонстрационный конспект LectureAI.\n\n{example.markdown}"
            )
            prompts = example.cards
        else:
            body = "Локальная демонстрация. Фразы из исходного материала.\n\n"
            body += "\n".join(f"- {' '.join(point.split())}" for point in points)
            questions: dict[str, tuple[str, str]] = {}
            for line in points:
                question, answer = _study_question(line)
                questions.setdefault(" ".join(question.casefold().split()), (question, answer))
            prompts = list(questions.values())
        cards = [FlashcardData(question=_DEMO + q, answer=a) for q, a in prompts]
    return StudyNotes(structured_markdown=body, key_points_json=points, flashcards=cards)


def _quiz(text: str) -> QuizContent:
    cards = _notes(text, merge=False).flashcards
    options_by_key = {
        " ".join(card.answer.casefold().split()).rstrip(".!?"): card.answer for card in cards
    }
    questions = []
    for i, card in enumerate(cards):
        key = " ".join(card.answer.casefold().split()).rstrip(".!?")
        options = [answer for other, answer in options_by_key.items() if other != key]
        if not options:
            options = ["В материале нет ответа на этот вопрос."]
        index = i % (len(options) + 1)
        options.insert(index, card.answer)
        questions.append(
            QuizQuestion(
                question=card.question,
                options=options,
                correct_index=index,
                explanation=f"В демонстрационном примере ответ — {card.answer}",
                recommendation="Вернись к исходному тексту и объясни этот ответ своими словами.",
            )
        )
    return QuizContent(questions=questions)


def _exam(text: str) -> ExamSection:
    blocks, terms, questions = [], [], []
    parts = re.split(r"(?m)^Лекция \d+\n", text)
    for part in _sample([p.strip() for p in parts if p.strip()], 12):
        example = _example(part)
        if example:
            blocks.append(f"## {example.title}\n{example.markdown}")
            name, _, definition = example.key_points[0].partition(". ")
            terms.append(Term(term=name, definition=_DEMO + definition))
            questions.append(_DEMO + example.cards[0][0])
        else:
            lines = _study_lines(part)
            if not lines:
                continue
            line = lines[0]
            question, word = _study_question(line)
            blocks.append(line)
            terms.append(Term(term=word[:200], definition=_DEMO + "В материале — " + line))
            questions.append(_DEMO + question)
    return ExamSection(
        structured_markdown="Учебная подборка в деморежиме.\n\n" + "\n\n".join(blocks),
        terms=terms,
        questions=questions,
    )


_GENERIC = _terms(
    "объясни подробнее дай пример приведи сравни лекции вспомни кратко главные мысли "
    "темы материала расскажи подробнее упражнение для самопроверки"
)
_INTERROGATIVE = _terms("какой какая какие сколько чему чего откуда когда почему зачем")
# The shared suffix stripper cannot relate irregular forms in the sample worksheets.
_FORMS = {
    alias: word
    for word, forms in {
        "день": "день дня днём дни дней дню днями",
        "ночь": "ночь ночью ночи ночей ночам",
        "смена": "смена сменяется сменяются сменять сменяет",
        "сутки": "сутки суток сутками",
        "ось": "ось оси осью",
        "наклон": "наклон наклонена наклонён отклонена отклонён",
    }.items()
    for alias in _terms(forms)
}


def _tutor_terms(text: str) -> set[str]:
    return {_FORMS.get(word, word) for word in _terms(text) - _GENERIC - _INTERROGATIVE}


def _tutor(data: dict[str, Any]) -> TutorReply:
    question = data["question"].removeprefix(_DEMO)
    history = data.get("history", [])
    keywords = _tutor_terms(question)
    if history and not keywords:
        keywords = _tutor_terms(history[-1]["question"])
    overview = not keywords and bool(_terms(question) & _GENERIC)
    # Cite only the actual excerpt numbers. The client resolves them to text and audio.
    matches: list[tuple[int, int, int, int, str]] = []
    for item in data["excerpts"]:
        for line in _sentences(item["text"]):
            overlap = len(keywords & _tutor_terms(line))
            if (not overlap and not overview) or has_reference(line) or line.endswith("?"):
                continue
            # A matching title alone is weaker evidence than a statement on that topic.
            quality = _quality(line)
            matches.append((overlap, quality, item["recording"], item["index"], line))
    if not matches:
        return TutorReply(answer="", sources=[])
    # Prefer distinct, directly relevant statements. Never rewrite the evidence indices.
    statements = [row for row in matches if row[1] >= 2]
    ranked = sorted(statements or matches, key=lambda row: row[:2], reverse=True)
    best: dict[int, tuple[int, int, int, int, str]] = {}
    for row in ranked:
        best.setdefault(row[2], row)
    chosen: dict[str, int] = {}
    covered: set[str] = set()
    for overlap, quality, _, index, line in [*best.values(), *ranked]:
        words = _tutor_terms(line) & keywords
        if overlap * 2 < ranked[0][0]:
            continue
        if not overview and (overlap, quality) < ranked[0][:2] and words <= covered:
            continue
        chosen.setdefault(" ".join(line.split()), index)
        covered.update(words)
        if len(chosen) == 3:
            break
    answer = _DEMO + "Подходящие фразы из материала.\n\n" + "\n\n".join(chosen)
    if "упражнен" in question.lower():
        answer += "\n\nПерескажи мысль своими словами и сверь ключевые понятия с текстом."
    return TutorReply(answer=answer, sources=list(dict.fromkeys(chosen.values())))


def _single_tutor(data: dict[str, str]) -> str:
    text = data["lecture_excerpts"]
    question = data["question"].removeprefix(_DEMO)
    example = _example(text)
    if example:
        for prompt, answer in [*example.tutor, *example.cards]:
            if question.strip().casefold() == prompt.casefold():
                return _DEMO + "Ответ из учебного примера. " + answer
    reply = _tutor({"question": question, "excerpts": [{"index": 1, "recording": 1, "text": text}]})
    return reply.answer or "В деморежиме не нашлось подходящей фразы. Уточни тему вопроса."


def _oral(data: dict[str, Any]) -> Followup | Assessment:
    sources = data["sources"]
    if not data["followup"]:
        example = _example(" ".join(item["text"] for item in sources))
        if example:
            for question, _ in example.cards:
                if question.casefold() not in data["ticket"].casefold():
                    return Followup(question=_DEMO + question)
        for item in sources:
            for sentence in _study_lines(item["text"]):
                prompt, _ = _study_question(sentence)
                if prompt.casefold() in data["ticket"].casefold() or has_reference(prompt):
                    continue
                if prompt.count("?") == 1:
                    return Followup(question=_DEMO + prompt)
        return Followup(question=_DEMO + "Как ты объяснишь основную идею материала своими словами?")

    responses = _terms(data["answer"] + " " + data["second_answer"])
    scores = [
        (len(responses & _terms(item["text"])), item["id"])
        for item in sources
        if _terms(item["text"])
    ]
    if not scores:
        return Assessment(
            grade=0,
            sources=[],
            covered="Нет данных.",
            missed="Нет данных.",
            explanation=_DEMO + "В записи недостаточно материала для проверки.",
        )
    score, index = max(scores, key=lambda x: x[0])
    return Assessment(
        grade=2 + min(score, 3),
        covered=f"Совпадающих слов и однокоренных форм — {score}.",
        missed="Сверь объяснение с отмеченным отрывком и проверь точность формулировок.",
        explanation=(
            "Условная оценка демостенда учитывает совпадение слов. Смысл ответа не проверялся."
        ),
        sources=[index],
    )


# The language picker can demonstrate all targets without pretending to translate the upload.
_TRANSLATIONS = {
    "English": "I ride my bike to school.",
    "Russian": "Я езжу в школу на велосипеде.",
    "German": "Ich fahre mit dem Fahrrad zur Schule.",
    "French": "Je vais à l’école à vélo.",
    "Spanish": "Voy a la escuela en bicicleta.",
    "Italian": "Vado a scuola in bicicletta.",
    "Portuguese": "Vou de bicicleta para a escola.",
    "Chinese": "我骑自行车去上学。",
    "Japanese": "私は自転車で学校に行きます。",
    "Korean": "저는 자전거를 타고 학교에 갑니다.",
    "Turkish": "Okula bisikletle gidiyorum.",
    "Arabic": "أذهب إلى المدرسة بالدراجة.",
    "Ukrainian": "Я їжджу до школи на велосипеді.",
    "Kazakh": "Мен мектепке велосипедпен барамын.",
}


def _reply(system: str, text: str) -> BaseModel | str:
    # Several different schemas share the API name "lecture_exam".
    if system.startswith("Translate the study notes into "):
        language = system.removeprefix("Translate the study notes into ").split(".", 1)[0]
        original = _TRANSLATIONS["English" if language == "Russian" else "Russian"]
        return (
            "## Пример перевода\n\nВ деморежиме перевод доступен на примере из урока английского. "
            "Для перевода своего конспекта открой основную версию LectureAI.\n\n"
            f"{original}\n\n**{_TRANSLATIONS[language]}**"
        )
    if system.startswith("Ты тьютор по предмету"):
        return _tutor(json.loads(text))
    if system.startswith("Устный экзамен."):
        return _oral(json.loads(text))
    if system.startswith("Подготовь студента к экзамену"):
        return _exam(text)
    if "educational tutor" in system:
        return _single_tutor(json.loads(text))
    if "multiple-choice quiz" in system:
        return _quiz(json.loads(text)["transcript"])
    if "structured_markdown" in system and "flashcards" in system:
        merge = "Объедини эти материалы" in system or "Merge these notes" in system
        return _notes(text, merge=merge)
    raise ValueError("Unsupported task")


@app.get("/ready")
async def ready() -> dict[str, str]:
    """Only the container can reach this loopback service."""
    if not EXAMPLES:
        raise HTTPException(503, "Demo catalogue unavailable")
    return {"status": "ready"}


@app.post("/v1/chat/completions")
async def completions(request: Request) -> dict[str, Any]:
    """Return a Chat Completions envelope without logging inputs or storing conversations."""
    body = bytearray()
    async for piece in request.stream():
        if len(body) + len(piece) > 4 * 1024**2:
            raise HTTPException(413, "Request too large")
        body.extend(piece)
    try:
        system, user = json.loads(body)["messages"]
        if system["role"] != "system" or user["role"] != "user":
            raise ValueError("Wrong message order")
        result = _reply(system["content"], user["content"])
        content = result if isinstance(result, str) else result.model_dump_json()
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError):
        raise HTTPException(400, "Invalid demo request") from None
    return {
        "id": "lectureai-demo",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": LOCAL_DEMO_MODEL,
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }
        ],
    }


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=48117, access_log=False, proxy_headers=False)
