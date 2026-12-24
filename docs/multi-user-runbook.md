# Multi-user: how it works and how to run it

Tracks the plan "life-db multi-user plan (AuthKit, Claude-first)". Phases 0, 1 and 3
are live in production at `https://lifedb.konthecat.com`; tests are in
`tests/test_multiuser.py` and `tests/test_http.py`.

## Who is who

- Every request resolves to one user record in the control plane (Cosmos database
  `lifedb-control`, container `users`). OAuth tokens map by `sub`; an invited record
  binds by *verified* email on first sign-in. No token resolves to nobody.
- **Roles live on the record** (`roles: ["owner"]`), not in the token and not in the
  record id. There is one owner; only `admin/users.py seed-owner` can create one. A
  record with no `roles` is never an owner, whatever its id.
- Updates to a record are optimistic-concurrency (etag) writes, so a user changing their
  profile can never overwrite the owner disabling their account.
- Tool errors: the ones written for the agent (`ValueError` and subclasses) are shown;
  anything else (Cosmos, ARM, storage failures) is masked. Each user is limited to 120
  calls a minute.

## Tools by audience

| Audience | Tools |
| --- | --- |
| Everyone | collections, documents, search, attachments, notifications, profile, `link_telegram`, `export_my_data`, `list_my_exports` |
| Owner only (hidden from and refused to everyone else) | `whoami`, `list_users`, `add_user`, `disable_user`, `enable_user`, `delete_user` |

Owner tools work on accounts, never on content: there is no "act as user" argument and
no owner-side export. `export_my_data` writes a zip (documents, schemas, notifications,
manifest) into the caller's own blob container under `_exports/` and returns a 24-hour
link to the caller only.

- **Attachments.** By default they stay in place and the manifest lists them.
  `include_attachments=true` makes a complete backup: every referenced file, plus orphaned
  files (stored but referenced by no document) under `attachments/_orphaned/`; the manifest
  also reports referenced files that are missing from storage. There is no size cap. The
  zip is streamed into the blob (no temp file), and a build with attachments runs in the
  background: the tool returns `building` and `list_my_exports` shows progress, then the link.
- **One export per user.** A new one replaces the old only after it succeeds, and a second
  build is refused while one runs. The lock is a 60 s lease on `_exports/.job`, renewed by the
  build, so a server that dies mid-build frees it within a minute (shown as `failed`).
- **Purge.** Exports are deleted after 7 days: the server drops expired ones whenever the
  export tools run, and `infra/15-export-lifecycle.sh` adds a storage lifecycle rule (about
  once a day) on the blob tag `lifedb-kind=export`, so exports of users who never come back
  go too. The tag needs the identity to be Storage Blob Data Owner (`infra/08`); without it
  exports still work but are untagged, so only the server-side purge covers them.
- **Link lifetime.** Download links are signed with a user-delegation key, which expires
  with the link; `storage._get_delegation_key` mints a longer key when a link needs one.

The owner can always pull data straight from Azure.

## Managing users

- **Add** (`add_user`): ~70 s. Needs headroom: a new user is admitted only while the
  target Cosmos account stays at or below 250 of its 500 databases+containers
  (`provisioning.PLACEMENT_CEILING`; each user costs 4 before collections). With no
  headroom it fails with the counts; it never creates accounts.
- **Disable** blocks within ~60 s and revokes WorkOS sessions. **Delete** needs the
  account disabled first and the email typed again, takes ~35 s, and has no export:
  recovery is from Azure-side backups.
- The owner account and the caller's own account cannot be disabled or deleted.
- Admin actions are logged (`admin action=... actor=... target=...`).
- `workos-api-key` (Key Vault) is read only inside these tools, at the moment of use.

`admin/users.py` remains for what the app must not do or only happens once:
`add --tier dedicated` / new Cosmos accounts (needs `MANAGED_IDENTITY_PRINCIPAL_ID`),
`seed-owner` (run once per deployment, with the owner's database and blob container named explicitly), `set-webhook`. It also offers `add/list/disable/enable/delete`,
sharing the tools' code. Run it under `az login` with the server's environment
(`COSMOS_ENDPOINT`, `CONTROL_DATABASE_NAME`, ...).

## Where things are

| Item | Where |
| --- | --- |
| Sign-in (AuthKit only), audience binding | `services/auth.py` |
| Control-plane store, `UserContext`, roles, 60 s cache | `services/users.py`, `infra/14-control-plane.sh` |
| Per-user routing | `services/cosmos.py`, `storage.py`, `embeddings.py`, `notifications.py`, `tools/` |
| Provisioning, placement | `services/provisioning.py`, `cosmos.ensure_capacity` (450 hard stop) |
| Lifecycle logic and WorkOS calls | `services/user_admin.py` |
| Owner tools / user export | `tools/admin.py` / `tools/export.py`, `services/export.py` |
| Profile, Telegram link, webhook | `tools/profile.py`, `services/telegram_link.py`, `/telegram/webhook` in `main.py` |

## Still to do

- **Deploy step for removing the static token**: after deploying, delete the Key Vault
  secret `mcp-bearer-token` and the stale app settings `AUTH_MODE`, `MCP_TRANSPORT`,
  `COSMOS_DATABASE_NAME`, `USER_TIMEZONE`, `TELEGRAM_CHAT_ID`, `MCP_BEARER_TOKEN`.
  Reminders queued under the old `owner` id are dropped; re-create them.
- **Rotate the Telegram bot token** (BotFather `/revoke`, update Key Vault
  `telegram-bot-token`, re-run `admin/users.py set-webhook`): it was readable by any user
  through a failed delivery's error text until this change.
- **Phase 4**: client matrix (claude.ai web, desktop, mobile; Claude Code is untested).
- **Phase 5**: confirm Cosmos backup mode and blob soft delete (delete relies on them),
  alerts at 400 resources per account and on 401 bursts, remove key-based fallbacks.
- Set `MANAGED_IDENTITY_PRINCIPAL_ID` before the first `add` that must create an account.
- Moving a user between databases or accounts is not built.
