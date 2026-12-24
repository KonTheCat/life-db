"""Per-user context and the control-plane store.

Every tool call resolves to exactly one `UserContext` (via `current_user()`)
before it touches any data. The context names the Cosmos account, database and
blob container that belong to the caller; the helpers in `services/cosmos.py`
and `services/storage.py` require it as their first argument, so there is no
way to obtain a container client without one.

The control plane is a Cosmos database (`CONTROL_DATABASE_NAME`, container
`users`, partition key `/id`) holding one record per user. A request carries an
OAuth access token (AuthKit); its `sub` selects the record. A request without a
verified token resolves to nobody -- there is no default or local identity.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

from azure.core import MatchConditions
from azure.cosmos import exceptions as cosmos_exceptions
from fastmcp.server.dependencies import get_access_token

# Who the owner is is decided by this role on the user's record, nothing else.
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


def _control_database_name() -> str:
    name = os.environ.get("CONTROL_DATABASE_NAME")
    if not name:
        raise RuntimeError("CONTROL_DATABASE_NAME is not set; the control-plane database is required")
    return name


def _roles_of(record: dict) -> tuple[str, ...]:
    return tuple(record.get("roles") or ())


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
    """The record holding the owner role."""
    try:
        return _query_one(
            "SELECT * FROM c WHERE ARRAY_CONTAINS(c.roles, @v)", [{"name": "@v", "value": ROLE_OWNER}]
        )
    except cosmos_exceptions.CosmosResourceNotFoundError:
        return None  # the control database or container is not created yet


def find_by_link_hash(code_hash: str) -> dict | None:
    return _query_one(
        "SELECT * FROM c WHERE c.telegram_link.hash = @v", [{"name": "@v", "value": code_hash}]
    )


def list_records() -> list[dict]:
    return list(_control_container().read_all_items())


def save_record(record: dict) -> dict:
    """Create or overwrite a whole record. For changes to an existing one use mutate_record."""
    saved = _control_container().upsert_item(record)
    invalidate(record["id"])
    return saved


def mutate_record(user_id: str, mutate, retries: int = 5) -> dict:
    """Read-modify-write one record under optimistic concurrency.

    The write only lands if nobody changed the record since it was read, so a user's own
    update (profile, Telegram link) can never overwrite an owner's change such as disabling
    the account with a stale copy. `mutate` receives the record and edits it in place.
    """
    container = _control_container()
    for _ in range(retries):
        record = get_record(user_id)
        if record is None:
            raise UserError(f"no user record '{user_id}'")
        mutate(record)
        try:
            saved = container.replace_item(
                item=user_id, body=record, etag=record["_etag"], match_condition=MatchConditions.IfNotModified
            )
        except cosmos_exceptions.CosmosAccessConditionFailedError:
            continue
        invalidate(user_id)
        return saved
    raise UserError("the account record is being changed concurrently; try again")


def update_record(user_id: str, **fields: Any) -> dict:
    return mutate_record(user_id, lambda record: record.update(fields))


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
    record = get_record(user_id)
    if record is None:
        raise UserError(f"unknown user '{user_id}'")
    return _require_active(context_from_record(record))


class _AlreadyBound(Exception):
    pass


def _resolve_workos_user(sub: str, email: str | None) -> UserContext:
    record = find_by_workos_id(sub)
    if record is None and email:
        # First sign-in of an invited user whose record was created by email.
        pending = find_by_email(email)
        if pending is not None and not pending.get("workos_user_id"):

            def bind(r: dict) -> None:
                if r.get("workos_user_id"):  # someone bound it between our read and write
                    raise _AlreadyBound
                r["workos_user_id"] = sub
                if r.get("status") == STATUS_INVITED:
                    r["status"] = STATUS_ACTIVE

            try:
                record = mutate_record(pending["id"], bind)
            except _AlreadyBound:
                record = None
    if record is None:
        raise UserError("no life-db account exists for this sign-in; ask the administrator for an invitation")
    return _require_active(context_from_record(record))


def resolve_token(token) -> UserContext:
    """Turn a verified access token into a user context, by its `sub`.

    There is no fallback: no token, or a token without a subject, is an error.
    """
    if token is None:
        raise UserError("authentication required")
    claims = getattr(token, "claims", None) or {}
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
