from email.message import EmailMessage as MimeMessage

import aiosmtplib

from app.adapters.notify.base import EmailMessage
from app.core.config import Settings


class SmtpNotifier:
    """Sends email over SMTP (Mailpit in dev: http://localhost:8025)."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def send_email(self, message: EmailMessage) -> None:
        s = self._settings
        mime = MimeMessage()
        mime["From"] = s.smtp_from
        mime["To"] = message.to
        mime["Subject"] = message.subject
        mime.set_content(message.body)
        await aiosmtplib.send(
            mime,
            hostname=s.smtp_host,
            port=s.smtp_port,
            username=s.smtp_user,
            password=s.smtp_password.get_secret_value() or None,
            start_tls=s.smtp_starttls,
            use_tls=s.smtp_tls,
            timeout=10,
        )
