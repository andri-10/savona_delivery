import logging
import re
import sys

from app.core.config import Settings

_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


class RedactingFormatter(logging.Formatter):
    """Replaces known secret values (JWT secret, Fernet key, robot tokens) in the fully
    formatted record, including tracebacks (e.g. httpx errors that carry a URL with a token).

    A last line of defence: code must still never log secrets on purpose.
    """

    def __init__(self, fmt: str, secrets: list[str]) -> None:
        super().__init__(fmt)
        self._secrets = [s for s in secrets if len(s) >= 6]

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text


_QUERY_TOKEN = re.compile(r"(token=)[^&\s\"]+")


class QueryTokenFilter(logging.Filter):
    """SSE stream tokens travel in `?token=` (EventSource cannot send headers): hide them in
    access logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = _QUERY_TOKEN.sub(r"\1***", message)
        if redacted != message:
            record.msg = redacted
            record.args = None
        return True


def configure_logging(settings: Settings) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(RedactingFormatter(_FORMAT, settings.secret_values()))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(settings.log_level.upper())
    # uvicorn installs its own handlers; route them through ours.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, QueryTokenFilter) for f in access.filters):
        access.addFilter(QueryTokenFilter())
    # httpx logs full request URLs at INFO; cloud URLs may carry an access token.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
