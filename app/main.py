"""ASGI application. Run with `uvicorn app.main:app`."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api import (
    admin,
    audio,
    auth,
    billing,
    docs,
    exams,
    exports,
    lectures,
    material_moments,
    materials,
    options,
    progress,
    quizzes,
    referrals,
    smart_oral,
    smart_plan,
    smart_review,
    smart_tutor,
    subjects,
    telegram,
    trials,
)
from app.core.config import get_settings
from app.db import create_session_factory
from app.recovery import watch_lectures
from app.services.event_log import record_event
from app.services.rate_limit import RateLimiter, RedisCounterStore

logger = logging.getLogger(__name__)


class SafeErrorMiddleware:
    """Keep unhandled HTTP exceptions out of the server traceback log."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = False

        async def track_response(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, track_response)
        except Exception as exc:
            if started:
                # Abort an incomplete stream without handing its original traceback to Uvicorn.
                raise RuntimeError(f"HTTP response interrupted ({type(exc).__name__})") from None
            logger.error("Request failed (%s)", type(exc).__name__)
            response = await application_error_handler(Request(scope, receive), exc)
            await response(scope, receive, send)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    factory = create_session_factory(settings)
    app.state.session_factory = factory
    # Guest access always requires shared limits, even on a local installation.
    redis_client = Redis.from_url(
        settings.redis_url,
        socket_connect_timeout=2,
        socket_timeout=2,
        decode_responses=True,
    )
    app.state.rate_limiter = RateLimiter(RedisCounterStore(redis_client))
    monitor = asyncio.create_task(watch_lectures(factory, settings))
    try:
        yield
    finally:
        monitor.cancel()
        with suppress(asyncio.CancelledError):
            await monitor
        app.state.rate_limiter = None
        await redis_client.aclose()
        engine = factory.kw["bind"]
        if isinstance(engine, AsyncEngine):
            await engine.dispose()


app = FastAPI(
    title="LectureAI API",
    version="0.1.0",
    description="Audio lectures → transcription, structured notes, flashcards and AI tutor.",
    lifespan=lifespan,
    openapi_url=None,
    docs_url=None,
    redoc_url=None,
)
app.add_middleware(SafeErrorMiddleware)
app.include_router(auth.router, prefix="/api/v1")
app.include_router(billing.router, prefix="/api/v1")
app.include_router(admin.router, prefix="/api/v1")
app.include_router(lectures.router, prefix="/api/v1")
app.include_router(materials.router, prefix="/api/v1")
app.include_router(material_moments.router, prefix="/api/v1")
app.include_router(exams.router, prefix="/api/v1")
app.include_router(smart_oral.router, prefix="/api/v1")
app.include_router(smart_plan.router, prefix="/api/v1")
app.include_router(smart_review.router, prefix="/api/v1")
app.include_router(smart_tutor.router, prefix="/api/v1")
app.include_router(subjects.router, prefix="/api/v1")
app.include_router(telegram.router, prefix="/api/v1")
app.include_router(referrals.router, prefix="/api/v1")
app.include_router(progress.router, prefix="/api/v1")
app.include_router(quizzes.router, prefix="/api/v1")
app.include_router(audio.router, prefix="/api/v1")
app.include_router(exports.router, prefix="/api/v1")
app.include_router(trials.router, prefix="/api/v1")
app.include_router(options.router, prefix="/api/v1")
app.include_router(docs.router)
web_dir = Path(__file__).with_name("web")


class WebAssets(StaticFiles):
    """Revalidate unversioned module imports after a release, keeping ETag support."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        if path.endswith((".js", ".css", ".json")):
            response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/assets", WebAssets(directory=web_dir / "assets"), name="assets")


@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    return FileResponse(web_dir / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/admin", include_in_schema=False)
async def admin_page() -> FileResponse:
    return FileResponse(web_dir / "admin.html", headers={"Cache-Control": "no-cache"})


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Do not echo invalid passwords, JWTs or other request data into error bodies."""
    errors = [{"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": errors})


async def application_error_handler(request: Request, exc: Exception) -> JSONResponse:
    if request.url.path.startswith("/api/v1/"):
        factory = getattr(request.app.state, "session_factory", None)
        if factory is not None:
            try:
                async with factory() as session:
                    await record_event(
                        session,
                        "api_error",
                        user_id=getattr(request.state, "event_user_id", None),
                        error=exc,
                        status_code=500,
                    )
            except Exception as log_error:
                logger.warning("Could not write API error event (%s)", type(log_error).__name__)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


@app.get("/health", tags=["Health"])
async def health() -> dict[str, str]:
    """Liveness: process is accepting requests."""
    return {"status": "ok"}


@app.get("/ready", tags=["Health"])
async def ready(request: Request) -> dict[str, str]:
    """Readiness: the API can connect to PostgreSQL."""
    try:
        async with request.app.state.session_factory() as session:
            await session.execute(text("SELECT 1"))
    except (SQLAlchemyError, OSError):
        raise HTTPException(status_code=503, detail="Database is unavailable") from None
    return {"status": "ready"}
