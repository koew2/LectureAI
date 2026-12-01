from unittest.mock import AsyncMock, Mock

import pytest
from httpx import AsyncClient
from pydantic import ValidationError

from app.core.config import Settings, get_settings
from app.db import create_database_engine
from app.main import app


async def test_database_engine_hides_sql_parameters(settings: Settings) -> None:
    engine = create_database_engine(settings)
    try:
        assert engine.sync_engine.hide_parameters is True
    finally:
        await engine.dispose()


def test_invalid_configuration_excludes_input_in_errors(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    invalid_url = "wrong-driver://app:synthetic-secret@database/test"
    values = settings.model_dump()
    values["database_url"] = invalid_url
    with pytest.raises(ValidationError) as validation:
        Settings(_env_file=None, **values)
    assert "synthetic-secret" not in str(validation.value)

    monkeypatch.setattr("app.core.config.Settings", Mock(side_effect=validation.value))
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="database_url") as startup:
            get_settings()
    finally:
        get_settings.cache_clear()
    assert "synthetic-secret" not in str(startup.value)
    assert startup.value.__suppress_context__


async def test_readiness_handles_postgres_connection_errors(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = Mock()
    session.execute = AsyncMock(side_effect=ConnectionRefusedError("private address"))
    context = AsyncMock()
    context.__aenter__.return_value = session
    monkeypatch.setattr(app.state, "session_factory", Mock(return_value=context), raising=False)

    response = await client.get("/ready")
    assert response.status_code == 503
    assert response.json() == {"detail": "Database is unavailable"}
