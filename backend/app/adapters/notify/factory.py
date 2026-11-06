import logging
from functools import lru_cache
from typing import Annotated

from fastapi import Depends

from app.adapters.notify.base import EmailMessage, Notifier
from app.adapters.notify.email import SmtpNotifier
from app.adapters.notify.log import LogNotifier
from app.core.config import get_settings

logger = logging.getLogger("app.notify")


@lru_cache
def get_notifier() -> Notifier:
    settings = get_settings()
    if settings.notify_email == "smtp":
        return SmtpNotifier(settings)
    return LogNotifier(show_body=settings.app_env == "dev")


NotifierDep = Annotated[Notifier, Depends(get_notifier)]


async def send_quietly(notifier: Notifier, message: EmailMessage) -> None:
    """For background tasks after the response: a mail outage must not break the request."""
    try:
        await notifier.send_email(message)
    except Exception as exc:
        logger.warning("Email to %s failed: %s", message.to, type(exc).__name__)
