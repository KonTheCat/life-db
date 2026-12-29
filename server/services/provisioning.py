"""Creating, placing and removing per-user resources.

`provision_user` is the only code that creates per-user resources. It is
idempotent: every step is a create-or-update, so re-running after a partial
failure is safe. It runs from the admin script under the developer's
`az login`, never from the web app.

Where a user's data lives is a setting on their record: `shared` users share a
Cosmos account (about 25 per account), `dedicated` users get an account of
their own. Account creation and role grants shell out to the `az` CLI, the
same way infra/05 does.
"""

from __future__ import annotations

import json
import os
import subprocess
import uuid

from azure.core.exceptions import ResourceNotFoundError
from azure.mgmt.cosmosdb.models import (
    CompositePath,
    CompositePathSortOrder,
    ContainerPartitionKey,
    IndexingPolicy,
    IncludedPath,
    ExcludedPath,
    SqlContainerCreateUpdateParameters,
    SqlContainerResource,
    SqlDatabaseCreateUpdateParameters,
    SqlDatabaseResource,
    VectorEmbedding,
    VectorEmbeddingPolicy,
    VectorIndex,
)

from services import cosmos as cosmos_service
from services import storage as storage_service
from services import users as users_service
from services.users import UserContext

# A new shared user is admitted only if the account stays at or below this many
# databases+containers once their own are counted. That is 50% of the 500 hard
# cap (create_collection refuses at 450), so existing users keep room to grow.
PLACEMENT_CEILING = 250
# A new user costs one database plus the three system containers before any collections.
NEW_USER_RESOURCES = 4
EMBEDDING_DIMENSIONS = 1536


def new_database_name() -> str:
    return "u-" + uuid.uuid4().hex[:8]


def _system_containers() -> list[SqlContainerCreateUpdateParameters]:
    """The three system containers, mirroring infra/05-cosmos-account.sh."""
    excluded_etag = ExcludedPath(path='/"_etag"/?')

    def params(name, pk, indexing=None, vector=None):
        return SqlContainerCreateUpdateParameters(
            resource=SqlContainerResource(
                id=name,
                partition_key=ContainerPartitionKey(paths=[pk], kind="Hash"),
                indexing_policy=indexing,
                vector_embedding_policy=vector,
            ),
            options={},
        )

    notifications_index = IndexingPolicy(
        indexing_mode="consistent",
        automatic=True,
        included_paths=[IncludedPath(path="/*")],
        excluded_paths=[excluded_etag],
        composite_indexes=[
            [
                CompositePath(path="/status", order=CompositePathSortOrder.ASCENDING),
                CompositePath(path="/due_at", order=CompositePathSortOrder.ASCENDING),
            ]
        ],
    )
    search_index = IndexingPolicy(
        indexing_mode="consistent",
        automatic=True,
        included_paths=[IncludedPath(path="/*")],
        excluded_paths=[excluded_etag, ExcludedPath(path="/vector/*")],
        vector_indexes=[VectorIndex(path="/vector", type="quantizedFlat")],
    )
    vector = VectorEmbeddingPolicy(
        vector_embeddings=[
            VectorEmbedding(
                path="/vector", data_type="float32", dimensions=EMBEDDING_DIMENSIONS, distance_function="cosine"
            )
        ]
    )
    return [
        params("_schemas", "/collectionName"),
        params("_notifications", "/status", indexing=notifications_index),
        params("_search_index", "/collection", indexing=search_index, vector=vector),
    ]


def provision_user(record: dict) -> UserContext:
    """Create the user's database, system containers and blob container (idempotent)."""
    user = users_service.context_from_record(record)
    mgmt = cosmos_service.get_mgmt_client(user)
    rg, account, database = user.cosmos_resource_group, user.cosmos_account, user.database

    mgmt.sql_resources.begin_create_update_sql_database(
        rg,
        account,
        database,
        SqlDatabaseCreateUpdateParameters(resource=SqlDatabaseResource(id=database), options={}),
    ).result()
    # Each ARM call takes ~30s; the containers do not depend on each other, so start them
    # together and wait for all (a user's creation is then ~1 database wait + 1 container wait).
    pollers = [
        mgmt.sql_resources.begin_create_update_sql_container(rg, account, database, c.resource.id, c)
        for c in _system_containers()
    ]
    for poller in pollers:
        poller.result()
    storage_service.ensure_container(user.blob_container)
    return user


def deprovision_user(record: dict) -> None:
    """Drop the user's database and blob container. Idempotent: whatever is already gone is skipped,
    so a delete that failed halfway can be run again."""
    user = users_service.context_from_record(record)
    mgmt = cosmos_service.get_mgmt_client(user)
    try:
        mgmt.sql_resources.begin_delete_sql_database(
            user.cosmos_resource_group, user.cosmos_account, user.database
        ).result()
    except ResourceNotFoundError:
        pass
    try:
        storage_service._get_service_client().get_container_client(user.blob_container).delete_container()
    except ResourceNotFoundError:
        pass


# --- placement ---------------------------------------------------------------


def pick_shared_account(records: list[dict], used_by_account: dict[str, int]) -> dict | None:
    """The first existing shared account that stays within PLACEMENT_CEILING after adding
    one more user, as record-shaped placement fields."""
    seen: dict[str, dict] = {}
    for r in records:
        if r.get("tier", "shared") == "shared":
            seen.setdefault(r["cosmos_account"], r)
    for account, r in seen.items():
        if used_by_account.get(account, 0) + NEW_USER_RESOURCES <= PLACEMENT_CEILING:
            return {
                "cosmos_endpoint": r["cosmos_endpoint"],
                "cosmos_account": account,
                "cosmos_resource_group": r["cosmos_resource_group"],
            }
    return None


def _az(*args: str) -> str:
    result = subprocess.run(["az", *args], capture_output=True, text=True, check=False, shell=os.name == "nt")
    if result.returncode != 0:
        raise RuntimeError(f"az {' '.join(args[:3])} failed: {result.stderr.strip()}")
    return result.stdout


def create_account(name: str, resource_group: str, location: str, principal_id: str) -> dict:
    """Create a serverless Cosmos account and grant the app's managed identity its roles on it.

    Needs the managed identity's principal (object) id, from `az identity show`.
    """
    if subprocess.run(
        ["az", "cosmosdb", "show", "--name", name, "--resource-group", resource_group],
        capture_output=True,
        shell=os.name == "nt",
    ).returncode != 0:
        _az(
            "cosmosdb", "create", "--name", name, "--resource-group", resource_group,
            "--locations", f"regionName={location}", "failoverPriority=0", "isZoneRedundant=false",
            "--capabilities", "EnableServerless", "EnableNoSQLVectorSearch", "--kind", "GlobalDocumentDB",
        )  # fmt: skip
    info = json.loads(_az("cosmosdb", "show", "--name", name, "--resource-group", resource_group, "-o", "json"))
    # Data plane: built-in Cosmos DB Built-in Data Contributor.
    _az(
        "cosmosdb", "sql", "role", "assignment", "create", "--account-name", name,
        "--resource-group", resource_group, "--scope", "/", "--principal-id", principal_id,
        "--role-definition-id", "00000000-0000-0000-0000-000000000002",
    )  # fmt: skip
    # Control plane: container create/delete goes through ARM.
    _az(
        "role", "assignment", "create", "--assignee-object-id", principal_id,
        "--assignee-principal-type", "ServicePrincipal", "--role", "Cosmos DB Operator", "--scope", info["id"],
    )  # fmt: skip
    return {
        "cosmos_endpoint": info["documentEndpoint"],
        "cosmos_account": name,
        "cosmos_resource_group": resource_group,
    }
