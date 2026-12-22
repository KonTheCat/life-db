"""User lifecycle admin script: add, list, disable, export, delete users.

Run from the developer's machine under `az login`:

    uv run python admin/users.py add friend@example.com [--tier dedicated] [--invite]
    uv run python admin/users.py list
    uv run python admin/users.py disable friend@example.com
    uv run python admin/users.py export friend@example.com --out ./exports
    uv run python admin/users.py delete friend@example.com
    uv run python admin/users.py seed-owner
    uv run python admin/users.py set-webhook https://<host>

Needs the same environment as the server (COSMOS_*, AZURE_STORAGE_ACCOUNT_URL,
CONTROL_DATABASE_NAME, ...). The WorkOS API key comes from Key Vault secret
`workos-api-key` (AZURE_KEY_VAULT_URL) or the WORKOS_API_KEY variable; it never
lives on the web app.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))

import httpx  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

load_dotenv()

from services import cosmos as cosmos_service  # noqa: E402
from services import keyvault  # noqa: E402
from services import provisioning  # noqa: E402
from services import storage as storage_service  # noqa: E402
from services import users as users_service  # noqa: E402

WORKOS_API = "https://api.workos.com"
SYSTEM_CONTAINERS = cosmos_service.SYSTEM_CONTAINER_NAMES


# --- WorkOS (endpoints per WorkOS User Management docs; verify against the
# live API during Phase 0 before relying on them) ------------------------------


def _workos_key() -> str:
    key = os.environ.get("WORKOS_API_KEY") or keyvault.get_secret("workos-api-key")
    if not key:
        raise SystemExit("WorkOS API key not found (Key Vault secret 'workos-api-key' or WORKOS_API_KEY)")
    return key


def _workos(method: str, path: str, **kwargs) -> dict:
    response = httpx.request(
        method, f"{WORKOS_API}{path}", headers={"Authorization": f"Bearer {_workos_key()}"}, timeout=30, **kwargs
    )
    response.raise_for_status()
    return response.json() if response.content else {}


def workos_create_user(email: str) -> str:
    return _workos("POST", "/user_management/users", json={"email": email, "email_verified": True})["id"]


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
    _workos("DELETE", f"/user_management/users/{workos_user_id}")


# --- helpers ------------------------------------------------------------------


def _record_or_exit(email: str) -> dict:
    record = users_service.find_by_email(email)
    if record is None:
        raise SystemExit(f"no user with email {email}")
    return record


def _collection_count(record: dict) -> int:
    ctx = users_service.context_from_record(record)
    names = [c["id"] for c in cosmos_service.get_database(ctx).list_containers()]
    return sum(1 for n in names if n not in SYSTEM_CONTAINERS)


ONBOARDING = """
Onboarding steps for {email}:
  1. In Claude: Customize > Connectors > Add custom connector.
  2. Server URL: {url}
  3. Click "Sign in now" and use {email} (a one-time code is emailed).
  4. Choose "Use Claude's published identity" as the OAuth client.
  Note: the sign-in page shows an authkit.app address and the email comes from WorkOS.
"""


# --- commands -----------------------------------------------------------------


def cmd_add(args) -> None:
    email = args.email.strip().lower()
    if users_service.find_by_email(email):
        raise SystemExit(f"{email} already exists")
    records = users_service.list_records()

    if args.tier == "dedicated":
        name = args.account or f"lifedb-{provisioning.new_database_name()[2:]}"
        placement = provisioning.create_account(
            name,
            os.environ["COSMOS_RESOURCE_GROUP"],
            os.environ.get("LOCATION", "eastus2"),
            os.environ["MANAGED_IDENTITY_PRINCIPAL_ID"],
        )
    else:
        used = {}
        for r in records:
            used.setdefault(r["cosmos_account"], users_service.context_from_record(r))
        counts = {acct: cosmos_service.count_account_resources(ctx) for acct, ctx in used.items()}
        placement = provisioning.pick_shared_account(records, counts)
        if placement is None:
            name = args.account or f"lifedb-s{len(used) + 1}"
            placement = provisioning.create_account(
                name,
                os.environ["COSMOS_RESOURCE_GROUP"],
                os.environ.get("LOCATION", "eastus2"),
                os.environ["MANAGED_IDENTITY_PRINCIPAL_ID"],
            )

    user_id = provisioning.new_database_name()[2:]
    record = {
        "id": user_id,
        "email": email,
        "tier": args.tier,
        "status": users_service.STATUS_INVITED,
        "database": f"u-{user_id}",
        "blob_container": f"u-{user_id}",
        "timezone": None,
        "telegram_chat_id": None,
        "workos_user_id": None,
        "created_at": users_service.now_iso(),
        **placement,
    }
    if args.invite:
        workos_invite(email)  # the record binds to the WorkOS user at first sign-in, by email
    else:
        record["workos_user_id"] = workos_create_user(email)
        record["status"] = users_service.STATUS_ACTIVE
    provisioning.provision_user(record)
    users_service.save_record(record)
    print(f"added {email} as {user_id} on account {placement['cosmos_account']} ({args.tier})")
    print(ONBOARDING.format(email=email, url=os.environ.get("MCP_BASE_URL", "<server url>").rstrip("/") + "/mcp"))


def cmd_list(_args) -> None:
    for r in sorted(users_service.list_records(), key=lambda r: r.get("email") or ""):
        last = workos_last_sign_in(r["workos_user_id"]) if r.get("workos_user_id") else None
        print(
            f"{r.get('email') or r['id']:<32} {r.get('status'):<9} {r.get('tier', 'shared'):<9} "
            f"db={r['database']:<12} collections={_collection_count(r):<3} last_sign_in={last or '-'}"
        )


def cmd_disable(args) -> None:
    record = _record_or_exit(args.email)
    users_service.update_record(record["id"], status=users_service.STATUS_DISABLED)
    revoked = workos_revoke_sessions(record["workos_user_id"]) if record.get("workos_user_id") else 0
    print(f"disabled {args.email}; revoked {revoked} session(s). Calls fail within ~{users_service.CACHE_SECONDS}s.")


def _export(record: dict, out_dir: Path) -> Path:
    ctx = users_service.context_from_record(record)
    target = out_dir / f"{record.get('email') or record['id']}-{record['id']}"
    (target / "blobs").mkdir(parents=True, exist_ok=True)
    database = cosmos_service.get_database(ctx)
    for container_props in database.list_containers():
        name = container_props["id"]
        container = database.get_container_client(name)
        with open(target / f"{name}.jsonl", "w", encoding="utf-8") as f:
            for item in container.query_items(query="SELECT * FROM c", enable_cross_partition_query=True):
                f.write(json.dumps(item) + "\n")
    blobs = storage_service._get_service_client().get_container_client(ctx.blob_container)
    for blob in blobs.list_blobs():
        path = target / "blobs" / blob.name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(blobs.download_blob(blob.name).readall())
    archive = shutil.make_archive(str(target), "zip", target)
    shutil.rmtree(target)
    return Path(archive)


def cmd_export(args) -> None:
    archive = _export(_record_or_exit(args.email), Path(args.out))
    print(f"exported to {archive}")


def cmd_delete(args) -> None:
    record = _record_or_exit(args.email)
    typed = input(f"This permanently deletes {args.email} and ALL their data. Type the email to confirm: ")
    if typed.strip().lower() != args.email.strip().lower():
        raise SystemExit("confirmation did not match; nothing deleted")
    archive = _export(record, Path(args.out))
    print(f"exported to {archive}")
    provisioning.deprovision_user(record)
    if record.get("workos_user_id"):
        workos_delete_user(record["workos_user_id"])
    users_service.delete_record(record["id"])
    print(f"deleted {args.email}")


def cmd_seed_owner(_args) -> None:
    """Write the owner's control-plane record from the current environment (Phase 1 step 2 / Phase 3 step 6)."""
    if users_service.get_record(users_service.OWNER_ID):
        raise SystemExit("owner record already exists")
    ctx = users_service.owner_from_env()
    record = {
        "id": users_service.OWNER_ID,
        "email": os.environ.get("OWNER_EMAIL"),
        "tier": "shared",
        "status": users_service.STATUS_ACTIVE,
        "cosmos_endpoint": ctx.cosmos_endpoint,
        "cosmos_account": ctx.cosmos_account,
        "cosmos_resource_group": ctx.cosmos_resource_group,
        "database": ctx.database,
        "blob_container": ctx.blob_container,
        "timezone": ctx.timezone,
        "telegram_chat_id": ctx.telegram_chat_id,
        "workos_user_id": os.environ.get("OWNER_WORKOS_USER_ID"),
        "created_at": users_service.now_iso(),
    }
    users_service.save_record(record)
    print("owner record written (existing database and blob container; nothing moved)")


def cmd_set_webhook(args) -> None:
    secret = os.environ.get("TELEGRAM_WEBHOOK_SECRET") or keyvault.get_secret("telegram-webhook-secret")
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or keyvault.get_secret("telegram-bot-token")
    if not secret or not token:
        raise SystemExit("need telegram-webhook-secret and telegram-bot-token (Key Vault or environment)")
    url = args.base_url.rstrip("/") + "/telegram/webhook"
    r = httpx.post(
        f"https://api.telegram.org/bot{token}/setWebhook",
        json={"url": url, "secret_token": secret, "allowed_updates": ["message"]},
        timeout=15,
    )
    r.raise_for_status()
    print(f"webhook set to {url}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("add")
    p.add_argument("email")
    p.add_argument("--tier", choices=["shared", "dedicated"], default="shared")
    p.add_argument("--invite", action="store_true", help="send a WorkOS invitation instead of creating the user")
    p.add_argument("--account", help="name for a newly created Cosmos account")
    p.set_defaults(fn=cmd_add)

    sub.add_parser("list").set_defaults(fn=cmd_list)

    p = sub.add_parser("disable")
    p.add_argument("email")
    p.set_defaults(fn=cmd_disable)

    p = sub.add_parser("export")
    p.add_argument("email")
    p.add_argument("--out", default="./exports")
    p.set_defaults(fn=cmd_export)

    p = sub.add_parser("delete")
    p.add_argument("email")
    p.add_argument("--out", default="./exports")
    p.set_defaults(fn=cmd_delete)

    sub.add_parser("seed-owner").set_defaults(fn=cmd_seed_owner)

    p = sub.add_parser("set-webhook")
    p.add_argument("base_url")
    p.set_defaults(fn=cmd_set_webhook)

    args = parser.parse_args()
    keyvault.bootstrap_env({})
    if not users_service.control_plane_enabled():
        raise SystemExit("CONTROL_DATABASE_NAME is not set")
    args.fn(args)


if __name__ == "__main__":
    main()
