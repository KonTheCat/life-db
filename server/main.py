import asyncio
import hmac
import html
import logging
import os
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

load_dotenv()

logging.basicConfig(level=logging.INFO)

from services import keyvault  # noqa: E402

keyvault.bootstrap_env(
    {
        "TELEGRAM_BOT_TOKEN": "telegram-bot-token",
        "TELEGRAM_WEBHOOK_SECRET": "telegram-webhook-secret",
    }
)

from services import environment  # noqa: E402
from services.auth import get_auth_provider  # noqa: E402
from services.telegram_link import RateLimiter  # noqa: E402

logger = logging.getLogger("personal_db.calls")

# Calls per minute one user may make. Everything shares one Cosmos account, one embeddings
# deployment and one queue, so a runaway client must not be able to starve the others.
CALLS_PER_MINUTE = 120


class UserLoggingMiddleware(Middleware):
    """Log the user id and tool name of every call (never the content) and rate-limit per user."""

    def __init__(self, calls_per_minute: int = CALLS_PER_MINUTE):
        self._limit = calls_per_minute
        self._limiters: dict[str, RateLimiter] = {}

    async def on_call_tool(self, context, call_next):
        from services import users

        try:
            user_id = (await asyncio.to_thread(users.current_user)).user_id
        except Exception as e:  # noqa: BLE001 - the tool itself reports this to the caller
            logger.warning("call with unresolved user: tool=%s reason=%s", context.message.name, e)
        else:
            logger.info("call user=%s tool=%s", user_id, context.message.name)
            limiter = self._limiters.setdefault(user_id, RateLimiter(self._limit, 60))
            if not limiter.allow():
                raise ToolError(f"rate limit of {self._limit} calls per minute reached; wait a moment and retry")
        return await call_next(context)


mcp = FastMCP(
    environment.display_name(),
    instructions=environment.server_instructions(),
    auth=get_auth_provider(),
    middleware=[UserLoggingMiddleware()],
    mask_error_details=True,
)


def ping(message: str = "pong") -> str:
    """Echo a message back. Used to confirm the server is reachable end-to-end."""
    return f"{environment.display_name()} says: {message}"


from tools import (  # noqa: E402  (after load_dotenv, before tool registration)
    admin,
    attachments,
    documents,
    export,
    notifications,
    profile,
    schema,
    search,
    time_tool,
)
from tools.registrar import ToolRegistrar  # noqa: E402

_registrar = ToolRegistrar(mcp)
_registrar.tool(ping)
for _module in (schema, documents, search, notifications, profile, export, admin, attachments, time_tool):
    _module.register(_registrar)


_STATIC_DIR = Path(__file__).parent / "static"

# Public page, outside OAuth like the webhook: it only explains the service. No
# external requests (fonts, scripts, images), so the CSP can shut everything else off.
_LANDING_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
        "img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "public, max-age=300",
}


_DEV_BANNER = (
    '<p role="note" style="margin:0;padding:10px 16px;text-align:center;font-weight:600;'
    'background:#b45309;color:#fff">Development instance: test data only, may be wiped at any time.</p>'
)


@mcp.custom_route("/", methods=["GET", "HEAD"])
async def landing_page(request: Request) -> HTMLResponse:
    """What LifeDB is, how to get access and how to connect it."""
    from services.auth import canonical_url

    base = canonical_url(os.environ.get("MCP_BASE_URL") or str(request.base_url))
    page = (_STATIC_DIR / "index.html").read_text(encoding="utf-8")
    page = page.replace("{{SERVER_NAME}}", html.escape(environment.display_name()))
    page = page.replace("{{ENV_BANNER}}", _DEV_BANNER if environment.is_dev() else "")
    page = page.replace("{{CONNECTOR_URL}}", html.escape(f"{base}/mcp"))
    # The host Claude's sandbox must be allowed to reach: where upload/download links point.
    storage_host = urlsplit(os.environ.get("AZURE_STORAGE_ACCOUNT_URL", "")).hostname or "*.blob.core.windows.net"
    page = page.replace("{{STORAGE_HOST}}", html.escape(storage_host))
    return HTMLResponse(page, headers=_LANDING_HEADERS)


_webhook_limiter = None


@mcp.custom_route("/telegram/webhook", methods=["POST"])
async def telegram_webhook(request: Request) -> JSONResponse:
    """Inbound Telegram updates, used only to link a chat via `/start <code>`.

    Outside OAuth by necessity (Telegram cannot send a bearer token), so it
    checks Telegram's secret-token header, rate-limits, and acts on nothing but
    a valid, unexpired, single-use code.
    """
    from services import telegram as telegram_service
    from services import telegram_link

    global _webhook_limiter
    if _webhook_limiter is None:
        _webhook_limiter = telegram_link.RateLimiter(limit=30, window_seconds=60)

    expected = os.environ.get("TELEGRAM_WEBHOOK_SECRET")
    supplied = request.headers.get("x-telegram-bot-api-secret-token", "")
    if not expected or not hmac.compare_digest(supplied, expected):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    if not _webhook_limiter.allow():
        return JSONResponse({"error": "rate limited"}, status_code=429)

    try:
        update = await request.json()
        message = update.get("message") or {}
        text = (message.get("text") or "").strip()
        chat_id = str((message.get("chat") or {}).get("id") or "")
    except Exception:  # noqa: BLE001 - malformed body: acknowledge and ignore
        return JSONResponse({"ok": True})

    parts = text.split(maxsplit=1)
    if parts and parts[0].split("@")[0] == "/start" and len(parts) == 2 and chat_id:
        user_id = await asyncio.to_thread(telegram_link.redeem, parts[1].strip(), chat_id)
        reply = (
            "Linked. Reminders from life-db will arrive in this chat."
            if user_id
            else "That link has expired or was already used. Ask Claude for a new one."
        )
        try:
            await asyncio.to_thread(telegram_service.send_message, chat_id, reply)
        except Exception:  # noqa: BLE001
            logger.exception("could not send Telegram link confirmation")
    return JSONResponse({"ok": True})


def main() -> None:
    mcp.run(
        transport="http",
        host=os.environ.get("MCP_HOST", "0.0.0.0"),
        port=int(os.environ.get("MCP_PORT", "8000")),
    )


if __name__ == "__main__":
    main()
