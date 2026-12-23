import asyncio
import hmac
import logging
import os

from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp.server.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse

load_dotenv()

logging.basicConfig(level=logging.INFO)

_TRANSPORT = os.environ.get("MCP_TRANSPORT", "stdio")

_auth = None
if _TRANSPORT != "stdio":
    from services import keyvault

    keyvault.bootstrap_env(
        {
            "TELEGRAM_BOT_TOKEN": "telegram-bot-token",
            "MCP_BEARER_TOKEN": "mcp-bearer-token",
            "TELEGRAM_WEBHOOK_SECRET": "telegram-webhook-secret",
        }
    )

    from services.auth import get_auth_provider

    _auth = get_auth_provider()

logger = logging.getLogger("personal_db.calls")


class UserLoggingMiddleware(Middleware):
    """Log the user id and tool name of every call -- never the content."""

    async def on_call_tool(self, context, call_next):
        from services import users

        try:
            user_id = (await asyncio.to_thread(users.current_user)).user_id
        except Exception as e:  # noqa: BLE001 - the tool itself reports this to the caller
            user_id = f"unresolved ({type(e).__name__})"
            logger.warning("call with unresolved user: tool=%s reason=%s", context.message.name, e)
        else:
            logger.info("call user=%s tool=%s", user_id, context.message.name)
        return await call_next(context)


mcp = FastMCP("LifeDB", auth=_auth, middleware=[UserLoggingMiddleware()])


@mcp.tool
def ping(message: str = "pong") -> str:
    """Echo a message back. Used to confirm the server is reachable end-to-end."""
    return f"LifeDB says: {message}"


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

schema.register(mcp)
documents.register(mcp)
search.register(mcp)
notifications.register(mcp)
profile.register(mcp)
export.register(mcp)
admin.register(mcp)
attachments.register(mcp)
time_tool.register(mcp)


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
    if _TRANSPORT == "stdio":
        mcp.run(transport="stdio")
    else:
        mcp.run(
            transport="http",
            host=os.environ.get("MCP_HOST", "0.0.0.0"),
            port=int(os.environ.get("MCP_PORT", "8000")),
        )


if __name__ == "__main__":
    main()
