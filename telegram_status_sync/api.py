"""Shared Telegram API routing for the bot and its notification senders."""

import os
import urllib.parse


CLOUD_API = "https://api.telegram.org"


def api_base() -> str:
    value = os.environ.get("TELEGRAM_BOT_API_URL", CLOUD_API).strip().rstrip("/")
    try:
        parsed = urllib.parse.urlsplit(value)
    except ValueError as error:
        raise ValueError("TELEGRAM_BOT_API_URL is invalid") from error
    if (
        parsed.scheme not in {"http", "https"} or not parsed.netloc
        or parsed.username is not None or parsed.password is not None
        or parsed.query or parsed.fragment or parsed.path not in {"", "/"}
    ):
        raise ValueError("TELEGRAM_BOT_API_URL must be an HTTP(S) origin without credentials")
    return value


def bot_url(token: str, method: str) -> str:
    return f"{api_base()}/bot{token}/{method}"


def attachments_enabled() -> bool:
    return os.environ.get("TELEGRAM_EPISODE_ATTACHMENTS", "").lower() == "true"
