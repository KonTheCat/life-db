# life-db (personal-db)

A personal MCP server: schema-driven documents, semantic recall, notifications,
and file attachments — for Claude Desktop/Code to use as a single "life
database" over an Azure backend.

## Approach

The core idea: **the AI itself defines the data model.** There's no fixed set of
collections (no hardcoded "tasks" or "notes" table) — the AI calls `create_collection`
with a name and field schema whenever it decides a new kind of thing needs storing,
and the server provisions a real Cosmos container for it on the spot. This makes the
system open-ended (it grows whatever structure the user's life actually needs) but
it also means the AI could easily create `tasks`, then later `todo`, then `todos`,
duplicating the same concept under different names. To prevent that:

- `_schemas` in Cosmos is the **authoritative registry of every collection that
  exists**, keyed by collection name — not just a cache, the actual source of truth
  the server checks before anything is created.
- `create_collection` looks the name up in `_schemas` first and **hard-fails if it's
  already taken**, rather than silently reusing or renaming it.
- `list_collections` and `get_schema` are meant to be called by the AI *before*
  `create_collection`, so it can check "does something like this already exist?"
  and reuse or extend an existing collection instead of creating a near-duplicate.
- `update_schema` / `migrate_schema` exist precisely so an existing collection can
  grow new fields instead of the AI reaching for a fresh collection when the old
  one is "close enough."

In short: collection creation is a deliberate, checked, one-way door (see
`server/tools/schema.py`), not an implicit side effect of storing a document — the
schema registry is what keeps the AI from fragmenting the same data across
lookalike collections over time.

- **FastMCP server** (`server/main.py`) exposes tools over MCP, over streamable HTTP
  only. Every request must carry an OAuth access token from WorkOS AuthKit, bound to
  this server's URL; there is no stdio mode, no static token and no default identity.
- **Cosmos DB for NoSQL** (serverless) is the store. `_schemas` holds one document
  per user-defined collection (field definitions, version) and doubles as the
  collection registry described above; `_notifications` holds reminder records.
  Every other collection (tasks, notes, whatever the AI defines) is a Cosmos
  container created on demand by the schema tools, validated strictly against its
  schema on every write.
- **Semantic search** uses Cosmos's native vector index — documents get embedded
  (Azure OpenAI `text-embedding-3-small`) on write and are searchable via a
  cross-collection `_search_index` companion container, so recall doesn't require
  knowing which collection something lives in.
- **Notifications** are event-driven: `schedule_notification` writes to
  `_notifications` *and* sends a time-scheduled message to an Azure Service Bus
  queue. A Container Apps Job (`dispatcher/run.py`) scales from zero via KEDA the
  moment a message is due, re-checks the Cosmos record (in case it was cancelled
  since scheduling), and delivers via a Telegram bot. See
  [service-bus-notifications-plan.md](service-bus-notifications-plan.md) for the
  full design — there is no polling/cron anywhere in the current design.
- **Attachments** live in Azure Blob Storage, keyed by
  `{collection}/{docId}/{attachmentId}-{filename}`; metadata sits on the parent
  document. Downloads are always short-lived SAS links, never inline content.
- **Secrets & auth**: prefer Azure AD / managed identity (`DefaultAzureCredential`)
  over static keys everywhere the SDK supports it — Cosmos, Storage, Key Vault,
  OpenAI. There are no key-based fallbacks. Key Vault holds the Telegram bot token,
  the Telegram webhook secret and the WorkOS API key.
- **Deployment**: one container image (`Dockerfile`), two entrypoints — the
  `mcp-server` App Service Web App (Always On, no cold start) and the
  event-triggered `notification-dispatcher` Container Apps Job — sharing the
  same image and managed identity. Infra is plain Azure CLI scripts under
  [infra/](infra/), not Terraform/Bicep. `LIFEDB_ENV=dev|prod` selects the deployment
  and is required; `infra/provision.sh` creates an environment and `infra/deploy.sh`
  rolls out an image, to dev first and then the same image to prod.

See [life-db-plan.md](life-db-plan.md) for the full original build plan (resource
list, RBAC roles, tool surface) and
[service-bus-notifications-plan.md](service-bus-notifications-plan.md) for the
notification delivery redesign.

### Multi-user

Each user gets their own Cosmos database and blob container, resolved from the
caller's token in one place (`server/services/users.py`). Sign-in is WorkOS
AuthKit (OAuth) only. Every name or id a caller supplies that ends up in a Cosmos
path is validated in `server/services/cosmos.py` (`tests/test_isolation.py` runs the
real SDK against a fake gateway to prove nothing can leave the caller's database). See
[docs/multi-user-runbook.md](docs/multi-user-runbook.md) for what is built and
the manual rollout steps, and `admin/users.py` for adding, disabling, exporting
and deleting users.

### Layout

```
server/
  main.py                 MCP entrypoint, tool registration, transport switch
  services/                Azure/Telegram clients (cosmos, storage,
                            embeddings, keyvault, servicebus, telegram, auth)
  tools/                   MCP tool definitions, grouped by area
                            (schema, documents, search, notifications,
                             attachments, time_tool)
dispatcher/
  run.py                   Notification dispatcher job entrypoint
                            (receives one Service Bus message, delivers, exits)
admin/users.py             User lifecycle script (add / list / disable / export / delete)
infra/                     Numbered Azure CLI provisioning scripts + deploy.sh
Dockerfile                 Single image; CMD runs the MCP server, the job
                            overrides the command to run dispatcher/run.py
```

## Local development

Requires Python 3.14+ and [uv](https://docs.astral.sh/uv/).

```
uv sync
uv run pytest
```

There is no local server mode: the server always requires an AuthKit token, so it is
exercised through the tests, which run the tools against in-memory fakes and the real
Cosmos SDK against a local fake gateway (`tests/fake_cosmos_http.py`). Behaviour that needs
real Azure or a real sign-in is checked on the dev instance ("LifeDB Dev"), see
[docs/multi-user-runbook.md](docs/multi-user-runbook.md#environments-dev-and-prod).

`cp .env.example .env` is only needed to run `dispatcher/run.py` by hand, under `az login`.
Run `admin/users.py` through `LIFEDB_ENV=dev|prod ./infra/admin.sh`, which ignores `.env`. See [docs/multi-user-runbook.md](docs/multi-user-runbook.md).

### Tests

```
uv run pytest
```
