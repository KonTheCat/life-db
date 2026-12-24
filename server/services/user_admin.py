"""Owner-side user lifecycle: add, list, disable, enable, delete.

Shared by the owner-only MCP tools (`tools/admin.py`) and the break-glass admin
script (`admin/users.py`). Nothing here reads another user's *content*: it works
on control-plane records, per-user resources (create/drop) and WorkOS accounts.

The WorkOS API key is read from Key Vault (`workos-api-key`) or the WORKOS_API_KEY
variable at the moment of use. It is never cached, put in the environment or logged.
"""

from __future__ import annotations

import logging
import os
import re

import httpx

from services import cosmos as cosmos_service
from services import keyvault, provisioning
from services import users as users_service
from services.users import UserError

logger = logging.getLogger("personal_db.admin")

WORKOS_API = "https://api.workos.com"
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

ONBOARDING = """Onboarding steps for {email}:
  1. In Claude: Customize > Connectors > Add custom connector.
  2. Server URL: {url}
  3. Click "Sign in now" and use {email} (a one-time code is emailed).
  4. Choose "Use Claude's published identity" as the OAuth client."""


# --- WorkOS -------------------------------------------------------------------


def _workos_key() -> str:
    key = os.environ.get("WORKOS_API_KEY") or keyvault.get_secret("workos-api-key")
    if not key:
        raise UserError("the WorkOS API key is not available (Key Vault secret 'workos-api-key')")
    return key


def _workos(method: str, path: str, **kwargs) -> dict:
    try:
        response = httpx.request(
            method,
            f"{WORKOS_API}{path}",
            headers={"Authorization": f"Bearer {_workos_key()}"},
            timeout=30,
            **kwargs,
        )
    except httpx.HTTPError as e:
        raise UserError(f"could not reach WorkOS: {type(e).__name__}") from None
    if response.status_code >= 400:
        try:
            detail = response.json().get("message") or response.text[:200]
        except ValueError:
            detail = response.text[:200]
        raise UserError(f"WorkOS {method} {path.split('?')[0]} failed ({response.status_code}): {detail}")
    return response.json() if response.content else {}


def workos_find_user(email: str) -> dict | None:
    data = _workos("GET", "/user_management/users", params={"email": email}).get("data", [])
    return data[0] if data else None


def workos_create_user(email: str) -> tuple[str, bool]:
    """Create a verified WorkOS user. Returns (id, created_now); reuses an existing user with that email."""
    existing = workos_find_user(email)
    if existing:
        # An unverified account may have been registered by someone who does not own the
        # address; binding a record to it would hand them this user's data at sign-in.
        if not existing.get("email_verified"):
            raise UserError(
                f"a WorkOS account for {email} already exists but its email is not verified; "
                "delete it in WorkOS (or verify it yourself) before adding this user"
            )
        return existing["id"], False
    return _workos("POST", "/user_management/users", json={"email": email, "email_verified": True})["id"], True


def workos_invite(email: str) -> None:
    _workos("POST", "/user_management/invitations", json={"email": email})


def workos_revoke_sessions(workos_user_id: str) -> int:
    sessions = _workos("GET", f"/user_management/users/{workos_user_id}/sessions").get("data", [])
    for s in sessions:
        _workos("POST", "/user_management/sessions/revoke", json={"session_id": s["id"]})
    return len(sessions)


def workos_last_sign_in(workos_user_id: str) -> str | None:
    return _workos("GET", f"/user_management/users/{workos_user_id}").get("last_sign_in_at")


def workos_delete_user(workos_user_id: str) -> None:
    try:
        _workos("DELETE", f"/user_management/users/{workos_user_id}")
    except UserError as e:
        if "(404)" not in str(e):  # already gone is fine
            raise


# --- helpers ------------------------------------------------------------------


def _audit(action: str, actor: str, target: str) -> None:
    logger.info("admin action=%s actor=%s target=%s", action, actor, target)


def _actor_id(actor: users_service.UserContext | None) -> str:
    return actor.user_id if actor else "script"


def _normalize_email(email: str) -> str:
    email = (email or "").strip().lower()
    if not _EMAIL.match(email):
        raise UserError(f"'{email}' is not a valid email address")
    return email


def _find(email: str) -> dict:
    record = users_service.find_by_email(_normalize_email(email))
    if record is None:
        raise UserError(f"no user with email {email.strip().lower()}")
    return record


def _guard_target(record: dict, actor: users_service.UserContext | None) -> None:
    if users_service.ROLE_OWNER in users_service._roles_of(record):
        raise UserError("the owner account cannot be disabled or deleted this way")
    if actor is not None and record["id"] == actor.user_id:
        raise UserError("you cannot do this to your own account")


def _collection_count(record: dict) -> int | None:
    try:
        ctx = users_service.context_from_record(record)
        names = [c["id"] for c in cosmos_service.get_database(ctx).list_containers()]
        return sum(1 for n in names if n not in cosmos_service.SYSTEM_CONTAINER_NAMES)
    except Exception:  # noqa: BLE001 - a broken user database must not hide the rest of the list
        return None


def _summary(record: dict) -> dict:
    return {
        "user_id": record["id"],
        "email": record.get("email"),
        "status": record.get("status"),
        "tier": record.get("tier", "shared"),
        "roles": list(users_service._roles_of(record)),
    }


# --- placement ----------------------------------------------------------------


def _choose_placement(records: list[dict], tier: str, account_name: str | None, allow_new_account: bool) -> dict:
    used: dict[str, users_service.UserContext] = {}
    for r in records:
        used.setdefault(r["cosmos_account"], users_service.context_from_record(r))
    counts = {acct: cosmos_service.count_account_resources(ctx) for acct, ctx in used.items()}

    if tier == "shared":
        placement = provisioning.pick_shared_account(records, counts)
        if placement is not None:
            return placement
    if not allow_new_account:
        detail = ", ".join(f"{a}: {n}" for a, n in counts.items())
        raise UserError(
            f"no shared account has headroom for another user (a new user is admitted only while an account "
            f"stays at or below {provisioning.PLACEMENT_CEILING} of {cosmos_service.ACCOUNT_RESOURCE_LIMIT} "
            f"databases and collections; in use: {detail}). Add an account with the admin script."
        )
    name = account_name or (
        f"lifedb-{provisioning.new_database_name()[2:]}" if tier == "dedicated" else f"lifedb-s{len(used) + 1}"
    )
    return provisioning.create_account(
        name,
        os.environ["COSMOS_RESOURCE_GROUP"],
        os.environ.get("LOCATION", "eastus2"),
        os.environ["MANAGED_IDENTITY_PRINCIPAL_ID"],
    )


# --- operations ---------------------------------------------------------------


def list_users(*, with_last_sign_in: bool = True) -> list[dict]:
    rows = []
    for r in sorted(users_service.list_records(), key=lambda r: r.get("email") or ""):
        row = _summary(r)
        row["collections"] = _collection_count(r)
        last = None
        if with_last_sign_in and r.get("workos_user_id"):
            try:
                last = workos_last_sign_in(r["workos_user_id"])
            except UserError:
                last = None
        row["last_sign_in"] = last
        rows.append(row)
    return rows


def add_user(
    email: str,
    *,
    send_invitation: bool = False,
    tier: str = "shared",
    account_name: str | None = None,
    allow_new_account: bool = False,
    actor: users_service.UserContext | None = None,
) -> dict:
    email = _normalize_email(email)
    if tier not in ("shared", "dedicated"):
        raise UserError("tier must be 'shared' or 'dedicated'")
    if users_service.find_by_email(email):
        raise UserError(f"{email} already exists")
    records = users_service.list_records()
    placement = _choose_placement(records, tier, account_name, allow_new_account)

    user_id = provisioning.new_database_name()[2:]
    record = {
        "id": user_id,
        "email": email,
        "roles": [],
        "tier": tier,
        "status": users_service.STATUS_INVITED,
        "database": f"u-{user_id}",
        "blob_container": f"u-{user_id}",
        "timezone": None,
        "telegram_chat_id": None,
        "workos_user_id": None,
        "created_at": users_service.now_iso(),
        **placement,
    }
    created_workos_id = None
    try:
        if send_invitation:
            workos_invite(email)  # the record binds to the WorkOS user at first sign-in, by email
        else:
            workos_id, created_now = workos_create_user(email)
            record["workos_user_id"] = workos_id
            record["status"] = users_service.STATUS_ACTIVE
            created_workos_id = workos_id if created_now else None
        provisioning.provision_user(record)
        users_service.save_record(record)
    except Exception:
        # Leave nothing half-made behind: re-running the add must start clean.
        if created_workos_id:
            try:
                workos_delete_user(created_workos_id)
            except Exception:  # noqa: BLE001
                logger.warning("add_user cleanup: could not remove the WorkOS user it created")
        try:
            provisioning.deprovision_user(record)
        except Exception:  # noqa: BLE001
            pass
        raise
    _audit("add", _actor_id(actor), user_id)
    result = _summary(record)
    result["onboarding"] = ONBOARDING.format(
        email=email, url=os.environ.get("MCP_BASE_URL", "<server url>").rstrip("/") + "/mcp"
    )
    return result


def disable_user(email: str, *, actor: users_service.UserContext | None = None) -> dict:
    record = _find(email)
    _guard_target(record, actor)
    users_service.update_record(record["id"], status=users_service.STATUS_DISABLED)
    _audit("disable", _actor_id(actor), record["id"])
    result = _summary({**record, "status": users_service.STATUS_DISABLED})
    result["note"] = f"calls from this user fail within about {users_service.CACHE_SECONDS} seconds"
    if record.get("workos_user_id"):
        try:
            result["sessions_revoked"] = workos_revoke_sessions(record["workos_user_id"])
        except UserError as e:
            result["warning"] = f"disabled, but the WorkOS sessions could not be revoked: {e}"
    return result


def enable_user(email: str, *, actor: users_service.UserContext | None = None) -> dict:
    record = _find(email)
    if record.get("status") != users_service.STATUS_DISABLED:
        raise UserError(f"{record.get('email')} is not disabled (status: {record.get('status')})")
    status = users_service.STATUS_ACTIVE if record.get("workos_user_id") else users_service.STATUS_INVITED
    users_service.update_record(record["id"], status=status)
    _audit("enable", _actor_id(actor), record["id"])
    return _summary({**record, "status": status})


def delete_user(email: str, confirm_email: str, *, actor: users_service.UserContext | None = None) -> dict:
    """Permanently remove a user's database, blob container, WorkOS account and record.

    There is no export: the account must already be disabled, the typed email must
    match, and recovery is from Azure-side backups.
    """
    record = _find(email)
    _guard_target(record, actor)
    if (confirm_email or "").strip().lower() != (record.get("email") or "").lower():
        raise UserError("confirm_email must repeat the user's email exactly; nothing was deleted")
    if record.get("status") != users_service.STATUS_DISABLED:
        raise UserError("disable the user first; only a disabled account can be deleted")
    # Data first, record last: a failed run can simply be repeated.
    provisioning.deprovision_user(record)
    if record.get("workos_user_id"):
        workos_delete_user(record["workos_user_id"])
    users_service.delete_record(record["id"])
    _audit("delete", _actor_id(actor), record["id"])
    return {"deleted": record.get("email"), "user_id": record["id"]}

