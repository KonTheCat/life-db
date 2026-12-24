"""Break-glass admin script for the things the owner tools cannot or should not do.

Day-to-day user management (add, list, disable, enable, delete) is done through the
owner-only MCP tools. This script shares their code and adds what needs more
privilege than the web app has, or happens once:

    uv run python admin/users.py add friend@example.com [--tier dedicated] [--invite] [--account NAME]
    uv run python admin/users.py list
    uv run python admin/users.py disable friend@example.com
    uv run python admin/users.py enable friend@example.com
    uv run python admin/users.py delete friend@example.com
    uv run python admin/users.py seed-owner OWNER_EMAIL --database DB --blob-container NAME [--timezone TZ] [--workos-user-id ID]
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


def cmd_seed_owner(args) -> None:
    """Write the owner's control-plane record. Run once per deployment (production, staging).

    The owner's database and blob container are named explicitly; nothing is created or
    moved. The record binds to the WorkOS account at first sign-in, by verified email,
    unless --workos-user-id is given.
    """
    if users_service.find_owner_record():
        raise SystemExit("an owner record already exists")
    record = {
        "id": provisioning.new_database_name()[2:],
        "roles": [users_service.ROLE_OWNER],
        "email": args.email.strip().lower(),
        "tier": "shared",
        "status": users_service.STATUS_ACTIVE if args.workos_user_id else users_service.STATUS_INVITED,
        "cosmos_endpoint": os.environ["COSMOS_ENDPOINT"],
        "cosmos_account": os.environ["COSMOS_ACCOUNT_NAME"],
        "cosmos_resource_group": os.environ["COSMOS_RESOURCE_GROUP"],
        "database": args.database,
        "blob_container": args.blob_container,
        "timezone": args.timezone,
        "telegram_chat_id": None,
        "workos_user_id": args.workos_user_id,
        "created_at": users_service.now_iso(),
    }
    users_service.save_record(record)
    print(f"owner record {record['id']} written (existing database and blob container; nothing moved)")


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
    if not r.is_success:  # never print the exception: its text carries the URL, and the URL the token
        raise SystemExit(f"Telegram refused setWebhook (HTTP {r.status_code}): {r.text[:200].replace(token, '[redacted]')}")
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

    for name, fn in (("disable", cmd_disable), ("enable", cmd_enable), ("delete", cmd_delete)):
        p = sub.add_parser(name)
        p.add_argument("email")
        p.set_defaults(fn=fn)

    p = sub.add_parser("seed-owner")
    p.add_argument("email")
    p.add_argument("--database", required=True)
    p.add_argument("--blob-container", required=True)
    p.add_argument("--timezone")
    p.add_argument("--workos-user-id")
    p.set_defaults(fn=cmd_seed_owner)

    p = sub.add_parser("set-webhook")
    p.add_argument("base_url")
    p.set_defaults(fn=cmd_set_webhook)

    args = parser.parse_args()
    keyvault.bootstrap_env({})
    if args.fn is not cmd_set_webhook and not os.environ.get("CONTROL_DATABASE_NAME"):
        raise SystemExit("CONTROL_DATABASE_NAME is not set")
    try:
        args.fn(args)
    except UserError as e:
        raise SystemExit(f"error: {e}")


if __name__ == "__main__":
    main()
