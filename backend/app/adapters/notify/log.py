import logging

from app.adapters.notify.base import EmailMessage

logger = logging.getLogger("app.notify")


class LogNotifier:
    """NOTIFY_EMAIL=off. Bodies carry one-time codes, so they are logged in dev only."""

    def __init__(self, show_body: bool) -> None:
        self._show_body = show_body

    async def send_email(self, message: EmailMessage) -> None:
        if self._show_body:
            logger.info("Email (not sent) to %s: %s\n%s", message.to, message.subject, message.body)
        else:
            logger.info("Email (not sent) to %s: %s", message.to, message.subject)
