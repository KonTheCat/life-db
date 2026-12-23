"""Break-glass admin script for the things the owner tools cannot or should not do.

Day-to-day user management (add, list, disable, enable, delete) is done through the
owner-only MCP tools. This script shares their code and adds what needs more
privilege than the web app has, or happens once:

    uv run python admin/users.py add friend@example.com [--tier dedicated] [--invite] [--account NAME]
    uv run python admin/users.py list
    uv run python admin/users.py disable friend@example.com
    uv run python admin/users.py enable friend@example.com
    uv run python admin/users.py delete friend@example.com
    uv run python admin/users.py seed-owner
    uv run python admin/users.py rekey-owner
    uv run python admin/users.py set-webhook https://<host>

`add` here may create a new Cosmos account (needs MANAGED_IDENTITY_PRINCIPAL_ID); the
tool never does. Run it from your machine under `az login`, with the same environment
as the server (COSMOS_*, AZURE_STORAGE_ACCOUNT_URL, CONTROL_DATABASE_NAME, ...). The
WorkOS API key comes from Key Vault secret `workos-api-key` or WORKOS_API_KEY.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))

import httpx  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

load_dotenv()

from services import keyvault  # noqa: E402
from services import provisioning  # noqa: E402
from services import user_admin  # noqa: E402
from services import users as users_service  # noqa: E402
from services.users import UserError  # noqa: E402


def cmd_add(args) -> None:
    result = user_admin.add_user(
        args.email,
        send_invitation=args.invite,
        tier=args.tier,
        account_name=args.account,
        allow_new_account=True,
    )
    onboarding = result.pop("onboarding")
    print(json.dumps(result, indent=2))
    print(onboarding)


def cmd_list(_args) -> None:
    for r in user_admin.list_users():
        print(
            f"{r['email'] or r['user_id']:<32} {r['status']:<9} {r['tier']:<9} "
            f"roles={','.join(r['roles']) or '-':<6} collections={r['collections']!s:<4} "
            f"last_sign_in={r['last_sign_in'] or '-'}"
        )


def cmd_disable(args) -> None:
    print(json.dumps(user_admin.disable_user(args.email), indent=2))


def cmd_enable(args) -> None:
    print(json.dumps(user_admin.enable_user(args.email), indent=2))


def cmd_delete(args) -> None:
    typed = input(f"This permanently deletes {args.email} and ALL their data (no export). Type the email to confirm: ")
    print(json.dumps(user_admin.delete_user(args.email, typed), indent=2))


def cmd_seed_owner(_args) -> None:
    """Write the owner's control-plane record from the current environment."""
    if users_service.find_owner_record():
        raise SystemExit("an owner record already exists")
    ctx = users_service.owner_from_env()
    record = {
        "id": provisioning.new_database_name()[2:],
        "roles": [users_service.ROLE_OWNER],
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
    print(f"owner record {record['id']} written (existing database and blob container; nothing moved)")


def cmd_rekey_owner(_args) -> None:
    """Give the owner record a normal user id and the owner role (it was keyed 'owner')."""
    old = users_service.get_record(users_service.LEGACY_OWNER_ID)
    if old is None:
        raise SystemExit(f"no record with id '{users_service.LEGACY_OWNER_ID}': nothing to re-key")
    record = {k: v for k, v in old.items() if not k.startswith("_")}
    record["id"] = provisioning.new_database_name()[2:]
    record["roles"] = [users_service.ROLE_OWNER]
    users_service.save_record(record)  # the new record first, so the owner is never missing
    users_service.delete_record(users_service.LEGACY_OWNER_ID)
    print(f"owner re-keyed: {users_service.LEGACY_OWNER_ID} -> {record['id']} (database {record['database']} unchanged)")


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


NEEDS_CONTROL_PLANE = {cmd_add, cmd_list, cmd_disable, cmd_enable, cmd_delete, cmd_seed_owner, cmd_rekey_owner}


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

    for name, fn in (("disable", cmd_disable), ("enable", cmd_enable), ("delete", cmd_delete)):
        p = sub.add_parser(name)
        p.add_argument("email")
        p.set_defaults(fn=fn)

    sub.add_parser("seed-owner").set_defaults(fn=cmd_seed_owner)
    sub.add_parser("rekey-owner").set_defaults(fn=cmd_rekey_owner)

    p = sub.add_parser("set-webhook")
    p.add_argument("base_url")
    p.set_defaults(fn=cmd_set_webhook)

    args = parser.parse_args()
    keyvault.bootstrap_env({})
    if args.fn in NEEDS_CONTROL_PLANE and not users_service.control_plane_enabled():
        raise SystemExit("CONTROL_DATABASE_NAME is not set")
    try:
        args.fn(args)
    except UserError as e:
        raise SystemExit(f"error: {e}")


if __name__ == "__main__":
    main()
