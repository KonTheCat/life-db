# Multi-user rollout: what is built, what is left

Tracks the plan "life-db multi-user plan (AuthKit, Claude-first)". The code for
Phases 0 (step 6), 1, 2, 3 and 5 is in the repo and covered by tests
(`tests/test_multiuser.py`, `tests/test_http.py`). Everything below the line
needs a real WorkOS account, Azure, or a Claude client, so it is done by hand.

## Built (in the repo)

| Plan item | Where |
| --- | --- |
| Attachment validation gap (P0.6) | `services/cosmos.get_schema_doc`, used by every attachment function in `services/storage.py` |
| AuthKit beside the static token, `AUTH_MODE` switch (P1.1, P1.6) | `services/auth.py` (`static` / `multi` / `oauth`) |
| Control-plane store, `UserContext`, 60 s cache, clean errors (P1.2-3) | `services/users.py`, `infra/14-control-plane.sh` |
| User ID + tool name logging (P1.5) | `UserLoggingMiddleware` in `server/main.py` |
| Per-user routing: required `user` argument everywhere (P2.1-2) | `services/cosmos.py`, `storage.py`, `embeddings.py`, `notifications.py`, all `tools/` |
| `provision_user`, placement, 450 cap (P2.3-4) | `services/provisioning.py`, `cosmos.ensure_capacity` |
| Download link cap, one blob container per user (P2.5) | `storage.MAX_DOWNLOAD_MINUTES`, `UserContext.blob_container` |
| `LIFEDB_DEV_USER` (P2.6) | `users.resolve_token` |
| Profile, `link_telegram`, webhook, per-user delivery, `undeliverable` (P3) | `tools/profile.py`, `services/telegram_link.py`, `/telegram/webhook` in `main.py`, `services/notifications.py` |
| Admin script (P5) | `admin/users.py` |

Requirements 1 and 2 from the plan (401 with `resource_metadata`, metadata
`resource` equal to the connector URL) are asserted locally in `tests/test_http.py`.

Behavior with nothing configured is unchanged: without `CONTROL_DATABASE_NAME`
(or before its database exists) the owner is built from the old environment
variables, and `AUTH_MODE` defaults to `static`.

## Left to do by hand

**Phase 0**
1. Open Connectors, life-db: note the plan and whether Request headers is shown.
2. WorkOS staging: Magic Auth on, sign-up off, CIMD + DCR on (Connect), resource indicator = the staging URL, one test user.
3. Answer the five questions in the plan. They decide: `users add` (create user vs `--invite`), whether tokens carry `email` (the by-email binding in `users._resolve_workos_user` only works if so), and whether Google stays off.
4. Deploy a staging copy with `AUTH_MODE=multi` and check requirements 1, 2, 4, 5, 8 with `curl -i`, then claude.ai web and Claude Code. The `admin/users.py` WorkOS calls (create user, sessions, delete) are written from the API docs and have not been run; verify them here.
5. Choose the permanent custom domain and put it on the App Service (requirements 9, 10).
6. Inventory: done by the refactor (no tool reaches Cosmos or Blob except through the helpers).

**Phase 1** (production)
1. `infra/14-control-plane.sh`, then `uv run python admin/users.py seed-owner`.
2. Create secrets in Key Vault: `workos-api-key` (admin only), `telegram-webhook-secret`.
3. Set `AUTHKIT_DOMAIN`, `MCP_BASE_URL` (canonical, no trailing slash), `TELEGRAM_BOT_USERNAME`, `AUTH_MODE=multi`; run `infra/13-web-app.sh` then `infra/deploy.sh`.
4. Confirm the live connector still works, add `life-db-v2`, sign in as the owner.

**Phase 3**: `uv run python admin/users.py set-webhook https://<host>`; in `seed-owner` the owner's timezone and chat ID are copied from the old variables. After confirming delivery, remove `TELEGRAM_CHAT_ID` and `USER_TIMEZONE` from the web app and job.

**Phase 4**: run the client matrix, swap connector names, invite users with `users add`, retire the static path after two stable weeks (`AUTH_MODE=oauth`, delete `mcp-bearer-token`).

**Phase 5**: set `MANAGED_IDENTITY_PRINCIPAL_ID` (from `az identity show`) before the first `users add` that creates an account; confirm the Cosmos backup mode; add alerts at 400 resources per account and on 401 bursts; remove the key-based fallbacks after cutover.

## Not exercised against real Azure or WorkOS

`provision_user`, `create_account` (via `az`), the ARM capacity count, and the
WorkOS calls are only unit-tested against fakes. Run `users add` for a test
address on staging before the first real invitation.
