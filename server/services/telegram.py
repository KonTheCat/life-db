import os

import httpx

from services import environment


class TelegramError(Exception):
    """A failed delivery, described without anything that identifies the bot.

    The bot token is part of the request URL, and httpx puts that URL in its own exception
    text. Delivery errors are stored on the notification and returned to the user, so only
    the status and Telegram's description may leave this module.
    """


def send_message(chat_id: str, text: str) -> None:
    """Send a message to one chat. The bot token is the single shared secret;
    each user is identified only by the chat id stored on their record."""
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    text = environment.label(text)
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        response = httpx.post(url, json={"chat_id": chat_id, "text": text}, timeout=15.0)
    except httpx.HTTPError as e:
        raise TelegramError(f"could not reach Telegram ({type(e).__name__})") from None
    if response.is_success:
        return
    try:
        description = str(response.json().get("description") or "")
    except ValueError:
        description = ""
    description = description.replace(token, "[redacted]")[:200]
    raise TelegramError(f"Telegram refused the message (HTTP {response.status_code}): {description}".rstrip(": ")) from None
