"""Which deployment this is, from the LIFEDB_ENV variable: `prod` (the default) or `dev`.

Both deployments offer Claude the same tools, so everything a person or a model sees
(server name, sign-in page, landing page, Telegram messages) takes its name from here.
"""

from __future__ import annotations

import os

PROD = "prod"
DEV = "dev"

_DISPLAY_NAMES = {PROD: "LifeDB", DEV: "LifeDB Dev"}

_DEV_INSTRUCTIONS = (
    "This is LifeDB Dev, the development copy of LifeDB. It holds test data only and may be wiped at any time. "
    "Use it only when the user explicitly asks for LifeDB Dev or the dev instance. For anything the user wants "
    "to keep, or to look up about their life, use the LifeDB connector instead; if that one is not available, "
    "say so rather than using this one."
)


def current() -> str:
    """The environment name. An unknown value is an error, so a typo in a dev deployment
    stops the server instead of making it present itself as production."""
    value = (os.environ.get("LIFEDB_ENV") or PROD).strip().lower()
    if value not in _DISPLAY_NAMES:
        raise RuntimeError(f"LIFEDB_ENV must be one of {', '.join(_DISPLAY_NAMES)}, got {value!r}")
    return value


def is_dev() -> bool:
    return current() == DEV


def display_name() -> str:
    return _DISPLAY_NAMES[current()]


def label(text: str) -> str:
    """Mark text that a person or the model will read as coming from dev; unchanged in prod."""
    return f"[DEV] {text}" if is_dev() else text


def server_instructions() -> str | None:
    """What the server tells the model about itself when it connects."""
    return _DEV_INSTRUCTIONS if is_dev() else None
