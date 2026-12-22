import os

import httpx


def send_message(chat_id: str, text: str) -> None:
    """Send a message to one chat. The bot token is the single shared secret;
    each user is identified only by the chat id stored on their record."""
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    response = httpx.post(url, json={"chat_id": chat_id, "text": text}, timeout=15.0)
    response.raise_for_status()
