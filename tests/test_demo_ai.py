"""Exercise the application clients against the demo ASGI app without opening a socket."""

from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from openai import AsyncOpenAI

from app.api.materials import LANGUAGES
from app.core.config import Settings
from app.demo.local_ai import EXAMPLES, Example, app
from app.services.ai import AIService, AIUnavailable
from app.services.exam_materials import ExamAI
from app.services.smart_oral import Evidence, Examiner, Followup, Grade, Moment
from app.services.smart_tutor import INSUFFICIENT, CourseTutor, Excerpt
from app.smart_oral_models import SmartOralExam
from app.smart_tutor_models import TutorTurn

BASE = "http://127.0.0.1:48117"


@pytest.fixture
def demo(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Settings:
    settings.ai_provider = "openrouter"
    settings.ai_base_url = BASE + "/v1"
    settings.ai_model = "local-simulation"

    def offline(self: AIService) -> AsyncOpenAI:
        return AsyncOpenAI(
            base_url=self.settings.ai_base_url,
            api_key="only-for-the-test",
            http_client=httpx.AsyncClient(transport=httpx.ASGITransport(app=app), trust_env=False),
            max_retries=0,
        )

    monkeypatch.setattr(AIService, "_client", offline)
    return settings


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda item: item.title)
async def test_recordings_use_their_own_cards_and_actual_cues(
    demo: Settings, example: Example
) -> None:
    service = AIService(demo)
    text = " ".join(example.transcript)
    notes = await service.generate_notes(text, language="ru")
    assert example.title in notes.structured_markdown
    assert "Демонстрационный" in notes.structured_markdown
    assert all(point in text for point in notes.key_points_json)
    assert [(card.question, card.answer) for card in notes.flashcards] == [
        ("Демо · " + q, answer) for q, answer in example.cards
    ]
    quiz = await service.generate_quiz(text, notes.key_points_json, language="ru")
    assert [q.options[q.correct_index] for q in quiz.questions] == [a for _, a in example.cards]
    assert all(q.question.startswith("Демо · ") for q in quiz.questions)
    question, answer = example.tutor[0]
    reply = await service.answer_question(text, question)
    assert reply.startswith("Демо · ") and answer in reply


async def test_arbitrary_text_and_long_material_keep_their_own_content(demo: Settings) -> None:
    service = AIService(demo)
    demo.ai_chunk_chars = 1000
    text = "Параметр первой группы. " + "Подробности измерения. " * 120 + "Итог равен 436."
    notes = await service.generate_notes(text, language="ru")
    assert "Параметр" in notes.structured_markdown and "436" in notes.structured_markdown
    assert all(point in text for point in notes.key_points_json)
    assert all(lesson.title not in notes.structured_markdown for lesson in EXAMPLES)
    plain = "Начало заметки " + "лекция " * 92 + "итог 892"
    scan = await service.generate_notes(plain)
    assert "892" in scan.structured_markdown
    assert all(point in plain for point in scan.key_points_json)
    quiz = await service.generate_quiz("Модель Альфа. Модель Бета.", ["Модель"], language="ru")
    assert quiz.questions
    assert "436" in await service.answer_question(text, "Какой итог измерения?")


ORBIT = (
    "Страница 1\nАстрономия    /    Движение Земли    /    1\nСутки и год\n"
    "Земля вращается вокруг своей оси и одновременно движется по\nорбите вокруг Солнца. "
    "Вращение объясняет смену дня и ночи, а\nдвижение по орбите задаёт длину года.\n"
    "Средние солнечные сутки длятся 24 часа.\n\n"
    "Страница 2\nАстрономия    /    Движение Земли    /    2\nНаклон земной оси\n"
    "Ось вращения Земли отклонена от перпендикуляра к плоскости её\n"
    "орбиты примерно на 23,4 градуса.\nПроверь себя. Почему в полушариях разные сезоны?"
)
BOARD = "Смена дня и ночи\n— в\nSS\nSS\nСолнце Земля\nЗемля вращается вокруг своей оси."
NOTEBOOK = (
    "|\n\n| Движение Земли\n\n| Земля делает полный оборот\n\n‚ вокруг Солнца за один год."
    "\n\n| 1 год = 365 суток и еще около 6 часов\n| 4 года по 6 часов дают ещё одни сутки.\n\n|"
)


async def test_pdf_questions_are_about_the_lesson_and_keep_verbatim_evidence(
    demo: Settings,
) -> None:
    service = AIService(demo)
    notes = await service.generate_notes(ORBIT, language="ru")
    assert all(point in ORBIT for point in notes.key_points_json)
    assert "по\nорбите" in notes.key_points_json[0]
    assert all(label not in notes.model_dump_json() for label in ("Страница", "Астрономия", "/"))
    assert notes.flashcards[0].question == "Демо · Вокруг чего вращается Земля?"
    assert notes.flashcards[0].answer == "своей оси"
    assert "24 часа" in [card.answer for card in notes.flashcards]
    assert "23,4" in [card.answer for card in notes.flashcards]
    quiz = await service.generate_quiz(ORBIT, notes.key_points_json, language="ru")
    assert [q.options[q.correct_index] for q in quiz.questions] == [
        card.answer for card in notes.flashcards
    ]
    guide = await ExamAI(demo).section("Лекция 1\n" + notes.structured_markdown)
    assert guide.questions == [notes.flashcards[0].question]
    exam = SmartOralExam(difficulty="normal", ticket=guide.questions[0], answer="Своей оси.")
    evidence = Evidence(title="Орбита", moments=[Moment(start=0, text=ORBIT)])
    followup = await Examiner(demo).evaluate(exam, evidence)
    assert isinstance(followup, Followup)
    assert followup.question == "Демо · Что объясняет смену дня и ночи?"


@pytest.mark.parametrize(
    ("text", "answer"),
    [(BOARD, "своей оси"), (NOTEBOOK, "365 суток и еще около 6 часов")],
)
async def test_photo_notes_skip_ocr_artifacts(demo: Settings, text: str, answer: str) -> None:
    notes = await AIService(demo).generate_notes(text, language="ru")
    assert all(point in text for point in notes.key_points_json)
    assert notes.flashcards[0].answer == answer
    assert all(noise not in notes.model_dump_json() for noise in ("|", "SS", "‚", "Солнце Земля"))
    assert "вокруг Солнца за один год." not in notes.key_points_json


async def test_empty_footer_chunk_does_not_break_long_notes_or_hide_equations(
    demo: Settings,
) -> None:
    demo.ai_chunk_chars = 1000
    service = AIService(demo)
    text = " ".join(f"определение{i}" for i in range(350))[:4000] + "\nСтраница 7\nSS\n|"
    notes = await service.generate_notes(text, language="ru")
    assert all(point in text for point in notes.key_points_json)
    assert "Страница" not in notes.model_dump_json()
    assert "не удалось" not in notes.model_dump_json()
    formula = await service.generate_notes("Слайд 1\nx = 2", language="ru")
    assert formula.key_points_json == ["x = 2"] and formula.flashcards[0].answer == "2"


async def test_course_tutor_ranks_the_answer_above_related_titles_and_quotes_the_original(
    demo: Settings,
) -> None:
    speed = "Путь, м\n300\nВремя, с\n60\nСредняя скорость равна 300 / 60 = 5 м/с."
    excerpts = [
        Excerpt(uuid4(), uuid4(), name, None, raw, 1)
        for name, raw in [
            ("Доска", BOARD),
            ("Тетрадь", NOTEBOOK),
            ("Орбита", ORBIT),
            ("Путь", speed),
        ]
    ]
    tutor = CourseTutor(demo)
    for question, phrase, source in (
        ("Почему на Земле день сменяется ночью?", "Вращение объясняет смену дня и ночи", 2),
        ("Какой наклон земной оси?", "23,4 градуса", 2),
        ("Чему равна средняя скорость велосипеда?", "300 / 60 = 5 м/с", 3),
    ):
        answer, sources = await tutor.answer(question, [], excerpts)
        assert phrase in answer and "Страница" not in answer
        assert [ref.quote for ref in sources] == [excerpts[source].text]


async def test_exam_and_course_tutor_use_real_sources_and_conversation(demo: Settings) -> None:
    first, second = EXAMPLES[:2]
    text = f"Лекция 1\n{first.markdown}\n\nЛекция 2\n{second.markdown}"
    guide = await ExamAI(demo).section(text)
    assert ["Демо · " + item.cards[0][0] for item in (first, second)] == guide.questions
    assert all(term.definition.startswith("Демо · ") for term in guide.terms)
    assert first.title in guide.structured_markdown and second.title in guide.structured_markdown
    excerpts = [
        Excerpt(uuid4(), uuid4(), "Документ", None, "Вращение Земли определяет сутки.", 1),
        Excerpt(uuid4(), uuid4(), "Запись", 12.5, "Оборот Земли вокруг Солнца определяет год.", 1),
    ]
    tutor = CourseTutor(demo)
    question = "Что определяет сутки и год?"
    answer, sources = await tutor.answer(question, [], excerpts)
    assert answer.startswith("Демо · ")
    assert [s.quote for s in sources] == [excerpt.text for excerpt in excerpts]
    assert [s.start for s in sources] == [None, 12.5]
    history = [TutorTurn(question=question, answer=answer)]
    _, continued = await tutor.answer("Объясни подробнее", history, excerpts)
    assert continued == sources
    assert await tutor.answer("Что такое фотосинтез?", history, excerpts) == (INSUFFICIENT, [])


async def test_oral_exam_distinguishes_followup_and_demo_grade(demo: Settings) -> None:
    examiner = Examiner(demo)
    exam = SmartOralExam(difficulty="normal", ticket="Что такое год?", answer="Оборот Земли.")
    material = Evidence(
        title="Астрономия",
        moments=[Moment(start=7, text="Земля совершает оборот вокруг Солнца за год.")],
    )
    followup = await examiner.evaluate(exam, material)
    assert isinstance(followup, Followup) and followup.question != exam.ticket
    assert followup.question.startswith("Демо · ")
    exam.followup = followup.question
    exam.second_answer = "Земля совершает оборот вокруг Солнца за год."
    result = await examiner.evaluate(exam, material)
    assert isinstance(result, Grade)
    assert "демостенда" in result.explanation and result.sources == [1]


async def test_translation_is_an_explicit_example_for_every_target(demo: Settings) -> None:
    service = AIService(demo)
    responses = set()
    for language in LANGUAGES.values():
        response = await service.translate_notes("Другое содержание", language)
        assert "Пример перевода" in response and "Другое содержание" not in response
        responses.add(response)
    assert len(responses) == len(LANGUAGES)


async def test_long_demo_translation_uses_one_example_without_the_student_text(
    demo: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = AIService(demo)
    complete = AsyncMock(wraps=service._completion)
    monkeypatch.setattr(service, "_completion", complete)
    text = "Текст длинного конспекта. " * 450
    result = await service.translate_notes(text, "German")
    assert result.count("## Пример перевода") == 1
    assert result.count("Ich fahre mit dem Fahrrad zur Schule.") == 1
    complete.assert_awaited_once()
    assert "конспекта" not in complete.await_args.args[1]
    with pytest.raises(AIUnavailable):
        await service.translate_notes("  ", "German")
    complete.assert_awaited_once()


@pytest.mark.parametrize(
    ("base_url", "model"), [(BASE + "/v1", "local-model"), ("", "local-simulation")]
)
async def test_other_translators_keep_all_text_even_if_one_demo_setting_matches(
    demo: Settings, monkeypatch: pytest.MonkeyPatch, base_url: str, model: str
) -> None:
    demo.ai_base_url, demo.ai_model = base_url, model
    service = AIService(demo)
    complete = AsyncMock(side_effect=lambda instruction, content, **kwargs: content)
    monkeypatch.setattr(service, "_completion", complete)
    text = "Текст длинного конспекта. " * 450 + "Последняя строка."
    translated = await service.translate_notes(text, "German")
    assert complete.await_count == 3
    assert " ".join(translated.split()) == " ".join(text.split())


async def test_demo_readiness_checks_the_loaded_catalogue(monkeypatch: pytest.MonkeyPatch) -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as client:
        assert (await client.get("/ready")).json() == {"status": "ready"}
        monkeypatch.setattr("app.demo.local_ai.EXAMPLES", [])
        assert (await client.get("/ready")).status_code == 503


async def test_invalid_requests_never_echo_material_or_log_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sentinel = "PRIVATE-LECTURE-CONTENT"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": sentinel}]},
        )
        assert response.status_code == 400
        assert sentinel not in response.text and sentinel not in caplog.text
        assert (await client.get("/docs")).status_code == 404
