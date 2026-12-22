"""One-time-code linking of a Telegram chat to a user record.

`link_telegram` (a tool) issues a single-use code and a t.me deep link. The
user taps it and starts the bot; Telegram then POSTs a `/start <code>` update
to the webhook route, which calls `redeem` to bind the chat id to the record.
Only a hash of the code is stored.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone

from services import users as users_service

CODE_TTL_MINUTES = 10


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def issue_code(user_id: str) -> tuple[str, datetime]:
    code = secrets.token_urlsafe(12)  # URL-safe alphabet is valid in a Telegram start parameter
    expires = datetime.now(timezone.utc) + timedelta(minutes=CODE_TTL_MINUTES)
    users_service.update_record(
        user_id, telegram_link={"hash": _hash(code), "expires_at": expires.isoformat()}
    )
    return code, expires


def redeem(code: str, chat_id: str) -> str | None:
    """Bind chat_id to the user holding this code. Returns the user id, or None if the
    code is unknown or expired. Single use: the code is cleared on success."""
    record = users_service.find_by_link_hash(_hash(code))
    if record is None:
        return None
    link = record.get("telegram_link") or {}
    if datetime.fromisoformat(link["expires_at"]) < datetime.now(timezone.utc):
        users_service.update_record(record["id"], telegram_link=None)
        return None
    users_service.update_record(record["id"], telegram_chat_id=str(chat_id), telegram_link=None)
    return record["id"]


class RateLimiter:
    """Sliding-window limiter for the unauthenticated webhook route."""

    def __init__(self, limit: int, window_seconds: float):
        self._limit = limit
        self._window = window_seconds
        self._hits: deque[float] = deque()
        self._lock = threading.Lock()

    def allow(self) -> bool:
        now = time.monotonic()
        with self._lock:
            while self._hits and self._hits[0] <= now - self._window:
                self._hits.popleft()
            if len(self._hits) >= self._limit:
                return False
            self._hits.append(now)
            return True
