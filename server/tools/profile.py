import os
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastmcp import FastMCP

from services import telegram_link
from services import users as users_service
from services.users import current_user


def _require_control_plane() -> None:
    if not users_service.control_plane_enabled():
        raise ValueError("profiles are stored in the control plane, which is not configured on this server")


def _profile() -> dict:
    user = current_user()
    return {
        "email": user.email,
        "timezone": user.timezone,
        "telegram_linked": bool(user.telegram_chat_id),
    }


# Claim values that are safe and useful to echo back to the caller who holds the token.
_ECHOED_CLAIMS = ("sub", "email", "email_verified", "iss", "aud", "sid", "exp", "iat")


def _whoami() -> dict:
    """What the server sees for this request, without needing a control-plane record."""
    token = users_service.get_access_token()
    if token is None:
        auth = "none (stdio or local dev)"
        claims: dict = {}
    else:
        claims = getattr(token, "claims", None) or {}
        auth = "static token (owner)" if claims.get("lifedb_owner") else "oauth access token"
    result: dict = {
        "auth": auth,
        "sub": claims.get("sub"),
        "email_claim_present": "email" in claims,
        "claims": {k: claims[k] for k in _ECHOED_CLAIMS if k in claims},
        "claim_names": sorted(claims),
    }
    try:
        user = current_user()
        result["resolved_user"] = {"user_id": user.user_id, "email": user.email}
    except Exception as e:  # noqa: BLE001 - report why, e.g. not invited yet
        result["resolved_user"] = None
        result["resolve_error"] = str(e)
    return result


def register(mcp: FastMCP) -> None:
    @mcp.tool
    def whoami() -> dict:
        """Who the server thinks is calling: the token's stable user id (`sub`), which claims it
        carries, and which life-db account it maps to. For diagnosing sign-in problems."""
        return _whoami()

    @mcp.tool
    def get_profile() -> dict:
        """The caller's profile: timezone and whether Telegram reminders are linked."""
        return _profile()

    @mcp.tool
    def update_profile(timezone: str | None = None, unlink_telegram: bool = False) -> dict:
        """Set the caller's IANA timezone (e.g. 'America/New_York') and/or unlink Telegram.

        Take the timezone from your own context when the user has not stated one;
        ask them only if you have none.
        """
        user = current_user()
        _require_control_plane()
        changes: dict = {}
        if timezone is not None:
            try:
                ZoneInfo(timezone)
            except (ZoneInfoNotFoundError, ValueError):
                raise ValueError(f"'{timezone}' is not an IANA timezone name (e.g. 'Europe/Berlin')")
            changes["timezone"] = timezone
        if unlink_telegram:
            changes["telegram_chat_id"] = None
        if not changes:
            raise ValueError("nothing to update: pass timezone and/or unlink_telegram=True")
        # The owner may not have a control-plane record yet; create it from the env values.
        if users_service.get_record(user.user_id) is None:
            raise ValueError("this account has no profile record yet; ask the administrator to run 'users seed-owner'")
        users_service.update_record(user.user_id, **changes)
        return _profile()

    @mcp.tool
    def link_telegram() -> dict:
        """Start linking the caller's Telegram chat for reminders.

        Returns a single-use code (valid 10 minutes) and a t.me link. Tell the user to
        open the link and press Start in Telegram; the bot confirms when it is linked.
        """
        user = current_user()
        _require_control_plane()
        bot = os.environ.get("TELEGRAM_BOT_USERNAME")
        if not bot:
            raise ValueError("the Telegram bot username is not configured on this server")
        if users_service.get_record(user.user_id) is None:
            raise ValueError("this account has no profile record yet; ask the administrator to run 'users seed-owner'")
        code, expires = telegram_link.issue_code(user.user_id)
        return {
            "code": code,
            "link": f"https://t.me/{bot}?start={code}",
            "expires_at": expires.isoformat(),
        }
