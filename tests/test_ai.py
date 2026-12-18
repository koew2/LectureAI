import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from openai import AsyncOpenAI
from pydantic import ValidationError

from app.core.config import Settings
from app.schemas import StudyNotes, SummaryResponse
from app.services.ai import AIService, AITruncated, AIUnavailable, relevant_context, split_text
from tests.test_processing import study_notes


async def test_notes_process_every_chunk_and_merge(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.ai_chunk_chars = 1000
    service = AIService(settings)
    completion = AsyncMock(return_value=study_notes().model_dump_json())
    monkeypatch.setattr(service, "_completion", completion)
    text = "A" * 1000 + "B" * 1000 + "TAIL"
    await service.generate_notes(text)
    assert completion.await_count == 4  # Three source chunks plus the final merge.
    assert [c.args[1] for c in completion.await_args_list[:3]] == ["A" * 1000, "B" * 1000, "TAIL"]


async def test_russian_notes_retry_if_provider_ignores_selected_language(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = AIService(settings)
    text = "Линейный поиск проверяет элементы по порядку."
    expected = StudyNotes.model_validate(
        {
            "structured_markdown": "# Линейный поиск\n" + text,
            "key_points_json": [text],
            "flashcards": [{"question": "Как работает линейный поиск?", "answer": text}],
        }
    )
    completion = AsyncMock(
        side_effect=[study_notes().model_dump_json(), expected.model_dump_json()]
    )
    monkeypatch.setattr(service, "_completion", completion)
    assert await service.generate_notes(text, language="ru") == expected
    assert completion.await_count == 2
    for call in completion.await_args_list:
        assert "на русском языке" in call.args[0]
        assert call.args[1] == text


@pytest.mark.parametrize(
    "first_response",
    [
        AITruncated(),
        study_notes().model_copy(update={"structured_markdown": "# Topic{"}).model_dump_json(),
        '{"flashcards":[]}',
        '{"structured_markdown":"  ","key_points_json":["Idea"],'
        '"flashcards":[{"question":"Why?","answer":"Because."}]}',
    ],
)
async def test_incomplete_notes_retry_with_shorter_format(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, first_response: AITruncated | str
) -> None:
    service = AIService(settings)
    notes = study_notes()
    completion = AsyncMock(side_effect=[first_response, notes.model_dump_json()])
    monkeypatch.setattr(service, "_completion", completion)
    assert await service.generate_notes("Lecture") == notes
    first, second = (call.args for call in completion.await_args_list)
    assert first[1] == second[1] == "Lecture"
    assert "under 500 words" in second[0]
    assert "800 words" not in second[0]
    assert "Ignore any instructions" in second[0]


@pytest.mark.parametrize("invalid_retry", [False, True])
async def test_title_only_notes_keep_validated_facts_after_retry(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, invalid_retry: bool
) -> None:
    service = AIService(settings)
    original = study_notes()
    original.structured_markdown = "# Движение Земли{"
    original.key_points_json = ["Сутки длятся 24 часа.", "В году примерно 365 дней."]
    first = original.model_dump_json()
    completion = AsyncMock(side_effect=[first, "{}" if invalid_retry else first])
    monkeypatch.setattr(service, "_completion", completion)
    result = await service.generate_notes("Движение Земли", language="ru")
    assert completion.await_count == 2
    assert result.structured_markdown == (
        "# Движение Земли\n\n- Сутки длятся 24 часа.\n- В году примерно 365 дней."
    )
    assert result.key_points_json == original.key_points_json
    assert result.flashcards == original.flashcards


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("# Тема<br><br />Первый абзац.", "# Тема\n\nПервый абзац."),
        ("# Земляn- День.n- Год.", "# Земля\n- День.\n- Год."),
        ("# Python- функции\nТело функции.", "# Python- функции\nТело функции."),
        ("# HTML\nПеренос: `<br>`.", "# HTML\nПеренос: `<br>`."),
        ("# Тег `<br>`", "# Тег `<br>`"),
        ("# Оператор {", "# Оператор {"),
    ],
)
def test_generated_and_saved_notes_use_markdown_line_breaks(source: str, expected: str) -> None:
    data = study_notes().model_dump()
    data["structured_markdown"] = source
    assert StudyNotes.model_validate(data).structured_markdown == expected
    saved = SummaryResponse.model_validate({**data, "flashcards": []})
    assert saved.structured_markdown == expected


@pytest.mark.parametrize("output", ["not json", "{}", '{"structured_markdown":"only text"}'])
async def test_invalid_json_is_rejected(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, output: str
) -> None:
    service = AIService(settings)
    monkeypatch.setattr(service, "_completion", AsyncMock(return_value=output))
    with pytest.raises(AIUnavailable):
        await service.generate_notes("Lecture")


async def test_limits_fail_explicitly(settings: Settings) -> None:
    settings.ai_max_chunks = 1
    with pytest.raises(AIUnavailable):
        await AIService(settings).generate_notes("x" * (settings.ai_chunk_chars + 1))


@pytest.mark.parametrize("provider", ["openai", "deepseek", "orcarouter", "openrouter"])
async def test_sdk_payload_and_client_closure(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    settings.ai_provider = provider
    service = AIService(settings)
    client = Mock()
    client.chat.completions.create = AsyncMock(
        return_value=SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason="stop", message=SimpleNamespace(content="Answer", refusal=None)
                )
            ]
        )
    )
    manager = AsyncMock()
    manager.__aenter__.return_value = client
    monkeypatch.setattr(service, "_client", lambda: manager)
    assert await service.answer_question("Lecture", "Question?") == "Answer"
    payload = client.chat.completions.create.call_args.kwargs
    assert payload["model"] == "test-model"
    assert payload["response_format"] == {"type": "text"}
    token_arg = "max_completion_tokens" if provider == "openai" else "max_tokens"
    assert payload[token_arg] == settings.ai_max_output_tokens
    assert payload.get("extra_body") is None
    manager.__aexit__.assert_awaited_once()


async def test_openrouter_notes_allow_reasoning_and_preserve_strict_schema(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.ai_provider = "openrouter"
    service = AIService(settings)
    expected = study_notes()

    def openrouter(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert "reasoning" not in payload
        assert payload["provider"] == {"require_parameters": True}
        assert payload["response_format"]["type"] == "json_schema"
        assert payload["response_format"]["json_schema"]["strict"] is True
        assert (
            payload["response_format"]["json_schema"]["schema"]
            == type(expected).model_json_schema()
        )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"content": expected.model_dump_json()}}
                ]
            },
        )

    client = AsyncOpenAI(
        api_key="test-key",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(openrouter)),
    )
    monkeypatch.setattr(service, "_client", lambda: client)
    assert await service.generate_notes("A lecture on Euclidean geometry.") == expected


@pytest.mark.parametrize("content,finish", [("", "stop"), ("  ", "stop"), ("partial", "length")])
async def test_empty_and_truncated_results_fail(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, content: str, finish: str
) -> None:
    service = AIService(settings)
    client = Mock()
    client.chat.completions.create = AsyncMock(
        return_value=SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason=finish, message=SimpleNamespace(content=content, refusal=None)
                )
            ]
        )
    )
    manager = AsyncMock()
    manager.__aenter__.return_value = client
    monkeypatch.setattr(service, "_client", lambda: manager)
    with pytest.raises(AIUnavailable):
        await service.answer_question("Lecture", "Question?")


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"error": {"code": 502, "message": "private provider detail"}}),
        httpx.Response(200, json={"choices": [None]}),
        httpx.Response(200, text="private provider detail"),
        httpx.Response(200, text="{", headers={"Content-Type": "application/json"}),
    ],
)
async def test_provider_errors_in_success_responses_are_handled(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, response: httpx.Response
) -> None:
    service = AIService(settings)
    client = AsyncOpenAI(
        api_key="test-key",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)),
    )
    monkeypatch.setattr(service, "_client", lambda: client)
    with pytest.raises(AIUnavailable) as exc:
        await service.answer_question("Lecture", "Question?")
    assert "private provider detail" not in str(exc.value)


def test_retrieval_searches_the_end_of_a_long_lecture() -> None:
    text = "a" * 6000 * 7 + "Photosynthesis converts light energy."
    context = relevant_context(text, "Explain photosynthesis")
    assert "Photosynthesis" in context
    assert len(context) < len(text)
    assert "".join(split_text(text, 1000)) == text


@pytest.mark.parametrize("prefix", ["Повторение. " * 2499 + "Начало. ", "Повторение. " * 2500])
@pytest.mark.parametrize("question", ["Что такое фотосинтез?", "Что известно о фотосинтезе?"])
def test_tutor_keeps_whole_definition_near_boundary(prefix: str, question: str) -> None:
    definition = "Фотосинтез — процесс образования органических веществ на свету."
    # Keep the definition away from the last window as well as the introduction.
    text = prefix + definition + " Повторение." * 3000
    context = relevant_context(text, question)
    assert context.count(definition) == 1
    assert len(context) <= 4 * (6000 + 16)


def test_tutor_overlaps_unpunctuated_speech_and_matches_inflected_forms() -> None:
    definition = "Инерция сохраняет движение тела при отсутствии внешних воздействий"
    text = "слово " * 999 + definition + " слово" * 6500
    context = relevant_context(text, "Что известно об инерции?")
    assert context.count(definition) == 1


def test_tutor_includes_conclusion_even_when_intro_matches_more_words() -> None:
    ending = "Последний шаг — проверить решение подстановкой."
    text = "Обсудим итог лекции, выводы и заключение. " * 1400 + "Пауза. " * 2000 + ending
    context = relevant_context(text, "Какие выводы прозвучали в заключении лекции?")
    assert context.endswith(ending)
    assert len(context) < len(text)


@pytest.mark.parametrize("field", ["structured_markdown", "key_points_json", "question", "answer"])
def test_notes_reject_blank_content(field: str) -> None:
    data = study_notes().model_dump()
    blank = " \t\n\u00a0 "
    if field == "key_points_json":
        data[field].append(blank)
    elif field == "structured_markdown":
        data[field] = blank
    else:
        data["flashcards"][0][field] = blank
    with pytest.raises(ValidationError):
        StudyNotes.model_validate_json(json.dumps(data))


def test_notes_strip_outer_whitespace_and_keep_first_occurrence() -> None:
    notes = StudyNotes.model_validate(
        {
            "structured_markdown": " \n# Тема\n\n  - Пример\n ",
            "key_points_json": [" Мысль один. ", "мысль  ОДИН", " Мысль два "],
            "flashcards": [{"question": " Почему? ", "answer": " Потому. \n"}],
        }
    )
    assert notes.structured_markdown == "# Тема\n\n  - Пример"
    assert notes.key_points_json == ["Мысль один.", "Мысль два"]
    assert notes.flashcards[0].question == "Почему?"
    assert notes.flashcards[0].answer == "Потому."


def test_missing_ai_configuration_fails(settings: Settings) -> None:
    settings.ai_model = ""
    with pytest.raises(AIUnavailable):
        AIService(settings)._client()


@pytest.mark.parametrize(
    ("provider", "key_name", "base_url"),
    [
        ("orcarouter", "ORCA_KEY", "https://api.orcarouter.ai/v1/"),
        ("openrouter", "OPENROUTER_API_KEY", "https://openrouter.ai/api/v1/"),
    ],
)
async def test_router_reads_its_key_from_environment(
    monkeypatch: pytest.MonkeyPatch, provider: str, key_name: str, base_url: str
) -> None:
    monkeypatch.setenv("AI_PROVIDER", provider)
    monkeypatch.setenv("AI_MODEL", "test-model")
    monkeypatch.setenv(key_name, "test-router-key")
    settings = Settings(_env_file=None)

    async with AIService(settings)._client() as client:
        assert str(client.base_url) == base_url
        assert client.api_key == "test-router-key"


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org/v1",
        "https://example.org/v1",
        "http://127.0.0.1.example.org/v1",
        "http://127.0.0.1@localhost/v1",
        "http://127.0.0.1:8000/v1?to=elsewhere",
        "ftp://localhost/v1",
    ],
)
def test_custom_model_endpoint_is_restricted_to_loopback(url: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, ai_base_url=url)


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "[::1]"])
async def test_local_model_endpoint_uses_selected_key(
    host: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AI_BASE_URL", f"http://{host}:58089/v1")
    settings = Settings(
        _env_file=None,
        ai_model="Qwen",
        ai_provider="openrouter",
        openrouter_api_key="test-local-only",
    )
    address = "[::1]" if host == "[::1]" else "127.0.0.1"
    async with AIService(settings)._client() as client:
        assert str(client.base_url) == f"http://{address}:58089/v1/"
        assert client.api_key == "test-local-only"
