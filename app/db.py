"""Async SQLAlchemy engine lifecycle and request-scoped sessions."""

from collections.abc import AsyncIterator

from fastapi import Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import Pool

from app.core.config import Settings


def create_database_engine(
    settings: Settings, *, poolclass: type[Pool] | None = None
) -> AsyncEngine:
    try:
        return create_async_engine(
            settings.database_url,
            hide_parameters=True,
            pool_pre_ping=poolclass is None,
            poolclass=poolclass,
        )
    except (SQLAlchemyError, ValueError) as exc:
        raise RuntimeError(f"Could not configure the database ({type(exc).__name__})") from None


def create_session_factory(settings: Settings) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(create_database_engine(settings), expire_on_commit=False)


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with factory() as session:
        yield session
