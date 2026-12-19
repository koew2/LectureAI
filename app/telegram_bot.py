"""Opt-in long polling process. Run once with python -m app.telegram_bot."""

import asyncio
import logging
from datetime import UTC, datetime

import httpx
from redis.asyncio import Redis
from telegram import Bot
from telegram.error import Conflict, InvalidToken, RetryAfter, TelegramError

from app.core.config import Settings, get_settings
from app.db import create_session_factory
from app.services.rate_limit import RateLimiter, RedisCounterStore
from app.services.smart_review_reminders import notify_reviews
from app.services.telegram import TelegramService
from app.services.telegram_link import enabled

logger = logging.getLogger(__name__)


class ConfigurationError(RuntimeError):
    """Public startup error. Do not include an API response, token or URL."""


async def check_bot(bot: Bot, settings: Settings) -> None:
    if not bot.username or bot.username.lower() != settings.telegram_bot_username.lower():
        raise ConfigurationError("BOT_TOKEN does not match TELEGRAM_BOT_USERNAME.")
    if (await bot.get_webhook_info()).url:
        raise ConfigurationError("An active webhook exists. Polling stopped without changing it.")


async def poll(service: TelegramService) -> None:
    offset = None
    while True:
        try:
            updates = await service.bot.get_updates(
                offset=offset, timeout=20, allowed_updates=["message", "callback_query"]
            )
        except (Conflict, InvalidToken):
            logger.error("Polling stopped: unauthorized or another bot consumer is active.")
            raise
        except RetryAfter as exc:
            retry = exc.retry_after
            await asyncio.sleep(retry if isinstance(retry, int) else retry.total_seconds())
            continue
        except TelegramError as exc:
            logger.warning("Telegram polling delayed (%s)", type(exc).__name__)
            await asyncio.sleep(5)
            continue
        for item in updates:
            try:
                await service.handle(item)
            except Exception as exc:
                # Never log a traceback containing the token, /start payload or message.
                logger.warning("Telegram update failed (%s)", type(exc).__name__)
            offset = item.update_id + 1


async def watch_results(service: TelegramService) -> None:
    while True:
        try:
            await service.notify()
        except Exception as exc:
            logger.warning("Telegram result check failed (%s)", type(exc).__name__)
        await asyncio.sleep(5)


async def watch_reviews(service: TelegramService) -> None:
    while True:
        try:
            await notify_reviews(service, datetime.now(UTC))
        except Exception as exc:
            logger.warning("Review reminder check failed (%s)", type(exc).__name__)
        await asyncio.sleep(30)


async def run(settings: Settings) -> None:
    token = settings.bot_token.get_secret_value().strip()
    if not token or not enabled(settings):
        raise ConfigurationError("Set BOT_TOKEN, TELEGRAM_BOT_USERNAME and TELEGRAM_PUBLIC_URL.")
    async with Bot(token) as bot:
        await check_bot(bot, settings)
        factory = create_session_factory(settings)
        try:
            async with (
                Redis.from_url(
                    settings.redis_url, socket_connect_timeout=2, socket_timeout=2
                ) as redis,
                httpx.AsyncClient() as http,
            ):
                service = TelegramService(
                    settings, factory, RateLimiter(RedisCounterStore(redis)), bot, http
                )
                async with asyncio.TaskGroup() as group:
                    group.create_task(poll(service))
                    group.create_task(watch_results(service))
                    group.create_task(watch_reviews(service))
        finally:
            await factory.kw["bind"].dispose()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    for name in ("httpx", "httpcore", "telegram"):
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        asyncio.run(run(get_settings()))
    except ConfigurationError as exc:
        raise SystemExit(str(exc)) from None
    except Exception as exc:
        raise SystemExit(f"Telegram bot stopped ({type(exc).__name__}).") from None


if __name__ == "__main__":
    main()
