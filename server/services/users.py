"""Per-user context and the control-plane store.

Every tool call resolves to exactly one `UserContext` (via `current_user()`)
before it touches any data. The context names the Cosmos account, database and
blob container that belong to the caller; the helpers in `services/cosmos.py`
and `services/storage.py` require it as their first argument, so there is no
way to obtain a container client without one.

The control plane is a Cosmos database (`CONTROL_DATABASE_NAME`, container
`users`, partition key `/id`) holding one record per user. When it is not
configured (local dev, or the single-user deployment before multi-user is
switched on) the owner's context is built from the legacy environment
variables, so nothing changes for the existing deployment.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

from azure.cosmos import exceptions as cosmos_exceptions
from fastmcp.server.dependencies import get_access_token

# Record id the single-user deployment used before roles existed. It survives as the
# synthetic id of the environment-built context and as an alias for queued Service Bus
# messages; who the owner *is* is decided by the "owner" role, not by this id.
LEGACY_OWNER_ID = "owner"
ROLE_OWNER = "owner"
CONTROL_CONTAINER = "users"
CACHE_SECONDS = 60

STATUS_INVITED = "invited"
STATUS_ACTIVE = "active"
STATUS_DISABLED = "disabled"


class UserError(ValueError):
    """A caller problem that should reach the agent as a readable tool error."""


@dataclass(frozen=True)
class UserContext:
    user_id: str
    cosmos_endpoint: str
    cosmos_account: str
    cosmos_resource_group: str
    database: str
    blob_container: str
    email: str | None = None
    timezone: str | None = None
    telegram_chat_id: str | None = None
    tier: str = "shared"
    status: str = STATUS_ACTIVE
    roles: tuple[str, ...] = ()
    subscription_id: str | None = field(default=None, compare=False)

    @property
    def is_owner(self) -> bool:
        return ROLE_OWNER in self.roles

    @property
    def account_key(self) -> tuple[str, str, str]:
        return (self.cosmos_endpoint, self.cosmos_account, self.cosmos_resource_group)


# --- environment (legacy single-user) configuration -------------------------


def control_plane_enabled() -> bool:
    return bool(os.environ.get("CONTROL_DATABASE_NAME"))


def _control_database_name() -> str:
    return os.environ["CONTROL_DATABASE_NAME"]


def owner_from_env() -> UserContext:
    """The owner as described by the single-user environment variables."""
    return UserContext(
        user_id=LEGACY_OWNER_ID,
        roles=(ROLE_OWNER,),
        cosmos_endpoint=os.environ["COSMOS_ENDPOINT"],
        cosmos_account=os.environ.get("COSMOS_ACCOUNT_NAME", ""),
        cosmos_resource_group=os.environ.get("COSMOS_RESOURCE_GROUP", ""),
        database=os.environ.get("COSMOS_DATABASE_NAME", "personaldb-dev"),
        blob_container=os.environ.get("STORAGE_CONTAINER_NAME", "attachments"),
        timezone=os.environ.get("USER_TIMEZONE") or None,
        telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID") or None,
        subscription_id=os.environ.get("COSMOS_SUBSCRIPTION_ID"),
    )


def _roles_of(record: dict) -> tuple[str, ...]:
    if "roles" in record:
        return tuple(record["roles"] or ())
    # A record written before roles existed: only the original owner record was ever made that way.
    return (ROLE_OWNER,) if record.get("id") == LEGACY_OWNER_ID else ()


def context_from_record(record: dict) -> UserContext:
    env_sub = os.environ.get("COSMOS_SUBSCRIPTION_ID")
    return UserContext(
        user_id=record["id"],
        roles=_roles_of(record),
        email=record.get("email"),
        cosmos_endpoint=record["cosmos_endpoint"],
        cosmos_account=record["cosmos_account"],
        cosmos_resource_group=record["cosmos_resource_group"],
        database=record["database"],
        blob_container=record["blob_container"],
        timezone=record.get("timezone"),
        telegram_chat_id=record.get("telegram_chat_id"),
        tier=record.get("tier", "shared"),
        status=record.get("status", STATUS_ACTIVE),
        subscription_id=record.get("subscription_id") or env_sub,
    )


# --- control-plane store ------------------------------------------------------


def _control_container():
    # Imported lazily: cosmos.py imports UserContext from this module.
    from services import cosmos as cosmos_service

    client = cosmos_service.get_client(os.environ["COSMOS_ENDPOINT"])
    return client.get_database_client(_control_database_name()).get_container_client(CONTROL_CONTAINER)


def get_record(user_id: str) -> dict | None:
    try:
        return _control_container().read_item(item=user_id, partition_key=user_id)
    except cosmos_exceptions.CosmosResourceNotFoundError:
        return None


def _query_one(query: str, params: list[dict]) -> dict | None:
    rows = list(
        _control_container().query_items(query=query, parameters=params, enable_cross_partition_query=True)
    )
    return rows[0] if rows else None


def find_by_workos_id(workos_user_id: str) -> dict | None:
    return _query_one(
        "SELECT * FROM c WHERE c.workos_user_id = @v", [{"name": "@v", "value": workos_user_id}]
    )


def find_by_email(email: str) -> dict | None:
    return _query_one(
        "SELECT * FROM c WHERE LOWER(c.email) = @v", [{"name": "@v", "value": email.lower()}]
    )


def find_owner_record() -> dict | None:
    """The record holding the owner role (the legacy `owner` id counts until it is re-keyed)."""
    try:
        record = _query_one(
            "SELECT * FROM c WHERE ARRAY_CONTAINS(c.roles, @v)", [{"name": "@v", "value": ROLE_OWNER}]
        )
        return record or get_record(LEGACY_OWNER_ID)
    except cosmos_exceptions.CosmosResourceNotFoundError:
        return None  # the control database or container is not created yet


def find_by_link_hash(code_hash: str) -> dict | None:
    return _query_one(
        "SELECT * FROM c WHERE c.telegram_link.hash = @v", [{"name": "@v", "value": code_hash}]
    )


def list_records() -> list[dict]:
    return list(_control_container().read_all_items())


def save_record(record: dict) -> dict:
    saved = _control_container().upsert_item(record)
    invalidate(record["id"])
    return saved


def update_record(user_id: str, **fields: Any) -> dict:
    record = get_record(user_id)
    if record is None:
        raise UserError(f"no user record '{user_id}'")
    record.update(fields)
    return save_record(record)


def delete_record(user_id: str) -> None:
    _control_container().delete_item(item=user_id, partition_key=user_id)
    invalidate(user_id)


# --- resolution ---------------------------------------------------------------

_cache: dict[str, tuple[float, UserContext]] = {}
_cache_lock = threading.Lock()


def invalidate(user_id: str | None = None) -> None:
    with _cache_lock:
        if user_id is None:
            _cache.clear()
        else:
            _cache.pop(user_id, None)
            for key in [k for k, (_, ctx) in _cache.items() if ctx.user_id == user_id]:
                _cache.pop(key, None)


def _cached(key: str, loader) -> UserContext:
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
    ctx = loader()
    with _cache_lock:
        _cache[key] = (now + CACHE_SECONDS, ctx)
    return ctx


def _require_active(ctx: UserContext) -> UserContext:
    if ctx.status == STATUS_DISABLED:
        raise UserError("this account has been disabled; contact the administrator")
    if ctx.status == STATUS_INVITED:
        raise UserError("this account has not been activated yet; contact the administrator")
    return ctx


def load_user(user_id: str) -> UserContext:
    """Resolve a user by internal id (used by the dispatcher and the admin script)."""
    if control_plane_enabled():
        record = get_record(user_id)
        if record is None and user_id == LEGACY_OWNER_ID:
            # Reminders queued before the owner record was re-keyed still say "owner".
            record = find_owner_record()
        if record is not None:
            return _require_active(context_from_record(record))
    if user_id == LEGACY_OWNER_ID:
        return owner_from_env()
    raise UserError(f"unknown user '{user_id}'")


def _load_owner() -> UserContext:
    if control_plane_enabled():
        record = find_owner_record()
        if record is not None:
            return _require_active(context_from_record(record))
    return owner_from_env()


def resolve_owner() -> UserContext:
    """The user the static token acts as: whoever holds the owner role."""
    return _cached("role:owner", _load_owner)


def _resolve_workos_user(sub: str, email: str | None) -> UserContext:
    if not control_plane_enabled():
        raise UserError("multi-user is not configured on this server")
    record = find_by_workos_id(sub)
    if record is None and email:
        # First sign-in of an invited user whose record was created by email.
        pending = find_by_email(email)
        if pending is not None and not pending.get("workos_user_id"):
            pending["workos_user_id"] = sub
            if pending.get("status") == STATUS_INVITED:
                pending["status"] = STATUS_ACTIVE
            record = save_record(pending)
    if record is None:
        raise UserError("no life-db account exists for this sign-in; ask the administrator for an invitation")
    return _require_active(context_from_record(record))


def resolve_token(token) -> UserContext:
    """Turn an access token (or None) into a user context.

    None means stdio / local dev: the identity named by LIFEDB_DEV_USER, or the
    owner. A static-token caller is the owner. A JWT resolves by its `sub`.
    """
    if token is None:
        dev_user = os.environ.get("LIFEDB_DEV_USER")
        if not dev_user:
            return resolve_owner()
        return _cached(f"dev:{dev_user}", lambda: load_user(dev_user))
    claims = getattr(token, "claims", None) or {}
    if claims.get("lifedb_owner"):
        return resolve_owner()
    sub = claims.get("sub")
    if not sub:
        raise UserError("token has no subject; cannot identify the user")
    # Only a verified address may bind an invited record; an unverified claim is ignored.
    email = claims.get("email") if claims.get("email_verified") is True else None
    return _cached(f"sub:{sub}", lambda: _resolve_workos_user(sub, email))


def current_user() -> UserContext:
    return resolve_token(get_access_token())


def require_owner(ctx: UserContext | None = None) -> UserContext:
    """The caller's context, or a readable error unless they hold the owner role."""
    ctx = ctx or current_user()
    if not ctx.is_owner:
        raise UserError("this action is restricted to the account owner")
    return ctx


async def owner_only_check(_auth_context) -> bool:
    """FastMCP component auth check: show and allow a tool only to the owner.

    Reads the role from the control-plane record (not the token), so revoking it
    takes effect within the cache window. Anyone who cannot be resolved is denied.
    """
    import asyncio

    try:
        return (await asyncio.to_thread(current_user)).is_owner
    except Exception:  # noqa: BLE001 - an unresolved caller is simply not the owner
        return False


def with_profile(ctx: UserContext, **changes) -> UserContext:
    return replace(ctx, **changes)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
