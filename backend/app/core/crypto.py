"""Encryption for secrets the app must show again later (TR4 access codes, D13).

FERNET_KEY comes from `.env`; prod and real robots (ROBOT_MODE=lan|cloud) refuse to start
without a valid one (core/config.py). Only in dev/test with fake robots does an invalid or empty
key fall back to one derived from JWT_SECRET, so a fresh checkout works; a warning says so.
"""

import base64
import hashlib
import hmac
import logging
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import get_settings
from app.core.logging import register_secret

logger = logging.getLogger("app.crypto")


@lru_cache
def _key() -> bytes:
    settings = get_settings()
    raw = settings.fernet_key.get_secret_value()
    try:
        Fernet(raw)
        return raw.encode()
    except ValueError:
        if settings.app_env == "prod" or settings.robot_mode != "fake":
            raise  # config validation refuses this first; never a derivable key on real robots
        logger.warning("FERNET_KEY is not a valid Fernet key; using a dev key from JWT_SECRET")
        seed = b"savona-dev-fernet\0" + settings.jwt_secret.get_secret_value().encode()
        return base64.urlsafe_b64encode(hashlib.sha256(seed).digest())


def encrypt(value: str) -> str:
    register_secret(value)  # whatever we encrypt (TR4 codes) never shows up in a log line
    return Fernet(_key()).encrypt(value.encode()).decode()


def decrypt(token: str) -> str | None:
    """None when the token was made with another key (rotated FERNET_KEY) or is damaged."""
    try:
        value = Fernet(_key()).decrypt(token.encode()).decode()
    except InvalidToken:
        return None
    register_secret(value)  # also after a restart, when the code was encrypted by another run
    return value


def keyed_hash(value: str) -> str:
    """HMAC-SHA256 under a key derived from FERNET_KEY: a short code cannot be brute-forced
    from the hash alone."""
    key = hashlib.sha256(b"savona-hash\0" + _key()).digest()
    return hmac.new(key, value.encode(), hashlib.sha256).hexdigest()
