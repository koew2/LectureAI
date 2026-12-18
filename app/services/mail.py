"""Send registration codes and lecture notifications via SMTP."""

import asyncio
import logging
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models import AudioFile, LectureStatus, User
from app.services.event_log import record_event

logger = logging.getLogger(__name__)


def _send_email(settings: Settings, recipient: str, subject: str, body: str) -> None:
    if not settings.smtp_host or not settings.smtp_from:
        raise OSError("SMTP host and sender are required")
    if settings.smtp_security == "plain" and (
        settings.smtp_require_tls or settings.smtp_username or settings.smtp_password
    ):
        raise OSError("SMTP requires TLS in this configuration")

    message = EmailMessage()
    message["From"] = f"LectureAI <{settings.smtp_from}>"
    message["To"] = recipient
    message["Subject"] = subject
    message["Date"] = formatdate()
    message["Message-ID"] = make_msgid(domain=settings.smtp_from.rsplit("@", 1)[1])
    message.set_content(body)
    tls = ssl.create_default_context()
    connection: smtplib.SMTP
    if settings.smtp_security == "ssl":
        connection = smtplib.SMTP_SSL(
            settings.smtp_host, settings.smtp_port, timeout=8, context=tls
        )
    else:
        connection = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=8)
    with connection:
        if settings.smtp_security == "starttls":
            connection.starttls(context=tls)
        if settings.smtp_username:
            connection.login(settings.smtp_username, settings.smtp_password.get_secret_value())
        connection.send_message(message)


def send_registration_code(settings: Settings, recipient: str, code: str) -> None:
    _send_email(
        settings,
        recipient,
        "Код регистрации LectureAI",
        f"Код регистрации LectureAI — {code}\n\nКод действует 10 минут.\n",
    )


async def notify_lecture_owner(
    session: AsyncSession, settings: Settings, lecture: AudioFile
) -> None:
    """Notify the owner after the lecture outcome has been committed."""
    if lecture.user_id is None or not settings.smtp_host or not settings.smtp_from:
        return

    file_id = lecture.id
    user_id = lecture.user_id
    filename = lecture.filename or f"Лекция {str(file_id)[:8]}"
    successful = lecture.status == LectureStatus.completed
    review = lecture.status == LectureStatus.needs_review
    try:
        owner = await session.get(User, user_id)
        recipient = owner.email if owner is not None else None
        # Release the read transaction before waiting on the mail server.
        await session.rollback()
    except SQLAlchemyError as exc:
        logger.warning(
            "Lecture %s notification recipient unavailable (%s)", file_id, type(exc).__name__
        )
        return
    if recipient is None:
        return

    if successful:
        subject = "LectureAI — лекция готова"
        detail = "Расшифровка, конспект и карточки доступны в разделе «Мои лекции»."
    elif review:
        subject = "LectureAI — проверь язык записи"
        detail = (
            "Открой расшифровку в разделе «Мои лекции». "
            "Подтверди язык или выбери другой, чтобы продолжить обработку."
        )
    else:
        subject = "LectureAI — не удалось обработать лекцию"
        detail = (
            "Открой запись в разделе «Мои лекции». "
            "Там можно проверить причину ошибки и повторить обработку."
        )

    try:
        await asyncio.to_thread(
            _send_email, settings, recipient, subject, f"{filename}\n\n{detail}\n"
        )
    except (OSError, ValueError) as exc:
        logger.warning("Lecture %s notification failed (%s)", file_id, type(exc).__name__)
        await record_event(
            session,
            "lecture_mail_failed",
            user_id=user_id,
            lecture_id=file_id,
            error=exc,
        )
