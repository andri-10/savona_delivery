import logging
import re
import sys
import threading
from collections import OrderedDict

from app.core.config import Settings

_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
MIN_SECRET_LEN = 6  # shorter values would mask ordinary words and numbers
# Oldest dropped first: TR4 codes of long-finished missions (a few dozen a day) and robot
# addresses (re-registered on every use) never get near it.
_MAX_REGISTERED = 2_000

_registered: "OrderedDict[str, None]" = OrderedDict()
_registered_lock = threading.Lock()
_by_length: tuple[str, ...] = ()  # cache for the formatter, rebuilt when the registry changes


def register_secret(value: str | None) -> None:
    """Mask `value` in every log line from now on, in this process. For secrets that are not
    settings: TR4 access codes (crypto), robot addresses and namespaces from the database or
    robots.yaml (fleet). Cheap and idempotent: call it wherever such a value is handled."""
    if value is None:
        return
    value = value.strip()
    if len(value) < MIN_SECRET_LEN:
        return
    global _by_length
    with _registered_lock:
        if value in _registered:
            _registered.move_to_end(value)
            return
        _registered[value] = None
        while len(_registered) > _MAX_REGISTERED:
            _registered.popitem(last=False)
        _by_length = ()  # rebuilt on the next log line


def registered_secrets() -> list[str]:
    with _registered_lock:
        return list(_registered)


def _registered_by_length() -> tuple[str, ...]:
    global _by_length
    with _registered_lock:
        if not _by_length and _registered:
            _by_length = tuple(sorted(_registered, key=len, reverse=True))
        return _by_length


class RedactingFormatter(logging.Formatter):
    """Replaces known secret values (settings: JWT secret, Fernet key, robot and planner
    tokens, passwords; plus everything given to `register_secret`) in the fully formatted
    record, including tracebacks (e.g. httpx errors that carry a URL with a token).

    A last line of defence: code must still never log secrets on purpose.
    """

    def __init__(self, fmt: str, secrets: list[str]) -> None:
        super().__init__(fmt)
        self._secrets = sorted(
            {s for s in secrets if len(s) >= MIN_SECRET_LEN}, key=len, reverse=True
        )

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        # Longest first, so a secret containing another one is masked whole.
        for group in (self._secrets, _registered_by_length()):
            for secret in group:
                if secret in text:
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
