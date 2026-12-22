# life-db: how auth works today (as of 2026-12-21)

Context for planning multi-user support. This is self-contained; it assumes no access to the repo.

## The system in brief

life-db is a personal MCP server (Python, FastMCP 4.0.3) that Claude uses as a "life database". It was built for exactly one user.

| Part | Azure service |
|---|---|
| MCP server (`server/main.py`) | App Service Web App (Linux container) |
| Documents and schemas | Cosmos DB for NoSQL, serverless |
| Semantic search | Cosmos vector index, Azure OpenAI embeddings |
| Attachments | Blob Storage |
| Reminders | Service Bus scheduled messages, a Container Apps Job (`dispatcher/run.py`), Telegram bot |
| Secrets | Key Vault |

Infrastructure is plain Azure CLI scripts (no Bicep or Terraform).

## 1. Client to server (inbound)

The mode depends on the `MCP_TRANSPORT` environment variable.

- **`stdio` (local, default):** no auth. The MCP client starts the server as a subprocess.
- **HTTP (deployed):** one static bearer token shared by every caller.

The whole implementation (`server/services/auth.py`):

```python
class StaticBearerTokenVerifier(TokenVerifier):
    def __init__(self, token: str):
        super().__init__()
        self._token = token

    async def verify_token(self, token: str) -> AccessToken | None:
        if hmac.compare_digest(token, self._token):
            return AccessToken(token=token, client_id="personal-db-owner", scopes=[])
        return None
```

- The token comes from the Key Vault secret `mcp-bearer-token`, copied into `MCP_BEARER_TOKEN` at startup.
- It is read once, so rotating it needs a restart. There is no expiry and no per-client revocation.
- `client_id` is a constant and **no tool ever reads it**. No user identity reaches the application code.
- There are no scopes or roles. A valid token can call every tool, including `delete_collection`.
- There is no OAuth. Choosing a static token over OAuth was deliberate, on the grounds that there is only one caller.

Checked on the live deployment: a request without a token gets `401` with `WWW-Authenticate: Bearer`; the OAuth discovery URLs return `404`; App Service built-in authentication is disabled; the site is HTTPS-only with no IP restrictions.

## 2. Server to Azure and Telegram (outbound)

One user-assigned managed identity is shared by the web app and the dispatcher job. Locally, `DefaultAzureCredential` uses the developer's `az login`.

| Target | How it authenticates | Access granted to the managed identity |
|---|---|---|
| Cosmos (items) | Entra ID | Data Contributor on the whole account (includes the dev database) |
| Cosmos (create/delete containers) | Entra ID via Azure Resource Manager | Cosmos DB Operator on the account |
| Blob Storage | Entra ID | Storage Blob Data Contributor on the storage account |
| Azure OpenAI | Entra ID | Cognitive Services OpenAI User |
| Service Bus | Entra ID | Data Owner on the namespace |
| Key Vault | Entra ID | Secrets User |
| Container Registry | Entra ID | AcrPull |
| Telegram | Bot token from Key Vault | n/a |

Optional key-based fallbacks exist for local use: `COSMOS_KEY`, `AZURE_OPENAI_KEY`, `AZURE_STORAGE_CONNECTION_STRING`.

Azure sees only the server's identity, never the end user. Any per-user isolation has to be enforced by the application, or by creating separate resources or identities per user.

## 3. Attachment links (SAS URLs)

Files move directly between the client's sandbox and Blob Storage using short-lived SAS URLs (user-delegation SAS in production).

- Anyone holding a URL can use it until it expires. No bearer token is needed.
- Upload URLs last 10 minutes. Download links default to 15 minutes.
- The caller chooses the download expiry and the server sets no cap. In production it is effectively limited by the cached delegation key, which lasts 12 hours.

## 4. Where the single-user assumption lives

Changing auth alone would give every signed-in user the same data. These also assume one owner:

| Area | Today |
|---|---|
| Collections | One Cosmos container per collection, named globally in one database per environment. Partition key `/id`. No owner field. |
| Schema registry (`_schemas`) | Keyed by collection name only, so two users cannot both have `tasks`. `list_collections` returns everything. |
| Schema `instructions` | Free text that is returned to the calling agent on reads and writes. If collections were shared, one user could put instructions in front of another user's agent. |
| Search (`_search_index`) | Partitioned by collection. A search without a `collection` argument spans all data. |
| Notifications (`_notifications`) | Partitioned by `status`. No owner field. `list_notifications`, `cancel_notification` and `send_now` work on any record. |
| Telegram delivery | One `TELEGRAM_CHAT_ID` environment variable. The bot only sends; it receives nothing. |
| Timezone | One `USER_TIMEZONE` environment variable. |
| Blob paths | `{collection}/{docId}/{attachmentId}-{filename}`, no user prefix. |
| Service Bus | One queue per environment. The message holds only `notification_id`; the dispatcher looks the record up across partitions. |
| Container creation | Collections are created at runtime, so a container per user per collection would multiply the container count. Check Cosmos serverless limits. |

Tools that would need scoping (all currently global):

- Schema: `list_collections`, `get_schema`, `create_collection`, `delete_collection`, `update_schema`, `update_instructions`, `migrate_schema`
- Documents: `get_document`, `query_documents`, `upsert_document`, `delete_document`
- Search: `search`, `reembed_collection`
- Attachments: `create_upload`, `finalize_upload`, `upload_text_attachment`, `get_download_urls`, `get_attachment_link`, `list_attachments`, `delete_attachment`
- Notifications: `schedule_notification`, `cancel_notification`, `list_notifications`, `send_now`
- No user data: `ping`, `get_current_time` (but it uses the single timezone)

## 5. Existing gap to fix first

The attachment tools do not check the `collection` argument against the schema registry or the reserved names, unlike the document tools. As a result:

- they can be pointed at the system container `_schemas` and modify schema records;
- a mistyped collection name creates a new empty Cosmos container.

This matters little with one trusted user. With several, any isolation based on collection names could be bypassed this way.

## 6. What could be reused

- FastMCP 4.0.3 ships OAuth and JWT auth providers, including Azure (Entra ID), Google, GitHub, Auth0 and a generic OIDC proxy, so the static verifier can be replaced without writing OAuth from scratch.
- All Azure access already uses Entra ID.
- Data access is mostly funnelled through a few helpers in `services/cosmos.py` and `services/storage.py`, which are natural places to add user scoping. Some tools call the Cosmos containers directly, so it is not a single chokepoint.

## 7. Open questions for the plan

1. Who are the users: family or friends invited by hand, or open sign-up?
2. Is all data private per user, or are some collections shared (for example a household list)?
3. Which identity provider: Entra ID, Google, GitHub or another?
4. Which clients must work: claude.ai, Claude Desktop, Claude Code, mobile? Each client's support for OAuth and for static tokens should be checked against current documentation.
5. How does the existing claude.ai "life-db" connector authenticate today? The repo does not record this.
6. Isolation level: an owner field or partition key, a database per user, or a full deployment per user? A deployment per user needs far less code but costs more to operate.
7. How does the current data get assigned to the first user?
8. How does each user link their Telegram chat and set their timezone?
9. Do local `stdio` mode and the dev database need a user identity too?
